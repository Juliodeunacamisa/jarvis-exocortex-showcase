"""Worker — appelle Claude API en boucle tool-use pour executer des taches.

Replique le pattern de llm_router.py._call_openai_with_tools mais avec
des outils fichier/bash au lieu des outils vault.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from typing import Any

import httpx

from cost_tracker import CostTracker
from sandbox import Sandbox

logger = logging.getLogger(__name__)

_API_URL: str = "https://openrouter.ai/api/v1/chat/completions"

# Modeles par difficulte
MODEL_EASY: str = "anthropic/claude-sonnet-4-6"
MODEL_MEDIUM: str = "anthropic/claude-sonnet-4-6"
MODEL_HARD: str = "anthropic/claude-opus-4-6"

_DIFFICULTY_TO_MODEL: dict[str, str] = {
    "easy": MODEL_EASY,
    "medium": MODEL_MEDIUM,
    "hard": MODEL_HARD,
}

# Context compaction — seuil en tokens de prompt avant compaction automatique
# Inspiré du mécanisme de Claude Code (jauge de contexte)
_COMPACT_THRESHOLD_TOKENS: int = 60_000
# Modele bon marché utilisé pour la distillation (~50x moins cher qu'Opus)
_COMPACT_MODEL: str = "anthropic/claude-haiku-4-5-20251001"
# Nombre de paires (assistant+outil) recentes a garder apres compaction
_COMPACT_KEEP_RECENT_PAIRS: int = 3

# Outils disponibles pour le Worker
WORKER_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": (
                "Lire le contenu d'un fichier. Peut lire depuis le workspace "
                "(ecriture autorisee) ou depuis le code JARVIS (lecture seule, "
                "prefixe le chemin avec 'jarvis/' pour lire le code source existant)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Chemin relatif au workspace ou 'jarvis/...' pour le code source.",
                    }
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Ecrire du contenu dans un fichier du workspace. Cree les dossiers parents si necessaire.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Chemin relatif au workspace.",
                    },
                    "content": {
                        "type": "string",
                        "description": "Contenu complet du fichier.",
                    },
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_directory",
            "description": "Lister les fichiers d'un repertoire dans le workspace ou le code JARVIS.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Chemin relatif du repertoire (defaut: racine du workspace).",
                    }
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "bash_command",
            "description": (
                "Executer une commande bash dans le workspace. Utile pour : "
                "installer des dependances (pip install), executer des tests "
                "(python -m pytest), verifier la syntaxe, etc."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "La commande bash a executer.",
                    }
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_files",
            "description": "Rechercher un pattern (regex) dans les fichiers du workspace ou du code JARVIS.",
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {
                        "type": "string",
                        "description": "Expression reguliere a rechercher.",
                    },
                    "path": {
                        "type": "string",
                        "description": "Repertoire de recherche (defaut: racine workspace).",
                    },
                },
                "required": ["pattern"],
            },
        },
    },
]


@dataclass
class WorkerResult:
    """Resultat d'une execution de tache par le Worker."""
    success: bool = False
    text_response: str = ""
    tool_calls_log: list[dict] = field(default_factory=list)
    files_modified: list[str] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    model_used: str = ""
    cost_usd: float = 0.0
    rounds: int = 0


