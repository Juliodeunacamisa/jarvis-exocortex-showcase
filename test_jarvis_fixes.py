#!/usr/bin/env python3
"""
Batterie de tests JARVIS — Verification des correctifs Avril 2026.

Execute directement sur le serveur de production :
    ssh root@204.168.225.77 "cd /opt/jarvis && python3 test_jarvis_fixes.py"

Aucune dependance externe requise — uniquement la stdlib Python 3.12.
Tous les tests fonctionnent SANS credits OpenRouter.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
import time

# ── Couleurs ANSI ────────────────────────────────────────────────────────────

GREEN = "\033[92m"
RED = "\033[91m"
YELLOW = "\033[93m"
BOLD = "\033[1m"
RESET = "\033[0m"

# ── Compteurs globaux ────────────────────────────────────────────────────────

_passed: list[str] = []
_failed: list[str] = []


# ══════════════════════════════════════════════════════════════════════════════
#  Helpers
# ══════════════════════════════════════════════════════════════════════════════


def _load_env(path: str = "/opt/jarvis/.env") -> dict[str, str]:
    """Lire le fichier .env et retourner un dict cle=valeur."""
    env: dict[str, str] = {}
    if not os.path.isfile(path):
        # Fallback : essayer le repertoire courant
        path = os.path.join(os.getcwd(), ".env")
    if not os.path.isfile(path):
        return env
    with open(path) as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                # Retirer les guillemets eventuels
                v = v.strip().strip("'\"")
                env[k.strip()] = v
    return env


ENV = _load_env()
REDIS_PASSWORD = ENV.get("REDIS_PASSWORD", "")
NEO4J_PASSWORD = ENV.get("NEO4J_PASSWORD", "changeme")


def run_cmd(cmd: str, timeout: int = 30) -> tuple[int, str, str]:
    """Executer une commande shell et retourner (code, stdout, stderr)."""
    try:
        result = subprocess.run(
            cmd,
            shell=True,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return result.returncode, result.stdout.strip(), result.stderr.strip()
    except subprocess.TimeoutExpired:
        return -1, "", "Timeout"
    except Exception as exc:
        return -1, "", str(exc)


def docker_exec(container: str, python_code: str, timeout: int = 30) -> tuple[int, str, str]:
    """Executer du code Python dans un container Docker."""
    # Echapper les guillemets simples dans le code Python
    escaped = python_code.replace("'", "'\"'\"'")
    cmd = f"docker exec {container} python3 -c '{escaped}'"
    return run_cmd(cmd, timeout=timeout)


def redis_cmd(command: str) -> tuple[int, str, str]:
    """Executer une commande redis-cli via le container Redis."""
    cmd = f'docker exec jarvis-redis redis-cli -a "{REDIS_PASSWORD}" --no-auth-warning {command}'
    return run_cmd(cmd)


def print_section(title: str) -> None:
    """Afficher un titre de section."""
    print(f"\n{BOLD}── {title} ──{RESET}")


def print_result(test_id: str, description: str, passed: bool, detail: str = "") -> None:
    """Afficher le resultat d'un test."""
    if passed:
        _passed.append(test_id)
        icon = f"{GREEN}[REUSSI]{RESET}"
    else:
        _failed.append(test_id)
        icon = f"{RED}[ECHEC]{RESET}"
    line = f"  {icon}  {test_id:5s}  {description}"
    if detail:
        line += f"  ({detail})"
    print(line)


# ══════════════════════════════════════════════════════════════════════════════
#  Section 0 : Sante de l'infrastructure
# ══════════════════════════════════════════════════════════════════════════════


EXPECTED_CONTAINERS = [
    "jarvis-redis",
    "jarvis-postgres",
    "jarvis-neo4j",
    "jarvis-chroma",
    "jarvis-proxy",
    "jarvis-whatsapp",
    "jarvis-improvement-worker",
    "jarvis-foreman",
    "jarvis-openclaw",
    "jarvis-vault-sync",
    "jarvis-monitoring",
]


