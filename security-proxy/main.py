"""OpenClaw Security Proxy -- FastAPI application entry point.

Acts as the security gateway between OpenClaw and the outside world.
All incoming WhatsApp messages pass through input sanitisation, 3-tier
LLM routing, action classification, and PII redaction before a response
is returned.
"""

from __future__ import annotations

import logging
import logging.config
import os
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncGenerator

import asyncpg
import redis.asyncio as aioredis
import yaml
from fastapi import FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, Field

from action_classifier import ActionClassifier
from approval_queue import ApprovalQueue
from canary_tokens import CanaryTokenSystem
from conversation_memory import ConversationMemory
from input_sanitizer import InputSanitizer
from llm_router import LLMRouter, LLMTierConfig, RouterConfig
from output_sanitizer import OutputSanitizer
from pii_redactor import PIIRedactor
from ring_enforcer import RingEnforcer

# ---------------------------------------------------------------------------
# Logging (JSON structured output)
# ---------------------------------------------------------------------------

_LOG_CONFIG: dict[str, Any] = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "json": {
            "()": "logging.Formatter",
            "format": (
                '{"time":"%(asctime)s","level":"%(levelname)s",'
                '"logger":"%(name)s","message":"%(message)s"}'
            ),
            "datefmt": "%Y-%m-%dT%H:%M:%S%z",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "json",
            "stream": "ext://sys.stdout",
        },
    },
    "root": {
        "level": os.getenv("LOG_LEVEL", "INFO"),
        "handlers": ["console"],
    },
}

logging.config.dictConfig(_LOG_CONFIG)
logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration paths
# ---------------------------------------------------------------------------

CONFIG_DIR = Path(os.getenv("CONFIG_DIR", "/app/config"))
RING_CONFIG = CONFIG_DIR / "ring_config.yaml"
ACTION_RULES = CONFIG_DIR / "action_rules.yaml"
ANOMALY_RULES = CONFIG_DIR / "anomaly_rules.yaml"
PII_WHITELIST = CONFIG_DIR / "pii_whitelist.yaml"
SYSTEM_PROMPT = CONFIG_DIR / "system_prompt.md"

# ---------------------------------------------------------------------------
# Environment variables
# ---------------------------------------------------------------------------

REDIS_URL: str = os.getenv("REDIS_URL", "redis://localhost:6379/0")
DATABASE_URL: str = os.getenv("DATABASE_URL", "postgresql://openclaw:openclaw@localhost:5432/openclaw")

# Tier 1: Ollama (local, free)
OLLAMA_URL: str = os.getenv("OLLAMA_URL", "http://localhost:11434/v1")
OLLAMA_MODEL: str = os.getenv("OLLAMA_MODEL", "llama3.2")

# Clé API (résolution par priorité : tier-specific > OpenRouter > Anthropic)
_ANTHROPIC_KEY: str = os.getenv("ANTHROPIC_API_KEY", "")
_OPENROUTER_KEY: str = os.getenv("OPENROUTER_API_KEY", "")

# Tier 2: Claude Sonnet via OpenRouter (tâches intermédiaires)
TIER2_URL: str = os.getenv("TIER2_URL", os.getenv("HAIKU_URL", "https://openrouter.ai/api/v1"))
TIER2_MODEL: str = os.getenv("TIER2_MODEL", os.getenv("HAIKU_MODEL", "anthropic/claude-sonnet-4-6"))
TIER2_API_KEY: str = os.getenv("TIER2_API_KEY", os.getenv("HAIKU_API_KEY", "")) or _OPENROUTER_KEY or _ANTHROPIC_KEY
TIER2_API_FORMAT: str = os.getenv("TIER2_API_FORMAT", "auto")

# Tier 3: Claude Opus 4.6 via OpenRouter (modèle principal, raisonnement avancé)
TIER3_URL: str = os.getenv("TIER3_URL", os.getenv("SONNET_URL", "https://openrouter.ai/api/v1"))
TIER3_MODEL: str = os.getenv("TIER3_MODEL", os.getenv("SONNET_MODEL", "anthropic/claude-opus-4-6"))
TIER3_API_KEY: str = os.getenv("TIER3_API_KEY", os.getenv("SONNET_API_KEY", "")) or _OPENROUTER_KEY or _ANTHROPIC_KEY
TIER3_API_FORMAT: str = os.getenv("TIER3_API_FORMAT", "auto")

# ---------------------------------------------------------------------------
# Pydantic request / response models
# ---------------------------------------------------------------------------


class ProcessRequest(BaseModel):
    """Incoming WhatsApp message payload."""

    sender_id: str = Field(..., min_length=1, max_length=64, description="WhatsApp sender identifier")
    message_text: str = Field(..., min_length=1, max_length=10_000, description="Raw message text")
    timestamp: float = Field(default_factory=time.time, description="Unix timestamp of the message")
    red_override: bool = Field(default=False, description="RED override from WhatsApp password")