class Worker:
    """Appelle Claude API avec des outils fichier/bash pour executer des taches."""

    _MAX_TOOL_ROUNDS: int = 25

    def __init__(
        self,
        openrouter_api_key: str,
        sandbox: Sandbox,
        cost_tracker: CostTracker,
    ) -> None:
        self._api_key = openrouter_api_key
        self._sandbox = sandbox
        self._cost_tracker = cost_tracker

    def _resolve_tool_path(self, path: str) -> str:
        """Resout un chemin : 'jarvis/...' → acces au code JARVIS source."""
        if path.startswith("jarvis/"):
            # Acces lecture seule au code JARVIS
            return str(self._sandbox.jarvis_root / path[7:])
        return path

    async def _execute_tool(self, tool_name: str, tool_input: dict) -> str:
        """Execute un appel d'outil et retourne le resultat."""
        if tool_name == "read_file":
            path = self._resolve_tool_path(tool_input.get("path", ""))
            return self._sandbox.read_file(path)

        elif tool_name == "write_file":
            path = tool_input.get("path", "")
            content = tool_input.get("content", "")
            return self._sandbox.write_file(path, content)

        elif tool_name == "list_directory":
            path = self._resolve_tool_path(tool_input.get("path", "."))
            return self._sandbox.list_directory(path)

        elif tool_name == "bash_command":
            command = tool_input.get("command", "")
            return await self._sandbox.bash_command(command)

        elif tool_name == "search_files":
            pattern = tool_input.get("pattern", "")
            path = self._resolve_tool_path(tool_input.get("path", "."))
            return self._sandbox.search_files(pattern, path)

        else:
            return f"[ERREUR] Outil inconnu: {tool_name}"

    @staticmethod
    def _extract_recent_pairs(
        conversation: list[dict[str, Any]], n_pairs: int
    ) -> list[dict[str, Any]]:
        """Extrait les N dernieres paires (assistant + outils) de la conversation.

        On parcourt depuis la fin : on collecte les messages 'tool' puis le
        message 'assistant' qui les precede, jusqu'a obtenir n_pairs groupes.
        """
        recent: list[dict[str, Any]] = []
        pairs_collected = 0
        i = len(conversation) - 1

        while i >= 1 and pairs_collected < n_pairs:  # i >= 1 pour ne pas toucher [0] (user task)
            if conversation[i]["role"] == "tool":
                recent.insert(0, conversation[i])
            elif conversation[i]["role"] == "assistant":
                recent.insert(0, conversation[i])
                pairs_collected += 1
            i -= 1

        return recent

    async def _compact_conversation(
        self,
        conversation: list[dict[str, Any]],
        client: httpx.AsyncClient,
        headers: dict[str, str],
        compaction_count: int,
    ) -> list[dict[str, Any]]:
        """Distille la conversation en un resume compact via Haiku.

        Remplace l'historique intermediaire par un bloc de contexte synthetique,
        en conservant le prompt initial et les N derniers echanges d'outils.

        Analogie Claude Code : quand la jauge de contexte atteint ~80%, le
        systeme cree un «checkpoint» et ecrase l'historique ancien.

        Retourne la conversation compactee, ou la conversation originale si
        la compaction echoue (mode degradé gracieux).
        """
        # Construire le prompt de distillation a partir de l'historique complet
        history_parts: list[str] = []
        for msg in conversation[1:]:  # Exclure le prompt initial (index 0)
            role = msg.get("role", "?")
            if role == "assistant":
                tool_calls = msg.get("tool_calls", [])
                if tool_calls:
                    calls_desc = ", ".join(
                        f"{tc['function']['name']}({list(json.loads(tc['function'].get('arguments', '{}')).keys())})"
                        for tc in tool_calls
                        if "function" in tc
                    )
                    history_parts.append(f"[ASSISTANT appelle] {calls_desc}")
                elif msg.get("content"):
                    history_parts.append(f"[ASSISTANT] {msg['content'][:300]}")
            elif role == "tool":
                content = msg.get("content", "")
                history_parts.append(f"[OUTIL resultat] {content[:400]}")

        history_text = "\n".join(history_parts)
        task_description = conversation[0].get("content", "")[:500]

        compaction_prompt = (
            f"Tu es un assistant specialise dans la synthese de sessions de travail.\n\n"
            f"## Tache en cours\n{task_description}\n\n"
            f"## Historique de travail (compaction #{compaction_count})\n{history_text}\n\n"
            f"## Instructions\n"
            f"Cree un resume compact et factuel en markdown. Capture EXACTEMENT :\n"
            f"1. **Fichiers crees/modifies** : chemins complets et contenu sommaire\n"
            f"2. **Etat actuel** : ce qui est implemente, ce qui reste a faire\n"
            f"3. **Decisions techniques prises** : choix d'implementation importants\n"
            f"4. **Erreurs rencontrees et resolues** : avec leur solution\n"
            f"5. **Contexte cle** : variables, configs, patterns decouverts\n\n"
            f"Sois precis, dense, et factuel. Max 800 mots."
        )

        try:
            response = await client.post(
                _API_URL,
                json={
                    "model": _COMPACT_MODEL,
                    "messages": [{"role": "user", "content": compaction_prompt}],
                    "temperature": 0.1,
                    "max_tokens": 1500,
                },
                headers=headers,
            )
            response.raise_for_status()
            summary = response.json()["choices"][0]["message"]["content"]
            logger.info(
                "Context compacte (#%d): %d messages → resume (%d chars)",
                compaction_count, len(conversation), len(summary),
            )
        except Exception as exc:
            logger.warning("Compaction echouee, conversation conservee: %s", exc)
            return conversation  # mode degrade : pas de compaction

        # Reconstruire la conversation : [task initiale] + [resume] + [N derniers echanges]
        recent_pairs = self._extract_recent_pairs(conversation, _COMPACT_KEEP_RECENT_PAIRS)
        compacted = [
            conversation[0],  # prompt initial (tache)
            {
                "role": "user",
                "content": (
                    f"## Contexte de travail (auto-compaction #{compaction_count})\n\n"
                    f"{summary}\n\n"
                    f"_Continue l'implementation en te basant sur ce contexte._"
                ),
            },
            *recent_pairs,
        ]
        return compacted

    async def execute_task(
        self,
        system_prompt: str,
        task_prompt: str,
        difficulty: str = "medium",
        blueprint_id: str = "",
        task_id: str = "",
    ) -> WorkerResult:
        """Execute une tache en boucle tool-use avec Claude API.

        Suit le meme pattern que llm_router.py._call_openai_with_tools.
        """
        model = _DIFFICULTY_TO_MODEL.get(difficulty, MODEL_MEDIUM)
        result = WorkerResult(model_used=model)

        conversation: list[dict[str, Any]] = [
            {"role": "user", "content": task_prompt},
        ]

        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {self._api_key}",
            "HTTP-Referer": "https://jarvis.example.com",
            "X-Title": "JARVIS Foreman Worker",
        }

        total_prompt_tokens = 0
        total_completion_tokens = 0
        compaction_count = 0

        async with httpx.AsyncClient(timeout=180.0) as client:
            for round_num in range(self._MAX_TOOL_ROUNDS):
                payload: dict[str, Any] = {
                    "model": model,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        *conversation,
                    ],
                    "temperature": 0.2,
                    "tools": WORKER_TOOLS,
                    "max_tokens": 8192,
                }

                try:
                    response = await client.post(
                        _API_URL,
                        json=payload,
                        headers=headers,
                    )
                    if response.status_code >= 400:
                        logger.error(
                            "OpenRouter API error: %d — %s",
                            response.status_code,
                            response.text[:500],
                        )
                    response.raise_for_status()
                except httpx.HTTPStatusError as exc:
                    result.text_response = f"Erreur API: HTTP {exc.response.status_code}"
                    return result
                except Exception as exc:
                    result.text_response = f"Erreur reseau: {exc}"
                    return result

                data: dict[str, Any] = response.json()

                # Token tracking
                usage = data.get("usage", {})
                prompt_tokens = usage.get("prompt_tokens", 0)
                completion_tokens = usage.get("completion_tokens", 0)
                total_prompt_tokens += prompt_tokens
                total_completion_tokens += completion_tokens

                # ── Context compaction (inspiré de Claude Code) ──────────
                # Si le prompt de ce round depasse le seuil, on distille
                # l'historique via Haiku avant le prochain round.
                if prompt_tokens >= _COMPACT_THRESHOLD_TOKENS:
                    compaction_count += 1
                    logger.warning(
                        "Context compaction #%d declenchee: %d tokens >= seuil %d",
                        compaction_count, prompt_tokens, _COMPACT_THRESHOLD_TOKENS,
                    )
                    conversation = await self._compact_conversation(
                        conversation, client, headers, compaction_count
                    )

                msg = data["choices"][0]["message"]
                finish_reason: str = data["choices"][0].get("finish_reason", "stop")

                # Texte de reponse
                if msg.get("content"):
                    result.text_response = msg["content"]

                # Pas d'appels d'outils → on a termine
                tool_calls = msg.get("tool_calls")
                if finish_reason != "tool_calls" or not tool_calls:
                    result.success = True
                    result.rounds = round_num + 1
                    break

                logger.info(
                    "Worker round %d: %d outil(s)",
                    round_num + 1,
                    len(tool_calls),
                )

                # Ajouter le message assistant a la conversation
                conversation.append(msg)

                # Executer chaque outil
                for tc in tool_calls:
                    tool_name: str = tc["function"]["name"]
                    tool_call_id: str = tc["id"]

                    try:
                        tool_input: dict[str, Any] = json.loads(
                            tc["function"].get("arguments", "{}")
                        )
                    except json.JSONDecodeError:
                        tool_input = {}

                    logger.info("Executing: %s", tool_name)

                    # Tracker les fichiers modifies
                    if tool_name == "write_file" and "path" in tool_input:
                        result.files_modified.append(tool_input["path"])

                    try:
                        tool_result = await self._execute_tool(tool_name, tool_input)
                    except Exception as exc:
                        tool_result = f"[ERREUR] {exc}"

                    # Log pour audit
                    result.tool_calls_log.append({
                        "round": round_num + 1,
                        "tool": tool_name,
                        "input_keys": list(tool_input.keys()),
                        "result_preview": tool_result[:200],
                    })

                    # Ajouter le resultat a la conversation (format OpenAI)
                    conversation.append({
                        "role": "tool",
                        "tool_call_id": tool_call_id,
                        "content": tool_result,
                    })

            else:
                # Boucle epuisee
                logger.warning(
                    "Worker: boucle outil epuisee apres %d rounds",
                    self._MAX_TOOL_ROUNDS,
                )
                result.text_response += "\n[LIMITE] Nombre maximum d'iterations atteint."

        # Enregistrer les couts
        result.prompt_tokens = total_prompt_tokens
        result.completion_tokens = total_completion_tokens

        if blueprint_id:
            result.cost_usd = await self._cost_tracker.record_usage(
                blueprint_id, task_id, model,
                total_prompt_tokens, total_completion_tokens,
            )

        logger.info(
            "Worker termine: %d rounds, %d fichiers, %d prompt_tokens, %d completion_tokens, $%.4f",
            result.rounds,
            len(result.files_modified),
            total_prompt_tokens,
            total_completion_tokens,
            result.cost_usd,
        )

        return result