def test_section_0() -> bool:
    """Tests d'infrastructure — retourne False si un service critique est down."""
    print_section("Section 0 : Infrastructure")
    critical_ok = True

    # 0.1 — Containers Docker
    code, out, _ = run_cmd("docker ps --format '{{.Names}}'")
    running = set(out.splitlines()) if code == 0 else set()
    missing = [c for c in EXPECTED_CONTAINERS if c not in running]
    passed = len(missing) == 0
    detail = f"{len(running)} containers" if passed else f"manquants: {', '.join(missing)}"
    print_result("0.1", "Tous les containers Docker tournent", passed, detail)
    if not passed:
        critical_ok = False

    # 0.2 — Redis
    code, out, _ = redis_cmd("PING")
    passed = "PONG" in out
    print_result("0.2", "Redis connecte", passed, out[:40])
    if not passed:
        critical_ok = False

    # 0.3 — PostgreSQL
    code, out, err = run_cmd(
        "docker exec jarvis-postgres pg_isready -U openclaw -d audit"
    )
    passed = code == 0
    print_result("0.3", "PostgreSQL pret", passed, out[:60] if passed else err[:60])

    # 0.4 — Security-proxy /health
    code, out, _ = run_cmd("curl -s http://127.0.0.1:8000/health")
    try:
        health = json.loads(out)
        passed = health.get("status") == "ok"
        redis_status = health.get("redis", "?")
        db_status = health.get("database", "?")
        detail = f"redis={redis_status}, db={db_status}"
    except (json.JSONDecodeError, TypeError):
        passed = False
        detail = out[:60] if out else "pas de reponse"
    print_result("0.4", "Security-proxy /health OK", passed, detail)
    if not passed:
        critical_ok = False

    # 0.5 — Neo4j
    code, out, err = run_cmd(
        f'docker exec jarvis-neo4j cypher-shell -u neo4j -p "{NEO4J_PASSWORD}" "RETURN 1 AS test"',
        timeout=15,
    )
    passed = code == 0 and "1" in out
    print_result("0.5", "Neo4j accessible", passed, "RETURN 1 OK" if passed else err[:60])

    # 0.6 — Chroma
    code, out, _ = run_cmd("curl -s http://127.0.0.1:8001/api/v1/heartbeat")
    passed = code == 0 and out != ""
    try:
        json.loads(out)
        detail = "heartbeat OK"
    except Exception:
        detail = out[:40] if out else "pas de reponse"
        passed = False
    print_result("0.6", "Chroma accessible", passed, detail)

    return critical_ok


# ══════════════════════════════════════════════════════════════════════════════
#  Section A : Bug A — Vault en ecriture
# ══════════════════════════════════════════════════════════════════════════════


def test_section_a() -> None:
    print_section("Section A : Vault en ecriture (Bug A)")

    # A.1 — Vault writable
    code, out, err = run_cmd("docker exec jarvis-proxy test -w /app/vault && echo writable")
    passed = "writable" in out
    print_result("A.1", "/app/vault est writable", passed, "writable" if passed else err[:60])

    # A.2 — 99_Inbox/ accessible
    py_code = textwrap.dedent("""\
        from pathlib import Path
        p = Path("/app/vault/99_Inbox")
        p.mkdir(exist_ok=True)
        print("exists" if p.is_dir() else "FAIL")
    """)
    code, out, err = docker_exec("jarvis-proxy", py_code)
    passed = "exists" in out
    print_result("A.2", "99_Inbox/ accessible", passed, out[:40] if passed else err[:60])

    # A.3 — vault_create() cree un fichier
    test_filename = "_test_canary_JARVIS_TEST.md"
    py_code = textwrap.dedent(f"""\
        import os, sys, json
        os.environ["VAULT_PATH"] = "/app/vault"
        sys.path.insert(0, "/opt/openclaw/skills")
        from vault_tools import vault_create
        result = vault_create("{test_filename}", "Contenu de test JARVIS")
        # Verifier que le fichier existe
        expected = "/app/vault/99_Inbox/_agent_{test_filename}"
        exists = os.path.isfile(expected)
        content = ""
        if exists:
            with open(expected) as f:
                content = f.read()
        # Nettoyer
        if exists:
            os.remove(expected)
        print(json.dumps({{"exists": exists, "has_content": "Contenu de test" in content, "has_frontmatter": "created_by" in content}}))
    """)
    code, out, err = docker_exec("jarvis-proxy", py_code)
    try:
        result = json.loads(out)
        passed = result.get("exists") and result.get("has_content")
        detail = "fichier cree"
        if result.get("has_frontmatter"):
            detail += " + frontmatter YAML"
        if not result.get("exists"):
            detail = "fichier non cree"
        if not result.get("has_content"):
            detail = "contenu manquant"
    except (json.JSONDecodeError, TypeError):
        passed = False
        detail = err[:80] if err else out[:80]
    print_result("A.3", "vault_create() cree un fichier", passed, detail)