class ProcessResponse(BaseModel):
    """Response returned to the WhatsApp gateway."""

    response: str = Field(..., description="Processed response text")
    processing_time_ms: float = Field(..., description="Total processing time in milliseconds")


class ApprovalRequest(BaseModel):
    """Approval callback payload."""

    approved_by: str = Field(..., min_length=1, max_length=64, description="Identifier of the approver")
    action: str = Field(..., pattern="^(approve|reject)$", description="approve or reject")


class HealthResponse(BaseModel):
    """Health check response."""

    status: str
    redis: str
    database: str
    uptime_seconds: float


# ---------------------------------------------------------------------------
# Application state (populated during startup)
# ---------------------------------------------------------------------------

_state: dict[str, Any] = {}

# ---------------------------------------------------------------------------
# Lifespan
# ---------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Manage application startup and shutdown.

    On startup: initialise Redis, PostgreSQL, and all security subsystems.
    On shutdown: close connection pools gracefully.
    """
    start_time = time.time()
    logger.info("Starting OpenClaw Security Proxy")

    # -- Redis --
    redis_client = aioredis.from_url(REDIS_URL, decode_responses=True)
    try:
        await redis_client.ping()
        logger.info("Redis connected", extra={"url": REDIS_URL})
    except Exception:
        logger.exception("Redis connection failed -- continuing without Redis")
        redis_client = None  # type: ignore[assignment]

    # -- PostgreSQL --
    db_pool: asyncpg.Pool | None = None
    try:
        db_pool = await asyncpg.create_pool(DATABASE_URL, min_size=2, max_size=10)
        logger.info("PostgreSQL pool created", extra={"url": DATABASE_URL})
    except Exception:
        logger.exception("PostgreSQL connection failed -- continuing without DB")

    # -- Load system prompt --
    system_prompt = ""
    if SYSTEM_PROMPT.exists():
        system_prompt = SYSTEM_PROMPT.read_text(encoding="utf-8")
        logger.info("System prompt loaded", extra={"path": str(SYSTEM_PROMPT), "length": len(system_prompt)})
    else:
        logger.warning("system_prompt.md not found -- using empty prompt", extra={"path": str(SYSTEM_PROMPT)})

    # -- Load config files --
    if RING_CONFIG.exists():
        logger.info("ring_config.yaml loaded", extra={"path": str(RING_CONFIG)})
    else:
        logger.warning("ring_config.yaml not found -- using defaults", extra={"path": str(RING_CONFIG)})

    # -- Initialise security subsystems --
    input_sanitizer = InputSanitizer()
    pii_redactor = PIIRedactor()
    canary_system = CanaryTokenSystem()

    ring_enforcer: RingEnforcer | None = None
    if RING_CONFIG.exists():
        ring_enforcer = RingEnforcer(RING_CONFIG)
    else:
        # Create a minimal in-memory enforcer.
        logger.warning("Creating minimal RingEnforcer -- no config file")
        _minimal_ring = CONFIG_DIR / "_minimal_ring.yaml"
        _minimal_ring.parent.mkdir(parents=True, exist_ok=True)
        _minimal_ring.write_text("rings: {}\n", encoding="utf-8")
        ring_enforcer = RingEnforcer(_minimal_ring)

    action_classifier: ActionClassifier | None = None
    if ACTION_RULES.exists():
        action_classifier = ActionClassifier(ACTION_RULES, ring_enforcer, redis_client)
    else:
        logger.warning("action_rules.yaml not found -- creating minimal classifier")
        _minimal_actions = CONFIG_DIR / "_minimal_actions.yaml"
        _minimal_actions.parent.mkdir(parents=True, exist_ok=True)
        _minimal_actions.write_text("{}\n", encoding="utf-8")
        action_classifier = ActionClassifier(_minimal_actions, ring_enforcer, redis_client)

    output_sanitizer = OutputSanitizer(
        ring_config_path=RING_CONFIG if RING_CONFIG.exists() else None,
        pii_whitelist_path=PII_WHITELIST if PII_WHITELIST.exists() else None,
    )

    approval_queue = ApprovalQueue(
        redis_client=redis_client,
        config_path=ACTION_RULES if ACTION_RULES.exists() else None,
    )

    conversation_memory = ConversationMemory(redis_client=redis_client)

    # -- GraphRAG (auto-enrichment du contexte vault) --
    graphrag_search = None
    try:
        from graphrag.search import GraphRAGSearch
        graphrag_search = GraphRAGSearch()
        logger.info("GraphRAG search initialised (auto-enrichment enabled)")
    except ImportError:
        logger.warning("graphrag package not available — auto-enrichment disabled")
    except Exception:
        logger.exception("GraphRAG initialisation failed — auto-enrichment disabled")

    # -- Build 3-tier router configuration --
    router_config = RouterConfig(
        tier1=LLMTierConfig(
            url=OLLAMA_URL,
            model=OLLAMA_MODEL,
            api_key="",
            temperature=0.1,
            timeout=30.0,
            api_format="openai_plain",
        ),
        tier2=LLMTierConfig(
            url=TIER2_URL,
            model=TIER2_MODEL,
            api_key=TIER2_API_KEY,
            temperature=0.3,
            timeout=30.0,
            api_format=TIER2_API_FORMAT,
        ),
        tier3=LLMTierConfig(
            url=TIER3_URL,
            model=TIER3_MODEL,
            api_key=TIER3_API_KEY,
            temperature=0.3,
            timeout=90.0,
            api_format=TIER3_API_FORMAT,
        ),
        system_prompt=system_prompt,
    )

    router = LLMRouter(
        config=router_config,
        input_sanitizer=input_sanitizer,
        output_sanitizer=output_sanitizer,
        canary_system=canary_system,
        action_classifier=action_classifier,
        ring_enforcer=ring_enforcer,
        approval_queue=approval_queue,
        pii_redactor=pii_redactor,
        conversation_memory=conversation_memory,
        db_pool=db_pool,
        graphrag_search=graphrag_search,
    )

    # Store in app state.
    _state["redis"] = redis_client
    _state["db_pool"] = db_pool
    _state["router"] = router
    _state["approval_queue"] = approval_queue
    _state["graphrag"] = graphrag_search
    _state["start_time"] = start_time

    logger.info(
        "OpenClaw Security Proxy started",
        extra={"startup_ms": round((time.time() - start_time) * 1000, 2)},
    )

    yield

    # -- Shutdown --
    logger.info("Shutting down OpenClaw Security Proxy")

    graphrag_instance = _state.get("graphrag")
    if graphrag_instance:
        await graphrag_instance.close()
        logger.info("GraphRAG search closed")

    if router:
        await router.close()

    if db_pool:
        await db_pool.close()
        logger.info("PostgreSQL pool closed")

    if redis_client:
        await redis_client.aclose()
        logger.info("Redis connection closed")


# ---------------------------------------------------------------------------
# FastAPI application
# ---------------------------------------------------------------------------

app = FastAPI(
    title="OpenClaw Security Proxy",
    version="2.0.0",
    docs_url=None if os.getenv("ENVIRONMENT", "production") == "production" else "/docs",
    redoc_url=None,
    openapi_url=None if os.getenv("ENVIRONMENT", "production") == "production" else "/openapi.json",
    lifespan=lifespan,
)

# CORS is intentionally NOT configured -- this proxy should only be accessed
# by the internal WhatsApp gateway service, not browsers.

# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@app.get("/health", response_model=HealthResponse)
async def health_check() -> HealthResponse:
    """Return the health status of the proxy and its dependencies."""
    redis_status = "disconnected"
    db_status = "disconnected"

    redis_client = _state.get("redis")
    if redis_client:
        try:
            await redis_client.ping()
            redis_status = "connected"
        except Exception:
            redis_status = "error"

    db_pool = _state.get("db_pool")
    if db_pool:
        try:
            async with db_pool.acquire() as conn:
                await conn.fetchval("SELECT 1")
            db_status = "connected"
        except Exception:
            db_status = "error"

    start_time: float = _state.get("start_time", time.time())
    uptime = time.time() - start_time

    return HealthResponse(
        status="ok",
        redis=redis_status,
        database=db_status,
        uptime_seconds=round(uptime, 2),
    )


@app.post("/process", response_model=ProcessResponse)
async def process_message(request: ProcessRequest) -> ProcessResponse:
    """Process an incoming WhatsApp message through the security pipeline.

    Receives a message, passes it through the 3-tier LLM router (which
    handles sanitisation, classification, and PII redaction), and returns
    the final response.
    """
    start = time.time()

    router: LLMRouter | None = _state.get("router")
    if router is None:
        raise HTTPException(status_code=503, detail="Security proxy not initialised")

    response_text = await router.process_message(
        raw_message=request.message_text,
        sender_id=request.sender_id,
        red_override=request.red_override,
    )

    elapsed_ms = round((time.time() - start) * 1000, 2)

    logger.info(
        "Message processed",
        extra={
            "sender_id": request.sender_id,
            "processing_time_ms": elapsed_ms,
            "response_length": len(response_text),
        },
    )

    return ProcessResponse(response=response_text, processing_time_ms=elapsed_ms)


@app.post("/approve/{approval_id}")
async def approval_callback(approval_id: str, request: ApprovalRequest) -> dict[str, Any]:
    """Handle an approval or rejection callback for an ORANGE action.

    Args:
        approval_id: The 8-character approval identifier.
        request: The approval/rejection payload.

    Returns:
        A JSON object indicating the result of the operation.
    """
    queue: ApprovalQueue | None = _state.get("approval_queue")
    if queue is None:
        raise HTTPException(status_code=503, detail="Approval queue not available")

    if request.action == "approve":
        success = await queue.approve(approval_id, request.approved_by)
        if success:
            logger.info(
                "Action approved",
                extra={
                    "approval_id": approval_id,
                    "approved_by": request.approved_by,
                },
            )
            return {"status": "approved", "approval_id": approval_id}
        raise HTTPException(
            status_code=404,
            detail=f"Approval '{approval_id}' not found, already decided, or expired",
        )

    if request.action == "reject":
        success = await queue.reject(approval_id, request.approved_by)
        if success:
            logger.info(
                "Action rejected",
                extra={
                    "approval_id": approval_id,
                    "rejected_by": request.approved_by,
                },
            )
            return {"status": "rejected", "approval_id": approval_id}
        raise HTTPException(
            status_code=404,
            detail=f"Approval '{approval_id}' not found, already decided, or expired",
        )

    raise HTTPException(status_code=400, detail="Invalid action -- must be 'approve' or 'reject'")


@app.post("/improvement/approve/{improvement_id}")
async def improvement_approval_callback(
    improvement_id: str, request: ApprovalRequest
) -> dict[str, Any]:
    """Handle an approval or rejection for an improvement request.

    Called by the WhatsApp bridge when the Operator sends "APPROVE <id>" or "REJECT <id>".
    Writes the decision to Redis so the improvement-worker can process it.

    Args:
        improvement_id: The 8-character improvement request identifier.
        request: The approval/rejection payload (approved_by + action).

    Returns:
        A JSON object indicating the result.
    """
    redis_client = _state.get("redis")
    if redis_client is None:
        raise HTTPException(status_code=503, detail="Redis not available")

    # Verify the pending request exists
    key = f"improvement:pending:{improvement_id}"
    raw = await redis_client.get(key)
    if raw is None:
        raise HTTPException(
            status_code=404,
            detail=f"Improvement request '{improvement_id}' not found or expired",
        )

    import json as _json

    action = request.action  # "approve" or "reject"
    decision_key = f"improvement:decision:{improvement_id}"
    await redis_client.set(
        decision_key,
        _json.dumps({"action": action, "approved_by": request.approved_by}),
        ex=86400,  # TTL 24h
    )

    logger.info(
        "Improvement decision recorded",
        extra={
            "improvement_id": improvement_id,
            "action": action,
            "approved_by": request.approved_by,
        },
    )

    if action == "approve":
        return {
            "status": "approved",
            "improvement_id": improvement_id,
            "response": f"✅ Approbation enregistrée (ID: {improvement_id}). L'improvement-worker déploie le correctif.",
        }
    return {
        "status": "rejected",
        "improvement_id": improvement_id,
        "response": f"❌ Demande {improvement_id} annulée.",
    }


@app.post("/foreman/approve/{blueprint_id}")
async def foreman_approval_callback(
    blueprint_id: str, request: ApprovalRequest
) -> dict[str, Any]:
    """Handle an approval or rejection for a Foreman Blueprint plan.

    Called by the WhatsApp bridge when the Operator sends "APPROVE FOREMAN <id>"
    or "REJECT FOREMAN <id>". Writes the decision to Redis so the Foreman
    service can process it.

    Args:
        blueprint_id: The 8-character Blueprint identifier.
        request: The approval/rejection payload (approved_by + action).

    Returns:
        A JSON object indicating the result.
    """
    redis_client = _state.get("redis")
    if redis_client is None:
        raise HTTPException(status_code=503, detail="Redis not available")

    import json as _json

    action = request.action  # "approve" or "reject"
    decision_key = f"foreman:decision:{blueprint_id}"
    await redis_client.set(
        decision_key,
        _json.dumps({"action": action, "approved_by": request.approved_by}),
        ex=86400,  # TTL 24h
    )

    logger.info(
        "Foreman decision recorded",
        extra={
            "blueprint_id": blueprint_id,
            "action": action,
            "approved_by": request.approved_by,
        },
    )

    if action == "approve":
        return {
            "status": "approved",
            "blueprint_id": blueprint_id,
            "response": f"✅ Blueprint {blueprint_id} approuvé. Le Foreman lance l'exécution.",
        }
    return {
        "status": "rejected",
        "blueprint_id": blueprint_id,
        "response": f"❌ Blueprint {blueprint_id} rejeté.",
    }
