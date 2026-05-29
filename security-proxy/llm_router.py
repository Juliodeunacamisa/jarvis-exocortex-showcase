"""3-tier LLM router -- core orchestration module.

Replaces the dual Q-LLM / P-LLM architecture with a smart router that
selects one of three LLM tiers based on message complexity:

- **Tier 1** (Ollama, local) -- simple tasks: classification, Q&A, reminders.
- **Tier 2** (Claude Haiku) -- moderate tasks: summaries, drafts, translations.
- **Tier 3** (Claude Sonnet) -- complex tasks: research, code, analysis.

The router coordinates the full security pipeline: input sanitisation,
canary token injection, action classification, ring enforcement, approval
queuing, PII redaction, and audit logging.
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from enum import IntEnum
from typing import Any

import asyncio

import asyncpg
import httpx

from action_classifier import ActionClassifier, ActionLevel, AgentAction
from approval_queue import ApprovalQueue
from canary_tokens import CanaryTokenSystem
from conversation_memory import ConversationMemory
from input_sanitizer import InputSanitizer, SanitizedMessage
from output_sanitizer import OutputSanitizer
from pii_redactor import PIIRedactor
from ring_enforcer import RingEnforcer
from skill_registry import TOOL_DEFINITIONS, OPENAI_TOOL_DEFINITIONS, execute_tool

# GraphRAG auto-enrichment (optional — graceful fallback if unavailable)
try:
    from graphrag.search import GraphRAGSearch
except ImportError:
    GraphRAGSearch = None  # type: ignore[misc,assignment]

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Tier definitions
# ---------------------------------------------------------------------------


class Tier(IntEnum):
    """LLM complexity tiers, ordered from cheapest to most capable."""

    LOCAL = 1   # Ollama (free, local)
    HAIKU = 2   # Tier 2: Sonnet via OpenRouter (intermediate)
    SONNET = 3  # Tier 3: Opus 4.6 via OpenRouter (advanced reasoning)


# Routing keywords -- checked against the lowercased message.
_TIER1_KEYWORDS: list[str] = []  # Ollama non déployé — tout est routé vers Sonnet

_TIER3_KEYWORDS: list[str] = [
    "analyse",
    "research",
    "compare",
    "strategie",
    "stratégie",
    "code",
    "developpe",
    "développe",
    "optimise",
    "redige un rapport",
    "rédige un rapport",
    "veille approfondie",
    "architecture",
    "refactor",
    "audit",
    "deep dive",
    "multi-step",
    "plan strategique",
    "plan stratégique",
    # Recherche approfondie (deep_research skill)
    "recherche approfondie",
    "deep research",
    "analyse multi-sources",
    "synthèse approfondie",
    "synthese approfondie",
]


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LLMTierConfig:
    """Configuration for a single LLM tier.

    Attributes:
        url: Base URL of the OpenAI-compatible API endpoint.
        model: Model identifier string.
        api_key: Optional API key (empty for local Ollama).
        temperature: Sampling temperature.
        timeout: HTTP request timeout in seconds.
        api_format: API format — "anthropic", "openai_tools", "openai_plain",
                     or "auto" (auto-detect from URL).
    """

    url: str
    model: str
    api_key: str = ""
    temperature: float = 0.3
    timeout: float = 30.0
    api_format: str = "auto"


@dataclass(frozen=True, slots=True)
class RouterConfig:
    """Configuration for the 3-tier LLM router.

    Attributes:
        tier1: Ollama (local) tier configuration.
        tier2: Claude Haiku tier configuration.
        tier3: Claude Sonnet tier configuration.
        system_prompt: Unified system prompt for all tiers.
    """

    tier1: LLMTierConfig
    tier2: LLMTierConfig
    tier3: LLMTierConfig
    system_prompt: str = ""


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------


class LLMRouterError(Exception):
    """Base exception for LLM router errors."""


class SecurityBlockError(LLMRouterError):
    """Raised when an action is blocked by the security layer."""


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------


class LLMRouter:
    """Orchestrate message processing through the 3-tier security pipeline.

    Dependencies are injected at construction time so that the router can be
    tested with mocks.
    """

    def __init__(
        self,
        config: RouterConfig,
        input_sanitizer: InputSanitizer,
        output_sanitizer: OutputSanitizer,
        canary_system: CanaryTokenSystem,
        action_classifier: ActionClassifier,
        ring_enforcer: RingEnforcer,
        approval_queue: ApprovalQueue,
        pii_redactor: PIIRedactor,
        conversation_memory: ConversationMemory | None = None,
        db_pool: asyncpg.Pool | None = None,
        http_client: httpx.AsyncClient | None = None,
        graphrag_search: "GraphRAGSearch | None" = None,
    ) -> None:
        """Initialise the router with all security subsystems.

        Args:
            config: Router configuration (3 LLM tiers + system prompt).
            input_sanitizer: Sanitiser for raw incoming messages.
            output_sanitizer: PII redactor for outbound content.
            canary_system: Canary token generator/checker.
            action_classifier: Action security classifier.
            ring_enforcer: Ring-based access control enforcer.
            approval_queue: Redis-backed approval queue for ORANGE actions.
            pii_redactor: Low-level PII redactor.
            db_pool: Optional asyncpg connection pool for audit logging.
            http_client: Optional httpx async client (created internally if None).
        """
        self._config = config
        self._input_sanitizer = input_sanitizer
        self._output_sanitizer = output_sanitizer
        self._canary = canary_system
        self._classifier = action_classifier
        self._ring_enforcer = ring_enforcer
        self._approval_queue = approval_queue
        self._pii_redactor = pii_redactor
        self._memory = conversation_memory
        self._db_pool = db_pool
        self._http_client = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(60.0)
        )
        self._graphrag = graphrag_search

        logger.info(
            "LLMRouter initialised",
            extra={
                "tier1_url": config.tier1.url,
                "tier2_url": config.tier2.url,
                "tier3_url": config.tier3.url,
                "graphrag_enabled": graphrag_search is not None,
            },
        )

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def process_message(
        self,
        raw_message: str,
        sender_id: str,
        red_override: bool = False,
    ) -> str:
        """Process a raw incoming message through the full security pipeline.

        Steps:
            1. Sanitise input -- block if injection detected
            2. Generate and inject canary token
            3. Classify message complexity -> select LLM tier
            4. Create AgentAction from message
            5. Classify action level (GREEN/YELLOW/ORANGE/RED)
            6. Enforce (block RED, queue ORANGE, pass GREEN/YELLOW)
            7. Ring check if vault path involved
            8. Call selected LLM with system prompt + canary-injected context
            9. Check canary leak in response
            10. PII redact output
            11. Audit log
            12. Return response

        Args:
            raw_message: The unprocessed message from WhatsApp.
            sender_id: Identifier of the message sender.
            red_override: If True, RED actions are downgraded to YELLOW
                (password verified upstream by the WhatsApp bridge).

        Returns:
            The final, sanitised response text.
        """
        start_time = time.time()
        audit_data: dict[str, Any] = {
            "sender_id": sender_id,
            "timestamp": start_time,
        }

        # Load conversation history
        history: list[dict[str, str]] = []
        if self._memory is not None:
            history = await self._memory.get_history(sender_id)

        try:
            # 1. Sanitise input
            sanitized: SanitizedMessage = self._input_sanitizer.sanitize(
                raw_message, sender_id
            )
            audit_data["sanitized_length"] = len(sanitized.content)

            if sanitized.injection_detected:
                logger.warning(
                    "Injection detected in user input -- blocking",
                    extra={
                        "sender_id": sender_id,
                        "patterns": sanitized.injection_patterns,
                        "confidence": sanitized.injection_confidence,
                    },
                )
                audit_data["action_level"] = "RED"
                audit_data["blocked"] = True
                audit_data["reason"] = "injection_detected_in_input"
                await self._log_audit(audit_data)
                return (
                    "Votre message a ete bloque par le systeme de securite. "
                    "Veuillez reformuler votre demande."
                )

            # 2. Generate canary token
            canary = self._canary.generate()
            audit_data["canary"] = canary

            # 3. Classify message complexity -> select tier
            tier = self._classify_tier(sanitized.content)
            audit_data["tier"] = tier.name

            # 4. Create AgentAction from the message
            action = self._build_action(sanitized.content)
            audit_data["action_type"] = action.action_type

            # 5. Classify action level
            level = await self._classifier.classify(action, sender_id)
            audit_data["action_level"] = level.name

            # 6. Enforce based on level
            if level == ActionLevel.RED:
                if red_override:
                    logger.warning(
                        "RED action FORCE-APPROVED via password override",
                        extra={
                            "sender_id": sender_id,
                            "action_type": action.action_type,
                        },
                    )
                    audit_data["red_override"] = True
                    level = ActionLevel.YELLOW
                else:
                    logger.warning(
                        "RED action blocked",
                        extra={
                            "sender_id": sender_id,
                            "action_type": action.action_type,
                        },
                    )
                    audit_data["blocked"] = True
                    audit_data["reason"] = "red_action"
                    await self._log_audit(audit_data)
                    return (
                        "Cette action est interdite par la politique de securite. "
                        "Elle a ete bloquee et enregistree."
                    )

            if level == ActionLevel.ORANGE:
                approval_id = await self._approval_queue.queue_action(
                    action, {"sender_id": sender_id}
                )
                msg = self._approval_queue.generate_approval_message(
                    action, approval_id
                )
                audit_data["approval_id"] = approval_id
                audit_data["blocked"] = False
                audit_data["reason"] = "orange_awaiting_approval"
                await self._log_audit(audit_data)
                return f"En attente d'approbation.\n\n{msg}"

            # 7. Ring check if vault path involved
            if action.target_path:
                access = self._ring_enforcer.check_access(
                    action.target_path,
                    action.action_type,
                    {"sender_id": sender_id},
                )
                if not access.allowed and not access.requires_approval:
                    audit_data["blocked"] = True
                    audit_data["reason"] = f"ring_access_denied: {access.reason}"
                    await self._log_audit(audit_data)
                    return (
                        "Acces refuse par le systeme de controle d'acces. "
                        f"Raison : {access.reason}"
                    )

            # 8. Auto-enrichissement GraphRAG (contexte vault)
            # Injecte les notes du vault les plus pertinentes dans le
            # system prompt AVANT l'appel LLM, pour que JARVIS ait
            # toujours le contexte de l'Exocortex sous les yeux.
            enriched_prompt = self._config.system_prompt
            if self._graphrag is not None and tier != Tier.LOCAL:
                vault_context = await self._enrich_context(sanitized.content)
                if vault_context:
                    enriched_prompt = (
                        self._config.system_prompt
                        + "\n\n"
                        + vault_context
                    )
                    audit_data["graphrag_enriched"] = True

            # 9. Call selected LLM (avec historique de conversation)
            # Si Tier 1 (Ollama) échoue, on retombe sur Tier 3 (Sonnet).
            try:
                llm_response = await self._call_llm(
                    tier, sanitized.content, canary, history,
                    system_prompt_override=enriched_prompt,
                )
            except httpx.HTTPError as tier1_exc:
                if tier == Tier.LOCAL:
                    logger.warning(
                        "Tier 1 (Ollama) unavailable, falling back to Tier 2 (Sonnet)",
                        extra={"error": str(tier1_exc)},
                    )
                    llm_response = await self._call_llm(
                        Tier.HAIKU, sanitized.content, canary, history,
                        system_prompt_override=enriched_prompt,
                    )
                else:
                    raise
            audit_data["llm_response_length"] = len(llm_response)

            # 9. Check canary leak
            canary_result = self._canary.check_leak(llm_response, canary)
            if canary_result.leaked:
                logger.error(
                    "Canary token leaked in LLM output -- possible injection",
                    extra={
                        "sender_id": sender_id,
                        "canary": canary,
                        "tier": tier.name,
                        "snippet": canary_result.found_in_output,
                    },
                )
                audit_data["action_level"] = "RED"
                audit_data["blocked"] = True
                audit_data["reason"] = "canary_leak"
                await self._log_audit(audit_data)
                return (
                    "Une anomalie de securite a ete detectee. "
                    "Votre demande ne peut pas etre traitee."
                )

            # 10. PII redact output
            sanitized_output = self._output_sanitizer.sanitize(
                llm_response, is_outbound=action.is_outbound
            )

            # 11. Sauvegarder l'échange dans la mémoire de conversation
            if self._memory is not None:
                await self._memory.add_exchange(
                    sender_id, sanitized.content, sanitized_output
                )

            # 12. Audit log
            audit_data["blocked"] = False
            audit_data["response_length"] = len(sanitized_output)
            audit_data["duration_ms"] = round(
                (time.time() - start_time) * 1000, 2
            )
            await self._log_audit(audit_data)

            # 13. Return response
            return sanitized_output

        except SecurityBlockError as exc:
            logger.warning(
                "Security block",
                extra={"sender_id": sender_id, "error": str(exc)},
            )
            audit_data["blocked"] = True
            audit_data["reason"] = f"security_block: {exc}"
            await self._log_audit(audit_data)
            return (
                "Votre demande a ete bloquee pour des raisons de securite. "
                f"Detail : {exc}"
            )
        except httpx.HTTPError as exc:
            logger.error(
                "HTTP error during LLM call",
                extra={"sender_id": sender_id, "error": str(exc)},
            )
            audit_data["blocked"] = True
            audit_data["reason"] = f"http_error: {exc}"
            await self._log_audit(audit_data)
            return (
                "Une erreur de communication est survenue. "
                "Veuillez reessayer dans quelques instants."
            )
        except Exception:
            logger.exception(
                "Unexpected error in message processing",
                extra={"sender_id": sender_id},
            )
            audit_data["blocked"] = True
            audit_data["reason"] = "unexpected_error"
            await self._log_audit(audit_data)
            return "Une erreur inattendue est survenue. Veuillez reessayer."

    # ------------------------------------------------------------------
    # Tier classification
    # ------------------------------------------------------------------

    @staticmethod
    def _classify_tier(message: str) -> Tier:
        """Determine the LLM tier for a message based on keyword heuristics.

        The classifier checks against tier 1 (simple) and tier 3 (complex)
        keyword lists.  If neither matches, it defaults to tier 2 (moderate).

        Args:
            message: The sanitised user message.

        Returns:
            The selected ``Tier``.
        """
        lowered = message.lower()

        # Check tier 3 first (complex: Opus) -- higher priority if both match.
        for keyword in _TIER3_KEYWORDS:
            if keyword in lowered:
                logger.info(
                    "Message routed to Tier 3 (Opus)",
                    extra={"matched_keyword": keyword},
                )
                return Tier.SONNET

        # Check tier 1 (simple).
        for keyword in _TIER1_KEYWORDS:
            if keyword in lowered:
                logger.info(
                    "Message routed to Tier 1 (Local/Ollama)",
                    extra={"matched_keyword": keyword},
                )
                return Tier.LOCAL

        # Default: tier 2 (Sonnet) -- bon rapport qualité/prix
        logger.info("Message routed to Tier 2 (Sonnet) -- default")
        return Tier.HAIKU

    # ------------------------------------------------------------------
    # Action building from direct message
    # ------------------------------------------------------------------

    @staticmethod
    def _build_action(message: str) -> AgentAction:
        """Construct an AgentAction from a direct user message.

        Since we no longer use Q-LLM intent extraction, we infer the action
        type from the message content using simple heuristics.

        Args:
            message: The sanitised user message.

        Returns:
            An ``AgentAction`` describing the inferred intent.
        """
        lowered = message.lower()

        # Detect vault path references.
        # Require : or / separator to avoid false positives on French sentences
        # like "cree un memo dans le vault avec..." where "avec" is not a path.
        vault_path = ""
        vault_match = re.search(
            r"(?:vault|obsidian)[:/]([^\s,]+)", lowered
        )
        if vault_match:
            vault_path = vault_match.group(1)

        # Detect outbound intent.
        # "envoie" seul est trop ambigu (ex: "les PDFs que je t'envoie") — exclure.
        is_outbound = any(
            kw in lowered
            for kw in ["email", "mail", "partage", "publie", "post"]
        )

        # Classify action type.
        if any(kw in lowered for kw in ["ecris", "cree", "redige", "rédige", "write", "create"]):
            action_type = "vault_write_ring3" if vault_path else "note_create"
        elif any(kw in lowered for kw in ["lis", "read", "montre", "affiche", "cherche"]):
            action_type = "vault_read" if vault_path else "web_search"
        elif any(kw in lowered for kw in ["rappel", "reminder", "agenda"]):
            action_type = "reminder_create"
        elif any(kw in lowered for kw in ["email", "mail"]):
            # Ne pas inclure "envoie" seul — trop ambigu en français.
            action_type = "email_send"
        elif any(kw in lowered for kw in ["recherche", "search", "veille"]):
            action_type = "web_search"
        else:
            action_type = "chat_response"

        return AgentAction(
            action_type=action_type,
            target_path=vault_path,
            content=message,
            affected_files=[vault_path] if vault_path else [],
            is_outbound=is_outbound,
        )

    # ------------------------------------------------------------------
    # LLM call
    # ------------------------------------------------------------------

    def _get_tier_config(self, tier: Tier) -> LLMTierConfig:
        """Return the configuration for the given tier.

        Args:
            tier: The tier to look up.

        Returns:
            The ``LLMTierConfig`` for that tier.
        """
        tier_map = {
            Tier.LOCAL: self._config.tier1,
            Tier.HAIKU: self._config.tier2,
            Tier.SONNET: self._config.tier3,
        }
        return tier_map[tier]

    @staticmethod
    def _resolve_api_format(tier_cfg: "LLMTierConfig") -> str:
        """Determine the API format for a tier config.

        Returns one of: "anthropic", "openai_tools", "openai_plain".
        """
        fmt = tier_cfg.api_format
        if fmt != "auto":
            return fmt
        if "anthropic.com" in tier_cfg.url:
            return "anthropic"
        if "openrouter.ai" in tier_cfg.url:
            return "openai_tools"
        return "openai_plain"

    # Maximum number of tool-use round-trips before forcing a text response.
    _MAX_TOOL_ROUNDS: int = 10

    async def _call_llm(
        self,
        tier: Tier,
        message: str,
        canary: str,
        history: list[dict[str, str]] | None = None,
        system_prompt_override: str | None = None,
    ) -> str:
        """Call the selected LLM tier with native tool use support.

        Automatically selects the correct API format:
        - Anthropic native: POST /v1/messages with tool_use blocks
        - OpenAI with tools (OpenRouter): POST /v1/chat/completions with function calling
        - OpenAI plain (Ollama): POST /v1/chat/completions without tools

        Args:
            tier: The selected LLM tier.
            message: The sanitised user message.
            canary: The canary token to inject.
            history: Historique de conversation (messages precedents).
            system_prompt_override: If provided, use this instead of the
                default system prompt (e.g. with GraphRAG context injected).

        Returns:
            The LLM response text.

        Raises:
            httpx.HTTPError: On network or HTTP-level failures.
        """
        tier_cfg = self._get_tier_config(tier)
        history = history or []
        api_format = self._resolve_api_format(tier_cfg)

        # Inject canary into system prompt (use override if provided).
        base_prompt = system_prompt_override or self._config.system_prompt
        system_prompt = self._canary.inject(base_prompt, canary)

        # Construire la liste de messages avec l'historique + message courant
        conversation: list[dict[str, Any]] = [
            *history,
            {"role": "user", "content": message},
        ]

        if api_format == "openai_plain":
            return await self._call_openai_plain(tier_cfg, system_prompt, conversation)

        if api_format == "openai_tools":
            return await self._call_openai_with_tools(tier, tier_cfg, system_prompt, conversation)

        # Default: Anthropic native API
        return await self._call_anthropic(tier, tier_cfg, system_prompt, conversation)

    # ------------------------------------------------------------------
    # OpenAI plain (Ollama — no tools)
    # ------------------------------------------------------------------

    async def _call_openai_plain(
        self,
        tier_cfg: LLMTierConfig,
        system_prompt: str,
        conversation: list[dict[str, Any]],
    ) -> str:
        """Call an OpenAI-compatible API without tool support (Ollama)."""
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if tier_cfg.api_key:
            headers["Authorization"] = f"Bearer {tier_cfg.api_key}"

        payload: dict[str, Any] = {
            "model": tier_cfg.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                *conversation,
            ],
            "temperature": tier_cfg.temperature,
        }

        response = await self._http_client.post(
            f"{tier_cfg.url}/chat/completions",
            json=payload,
            headers=headers,
            timeout=tier_cfg.timeout,
        )
        response.raise_for_status()
        data: dict[str, Any] = response.json()
        content: str = data["choices"][0]["message"]["content"]
        logger.debug(
            "LLM call complete (OpenAI plain, no tools)",
            extra={"model": tier_cfg.model},
        )
        return content

    # ------------------------------------------------------------------
    # OpenAI with tools (OpenRouter)
    # ------------------------------------------------------------------

    async def _call_openai_with_tools(
        self,
        tier: Tier,
        tier_cfg: LLMTierConfig,
        system_prompt: str,
        conversation: list[dict[str, Any]],
    ) -> str:
        """Call an OpenAI-compatible API with function calling (OpenRouter)."""
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {tier_cfg.api_key}",
        }
        # OpenRouter-specific headers for tracking
        if "openrouter.ai" in tier_cfg.url:
            headers["HTTP-Referer"] = "https://jarvis.example.com"
            headers["X-Title"] = "JARVIS Agent"

        text_parts: list[str] = []

        for round_num in range(self._MAX_TOOL_ROUNDS):
            payload: dict[str, Any] = {
                "model": tier_cfg.model,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    *conversation,
                ],
                "temperature": tier_cfg.temperature,
                "tools": OPENAI_TOOL_DEFINITIONS,
                "max_tokens": 4096,
            }

            response = await self._http_client.post(
                f"{tier_cfg.url}/chat/completions",
                json=payload,
                headers=headers,
                timeout=tier_cfg.timeout,
            )
            if response.status_code >= 400:
                logger.error(
                    "OpenRouter API error: %d — %s",
                    response.status_code,
                    response.text[:500],
                )
            response.raise_for_status()
            data: dict[str, Any] = response.json()

            # Log token usage if available (cost tracking)
            usage = data.get("usage")
            if usage:
                logger.info(
                    "OpenRouter usage",
                    extra={
                        "model": tier_cfg.model,
                        "prompt_tokens": usage.get("prompt_tokens"),
                        "completion_tokens": usage.get("completion_tokens"),
                    },
                )

            msg = data["choices"][0]["message"]
            finish_reason: str = data["choices"][0].get("finish_reason", "stop")

            # Extract text content
            if msg.get("content"):
                text_parts = [msg["content"]]

            # If no tool calls, we're done
            tool_calls = msg.get("tool_calls")
            if finish_reason != "tool_calls" or not tool_calls:
                final_text = "\n".join(text_parts) if text_parts else ""
                logger.debug(
                    "LLM call complete (OpenAI+tools, %d tool rounds)",
                    round_num,
                    extra={"tier": tier.name, "model": tier_cfg.model},
                )
                return final_text

            logger.info(
                "Tool use round %d: %d tool(s) called (OpenAI format)",
                round_num + 1,
                len(tool_calls),
                extra={
                    "tools": [tc["function"]["name"] for tc in tool_calls],
                },
            )

            # Append assistant message (with tool_calls) to conversation
            conversation.append(msg)

            # Execute each tool and send results back
            for tc in tool_calls:
                tool_name: str = tc["function"]["name"]
                tool_call_id: str = tc["id"]

                # OpenAI sends arguments as JSON string, not dict
                try:
                    tool_input: dict[str, Any] = json.loads(
                        tc["function"].get("arguments", "{}")
                    )
                except json.JSONDecodeError:
                    tool_input = {}

                logger.info(
                    "Executing tool: %s (call_id=%s)",
                    tool_name,
                    tool_call_id,
                    extra={"input_keys": list(tool_input.keys())},
                )

                try:
                    result_str = await execute_tool(tool_name, tool_input)
                except Exception as exc:
                    logger.error("Tool execution failed: %s — %s", tool_name, exc)
                    result_str = json.dumps(
                        {"error": f"Execution echouee: {exc}"},
                        ensure_ascii=False,
                    )

                # OpenAI format: role "tool" with tool_call_id
                conversation.append({
                    "role": "tool",
                    "tool_call_id": tool_call_id,
                    "content": result_str,
                })

        logger.warning(
            "Tool use loop exhausted after %d rounds (OpenAI)", self._MAX_TOOL_ROUNDS
        )
        return "\n".join(text_parts) if text_parts else "Limite d'iterations atteinte."

    # ------------------------------------------------------------------
    # Anthropic native API with tool use
    # ------------------------------------------------------------------

    async def _call_anthropic(
        self,
        tier: Tier,
        tier_cfg: LLMTierConfig,
        system_prompt: str,
        conversation: list[dict[str, Any]],
    ) -> str:
        """Call the Anthropic native API with tool_use blocks."""
        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "x-api-key": tier_cfg.api_key,
            "anthropic-version": "2023-06-01",
        }

        text_parts: list[str] = []

        for round_num in range(self._MAX_TOOL_ROUNDS):
            payload: dict[str, Any] = {
                "model": tier_cfg.model,
                "max_tokens": 4096,
                "system": system_prompt,
                "messages": conversation,
                "tools": TOOL_DEFINITIONS,
            }

            response = await self._http_client.post(
                f"{tier_cfg.url}/messages",
                json=payload,
                headers=headers,
                timeout=tier_cfg.timeout,
            )
            response.raise_for_status()
            data: dict[str, Any] = response.json()

            stop_reason: str = data.get("stop_reason", "end_turn")
            content_blocks: list[dict[str, Any]] = data.get("content", [])

            # Extract text parts (the final response to the user)
            text_parts = [
                block["text"]
                for block in content_blocks
                if block.get("type") == "text"
            ]

            # If no tool use, we're done
            if stop_reason != "tool_use":
                final_text = "\n".join(text_parts) if text_parts else ""
                logger.debug(
                    "LLM call complete (Anthropic, %d tool rounds)",
                    round_num,
                    extra={"tier": tier.name, "model": tier_cfg.model},
                )
                return final_text

            # ── Tool use: extract tool calls and execute them ────────────
            tool_use_blocks = [
                block for block in content_blocks
                if block.get("type") == "tool_use"
            ]

            if not tool_use_blocks:
                return "\n".join(text_parts) if text_parts else ""

            logger.info(
                "Tool use round %d: %d tool(s) called",
                round_num + 1,
                len(tool_use_blocks),
                extra={
                    "tools": [b["name"] for b in tool_use_blocks],
                },
            )

            # Append the assistant's response (with tool_use blocks) to conversation
            conversation.append({"role": "assistant", "content": content_blocks})

            # Execute each tool and build tool_result messages
            tool_results: list[dict[str, Any]] = []
            for tool_block in tool_use_blocks:
                tool_name: str = tool_block["name"]
                tool_id: str = tool_block["id"]
                tool_input: dict[str, Any] = tool_block.get("input", {})

                logger.info(
                    "Executing tool: %s (id=%s)",
                    tool_name,
                    tool_id,
                    extra={"input_keys": list(tool_input.keys())},
                )

                try:
                    result_str = await execute_tool(tool_name, tool_input)
                except Exception as exc:
                    logger.error("Tool execution failed: %s — %s", tool_name, exc)
                    result_str = json.dumps(
                        {"error": f"Execution echouee: {exc}"},
                        ensure_ascii=False,
                    )

                tool_results.append({
                    "type": "tool_result",
                    "tool_use_id": tool_id,
                    "content": result_str,
                })

            # Append tool results as a user message
            conversation.append({"role": "user", "content": tool_results})

        logger.warning(
            "Tool use loop exhausted after %d rounds", self._MAX_TOOL_ROUNDS
        )
        return "\n".join(text_parts) if text_parts else "Limite d'iterations atteinte."

    # ------------------------------------------------------------------
    # GraphRAG auto-enrichment
    # ------------------------------------------------------------------

    _ENRICHMENT_TIMEOUT_SECONDS: float = 2.0
    _ENRICHMENT_MAX_RESULTS: int = 5

    async def _enrich_context(
        self, message: str, max_results: int | None = None
    ) -> str:
        """Query GraphRAG for vault notes relevant to the user message.

        Returns a formatted Markdown block to inject into the system prompt,
        or an empty string if GraphRAG is unavailable or returns no results.
        Timeout is capped at 2 seconds to avoid blocking the message pipeline.

        Args:
            message: The sanitised user message.
            max_results: Override for the number of results (default 5).

        Returns:
            Formatted context block, or ``""`` if nothing relevant found.
        """
        if self._graphrag is None:
            return ""

        n = max_results or self._ENRICHMENT_MAX_RESULTS

        try:
            results = await asyncio.wait_for(
                self._graphrag.search(message, max_results=n, expand_graph=True),
                timeout=self._ENRICHMENT_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "GraphRAG enrichment timed out after %.1fs",
                self._ENRICHMENT_TIMEOUT_SECONDS,
            )
            return ""
        except Exception:
            logger.exception("GraphRAG enrichment failed — continuing without context")
            return ""

        if not results:
            return ""

        # Filter out very low-score results (noise)
        relevant = [r for r in results if r.score >= 0.15]
        if not relevant:
            return ""

        lines = [
            "## Contexte Vault (auto-enrichi)",
            "Les notes suivantes de l'Exocortex semblent pertinentes :",
            "",
        ]
        for i, result in enumerate(relevant[:n], 1):
            title = result.title or result.path.rsplit("/", 1)[-1]
            snippet = result.snippet.replace("\n", " ").strip()
            lines.append(
                f"{i}. **{title}** (`{result.path}`) — score: {result.score}"
            )
            if snippet:
                lines.append(f"   > {snippet}")
            lines.append("")

        lines.append(
            "Utilise ce contexte pour ancrer ta reponse dans la realite "
            "de l'Exocortex. Si aucun resultat n'est pertinent, ignore "
            "cette section."
        )

        context_block = "\n".join(lines)
        logger.info(
            "GraphRAG enrichment injected %d results (%d chars)",
            len(relevant[:n]),
            len(context_block),
        )
        return context_block

    # ------------------------------------------------------------------
    # Audit logging
    # ------------------------------------------------------------------

    async def _log_audit(self, data: dict[str, Any]) -> None:
        """Write an audit record to the PostgreSQL audit_log table.

        Falls back to structured logging if the database pool is unavailable.

        Args:
            data: Audit data dictionary.
        """
        if self._db_pool is None:
            logger.info("AUDIT (no DB)", extra={"audit": data})
            return

        try:
            async with self._db_pool.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO audit_log (
                        sender_id, action_type, action_level, blocked,
                        reason, details
                    ) VALUES ($1, $2, $3, $4, $5, $6)
                    """,
                    data.get("sender_id", "unknown"),
                    data.get("action_type", "llm_route"),
                    data.get("action_level", "UNKNOWN"),
                    data.get("blocked", False),
                    data.get("reason", ""),
                    json.dumps(data, default=str),
                )
        except Exception:
            logger.exception(
                "Failed to write audit log to database -- falling back to logger",
                extra={"audit": data},
            )

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def close(self) -> None:
        """Close the HTTP client and release resources."""
        await self._http_client.aclose()
        logger.info("LLMRouter closed")