# ══════════════════════════════════════════════════════════════════════════════
#  Section B : Bug B — improvement-worker crash Redis float
# ══════════════════════════════════════════════════════════════════════════════


def test_section_b() -> None:
    print_section("Section B : improvement-worker Redis (Bug B)")

    # B.1 — request_improvement() retourne status: queued
    py_code = textwrap.dedent(f"""\
        import os, sys, json
        os.environ["REDIS_URL"] = "redis://:{REDIS_PASSWORD}@redis:6379/0"
        sys.path.insert(0, "/opt/openclaw/skills")
        from improvement_tools import request_improvement
        result = request_improvement(
            gap="TEST_CANARY — ceci est un test automatique, ignorer",
            context="Test automatique batterie JARVIS",
            urgency="low",
        )
        print(json.dumps(result))
    """)
    code, out, err = docker_exec("jarvis-proxy", py_code)
    improvement_id = None
    try:
        result = json.loads(out)
        passed = result.get("status") == "queued"
        improvement_id = result.get("id")
        detail = f"id={improvement_id}" if passed else result.get("error", "?")
    except (json.JSONDecodeError, TypeError):
        passed = False
        detail = err[:80] if err else out[:80]
    print_result("B.1", "request_improvement() retourne queued", passed, detail)

    # B.2 — Timestamp ISO dans Redis (pas float)
    if improvement_id:
        code, out, _ = redis_cmd(f"GET improvement:pending:{improvement_id}")
        try:
            payload = json.loads(out)
            ts = payload.get("timestamp", "")
            # ISO 8601 contient "T" (ex: 2026-04-11T12:00:00+00:00)
            is_iso = isinstance(ts, str) and "T" in ts
            passed = is_iso
            detail = f"timestamp={ts[:25]}" if is_iso else f"FLOAT detecte: {ts}"
        except (json.JSONDecodeError, TypeError):
            passed = False
            detail = f"JSON invalide: {out[:60]}"
        print_result("B.2", "Timestamp Redis est ISO 8601", passed, detail)

        # Nettoyage : supprimer la cle de test et retirer l'ID de la queue
        redis_cmd(f"DEL improvement:pending:{improvement_id}")
        redis_cmd(f"LREM improvement:queue 0 {improvement_id}")
    else:
        print_result("B.2", "Timestamp Redis est ISO 8601", False, "B.1 a echoue, pas d'ID")

    # B.3 — improvement-worker stable (pas de crash loop)
    code, out, _ = run_cmd(
        "docker inspect jarvis-improvement-worker --format '{{.State.Status}} {{.RestartCount}}'"
    )
    parts = out.split()
    if len(parts) >= 2:
        status = parts[0]
        try:
            restarts = int(parts[1])
        except ValueError:
            restarts = -1
        passed = status == "running" and restarts < 5
        detail = f"status={status}, restarts={restarts}"
    else:
        passed = False
        detail = out[:60]
    print_result("B.3", "improvement-worker stable", passed, detail)


# ══════════════════════════════════════════════════════════════════════════════
#  Section E : Bug E — Double boucle improvement
# ══════════════════════════════════════════════════════════════════════════════


def test_section_e() -> None:
    print_section("Section E : Anti-boucle double (Bug E)")

    # E.1 — Garde anti-boucle dans system_prompt.md
    code, out, _ = run_cmd(
        'docker exec jarvis-proxy grep -c "ne declenche PAS" /app/config/system_prompt.md'
    )
    # Essayer aussi avec accent
    if code != 0 or out.strip() == "0":
        code, out, _ = run_cmd(
            "docker exec jarvis-proxy grep -ci 'ne déclenche PAS\\|ne d.clenche PAS' /app/config/system_prompt.md"
        )
    try:
        count = int(out.strip())
        passed = count >= 1
    except ValueError:
        passed = False
        count = 0
    print_result(
        "E.1",
        "system_prompt.md contient garde anti-boucle",
        passed,
        f"{count} occurrence(s) trouvee(s)",
    )

    # E.2 — _build_action classifie les questions de statut comme chat_response
    status_phrases = [
        "tu as fini ?",
        "ou en est mon amelioration ?",
        "ca avance ?",
        "quel est le statut ?",
    ]
    phrases_json = json.dumps(status_phrases, ensure_ascii=False)
    py_code = textwrap.dedent(f"""\
        import sys, json
        sys.path.insert(0, "/app")
        sys.path.insert(0, "/app/graphrag")
        from llm_router import LLMRouter
        phrases = {phrases_json}
        results = {{}}
        for phrase in phrases:
            action = LLMRouter._build_action(phrase)
            results[phrase] = action.action_type
        print(json.dumps(results, ensure_ascii=False))
    """)
    code, out, err = docker_exec("jarvis-proxy", py_code)
    try:
        results = json.loads(out)
        all_chat = all(v == "chat_response" for v in results.values())
        non_chat = [f'"{k}"→{v}' for k, v in results.items() if v != "chat_response"]
        passed = all_chat
        detail = "toutes → chat_response" if passed else f"ERREUR: {', '.join(non_chat)}"
    except (json.JSONDecodeError, TypeError):
        passed = False
        detail = err[:80] if err else out[:80]
    print_result("E.2", "Questions de statut → chat_response", passed, detail)


# ══════════════════════════════════════════════════════════════════════════════
#  Section F : Bug F — GraphRAG importable
# ══════════════════════════════════════════════════════════════════════════════


def test_section_f() -> None:
    print_section("Section F : GraphRAG importable (Bug F)")

    # F.1 — Import du module
    py_code = 'from graphrag.search import GraphRAGSearch; print("OK")'
    code, out, err = docker_exec("jarvis-proxy", py_code)
    passed = "OK" in out
    print_result("F.1", "Import graphrag.search reussi", passed, "OK" if passed else err[:80])

    # F.2 — PYTHONPATH inclut /app/graphrag
    py_code = textwrap.dedent("""\
        import sys
        paths = sys.path
        found = any("graphrag" in p for p in paths)
        print("FOUND" if found else "MISSING")
        if not found:
            print("sys.path:", paths[:5])
    """)
    code, out, err = docker_exec("jarvis-proxy", py_code)
    passed = "FOUND" in out
    print_result("F.2", "/app/graphrag dans PYTHONPATH", passed, out.splitlines()[0] if out else err[:60])

    # F.3 — Instanciation de GraphRAGSearch
    py_code = textwrap.dedent("""\
        import os
        os.environ.setdefault("GRAPHRAG_NEO4J_URL", "bolt://neo4j:7687")
        os.environ.setdefault("GRAPHRAG_CHROMA_URL", "http://chroma:8000")
        from graphrag.search import GraphRAGSearch
        s = GraphRAGSearch()
        print("INIT_OK")
    """)
    code, out, err = docker_exec("jarvis-proxy", py_code, timeout=15)
    passed = "INIT_OK" in out
    detail = "instance creee" if passed else err[:80]
    print_result("F.3", "GraphRAGSearch() instanciable", passed, detail)


# ══════════════════════════════════════════════════════════════════════════════
#  Section GH : Bug G/H — GraphRAG non-bloquant
# ══════════════════════════════════════════════════════════════════════════════


def test_section_gh() -> None:
    print_section("Section GH : GraphRAG non-bloquant (Bug G/H)")

    # GH.1 — search() utilise run_in_executor
    py_code = textwrap.dedent("""\
        import inspect
        from graphrag.search import GraphRAGSearch
        src = inspect.getsource(GraphRAGSearch.search)
        has_executor = "run_in_executor" in src
        print("EXECUTOR_OK" if has_executor else "EXECUTOR_MISSING")
    """)
    code, out, err = docker_exec("jarvis-proxy", py_code)
    passed = "EXECUTOR_OK" in out
    print_result("GH.1", "search() utilise run_in_executor", passed, "pattern async correct" if passed else err[:80])

    # GH.2 — _enrich_context utilise wait_for avec timeout
    py_code = textwrap.dedent("""\
        import sys, inspect
        sys.path.insert(0, "/app")
        sys.path.insert(0, "/app/graphrag")
        from llm_router import LLMRouter
        src = inspect.getsource(LLMRouter._enrich_context)
        has_waitfor = "wait_for" in src
        has_timeout = "timeout" in src
        print("WAITFOR_OK" if (has_waitfor and has_timeout) else "MISSING")
    """)
    code, out, err = docker_exec("jarvis-proxy", py_code)
    passed = "WAITFOR_OK" in out
    print_result(
        "GH.2",
        "_enrich_context() utilise wait_for + timeout",
        passed,
        "timeout 2s OK" if passed else err[:80],
    )


# ══════════════════════════════════════════════════════════════════════════════
#  Section + : Auto-enrichissement vault
# ══════════════════════════════════════════════════════════════════════════════


def test_section_plus() -> None:
    print_section("Section + : Auto-enrichissement vault")

    # +.1 — Signature de _enrich_context
    py_code = textwrap.dedent("""\
        import sys, inspect, json
        sys.path.insert(0, "/app")
        sys.path.insert(0, "/app/graphrag")
        from llm_router import LLMRouter
        sig = inspect.signature(LLMRouter._enrich_context)
        params = list(sig.parameters.keys())
        print(json.dumps(params))
    """)
    code, out, err = docker_exec("jarvis-proxy", py_code)
    try:
        params = json.loads(out)
        passed = "self" in params and "message" in params
        detail = f"params={params}"
    except (json.JSONDecodeError, TypeError):
        passed = False
        detail = err[:80] if err else out[:80]
    print_result("+.1", "_enrich_context signature correcte", passed, detail)

    # +.2 — Retourne "" quand graphrag=None (degradation gracieuse)
    py_code = textwrap.dedent("""\
        import sys, asyncio
        sys.path.insert(0, "/app")
        sys.path.insert(0, "/app/graphrag")

        # Creer un objet minimal avec _graphrag=None
        class FakeRouter:
            _graphrag = None

        # Emprunter la methode depuis LLMRouter
        from llm_router import LLMRouter
        FakeRouter._enrich_context = LLMRouter._enrich_context
        FakeRouter._ENRICHMENT_TIMEOUT_SECONDS = 2.0
        FakeRouter._ENRICHMENT_MAX_RESULTS = 5

        fake = FakeRouter()
        result = asyncio.run(fake._enrich_context("test query"))
        if result == "":
            print("EMPTY_OK")
        else:
            print(f"UNEXPECTED: {result[:50]}")
    """)
    code, out, err = docker_exec("jarvis-proxy", py_code)
    passed = "EMPTY_OK" in out
    detail = "retourne chaine vide" if passed else (err[:80] if err else out[:80])
    print_result("+.2", "Degradation gracieuse (graphrag=None)", passed, detail)


# ══════════════════════════════════════════════════════════════════════════════
#  Main
# ══════════════════════════════════════════════════════════════════════════════


def main() -> None:
    print(f"\n{BOLD}{'=' * 56}")
    print("  BATTERIE DE TESTS JARVIS — Correctifs 2026-04")
    print(f"{'=' * 56}{RESET}")

    # Verifier qu'on est sur le serveur ou qu'on a acces a Docker
    code, _, _ = run_cmd("docker info", timeout=5)
    if code != 0:
        print(f"\n{RED}ERREUR : Docker n'est pas accessible.{RESET}")
        print("Ce script doit etre execute sur le serveur JARVIS :")
        print("  ssh root@204.168.225.77 \"cd /opt/jarvis && python3 test_jarvis_fixes.py\"")
        sys.exit(1)

    # Verifier le .env
    if not REDIS_PASSWORD:
        print(f"\n{YELLOW}ATTENTION : REDIS_PASSWORD non trouve dans .env{RESET}")
        print("Certains tests Redis pourraient echouer.\n")

    # Executer les sections
    infra_ok = test_section_0()

    if not infra_ok:
        print(f"\n{YELLOW}ATTENTION : services critiques indisponibles.{RESET}")
        print("Certains tests pourraient echouer a cause de l'infrastructure.\n")

    test_section_a()
    test_section_b()
    test_section_e()
    test_section_f()
    test_section_gh()
    test_section_plus()

    # Bilan final
    total = len(_passed) + len(_failed)
    print(f"\n{BOLD}{'=' * 56}")
    print("  BILAN")
    print(f"{'=' * 56}{RESET}")
    print(f"  {GREEN}Reussis : {len(_passed)}/{total}{RESET}")
    if _failed:
        print(f"  {RED}Echoues : {len(_failed)}/{total}{RESET}")
        for tid in _failed:
            print(f"    - {tid}")
    else:
        print(f"  Echoues : 0/{total}")
    print(f"{BOLD}{'=' * 56}{RESET}\n")

    sys.exit(1 if _failed else 0)


if __name__ == "__main__":
    main()
