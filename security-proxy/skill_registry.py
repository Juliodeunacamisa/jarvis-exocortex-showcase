"""Skill registry — maps tool definitions to real skill functions.

Provides:
1. TOOL_DEFINITIONS: list of Anthropic-format tool schemas for the API call.
2. OPENAI_TOOL_DEFINITIONS: same tools in OpenAI function-calling format
   (used by OpenRouter and other OpenAI-compatible providers).
3. execute_tool(name, input): dispatches a tool call to the matching skill
   function, executes it, and returns a JSON-serialisable result.

Skills are loaded from /opt/openclaw/skills (mounted read-only in Docker).
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import sys
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Ensure skills directory is importable
# ---------------------------------------------------------------------------

_SKILLS_DIR = Path("/opt/openclaw/skills")
if _SKILLS_DIR.is_dir() and str(_SKILLS_DIR) not in sys.path:
    sys.path.insert(0, str(_SKILLS_DIR))

# Fallback for local dev (not in Docker)
_LOCAL_SKILLS_DIR = Path(__file__).resolve().parent.parent / "skills"
if _LOCAL_SKILLS_DIR.is_dir() and str(_LOCAL_SKILLS_DIR) not in sys.path:
    sys.path.insert(0, str(_LOCAL_SKILLS_DIR))


# ---------------------------------------------------------------------------
# Tool definitions (Anthropic format)
# ---------------------------------------------------------------------------

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    # ── Vault tools ──────────────────────────────────────────────────────
    {
        "name": "vault_read",
        "description": "Lire un fichier du vault Obsidian. Tous les anneaux accessibles en lecture.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Chemin relatif au vault (ex: '00_Meta_OS/Dashboard.md')",
                },
            },
            "required": ["path"],
        },
    },
    {
        "name": "vault_write",
        "description": "Ecrire du contenu dans un fichier du vault (Anneau 2 ou 3 uniquement). Ecrase le contenu existant.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Chemin relatif au vault."},
                "content": {"type": "string", "description": "Contenu texte a ecrire."},
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": "vault_append",
        "description": "Ajouter du contenu a la fin d'un fichier existant du vault (Anneau 1-3).",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Chemin relatif au vault."},
                "content": {"type": "string", "description": "Contenu a ajouter."},
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": "vault_search",
        "description": "Recherche dans le vault via GraphRAG (semantique + graphe). Fallback regex si GraphRAG indisponible.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Requete de recherche."},
                "max_results": {"type": "integer", "description": "Nombre max de resultats (defaut 10).", "default": 10},
                "use_graph": {"type": "boolean", "description": "Utiliser l'expansion graphe (defaut true).", "default": True},
                "directory": {"type": "string", "description": "Repertoire optionnel pour limiter la recherche."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "vault_list",
        "description": "Lister les fichiers d'un repertoire du vault.",
        "input_schema": {
            "type": "object",
            "properties": {
                "directory": {"type": "string", "description": "Chemin relatif du repertoire."},
            },
            "required": ["directory"],
        },
    },
    {
        "name": "vault_create",
        "description": "Creer un nouveau fichier dans le vault. Force dans 99_Inbox/_agent_ si le chemin ne commence pas par ce prefixe.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Chemin souhaite (sera ajuste si necessaire)."},
                "content": {"type": "string", "description": "Contenu du fichier."},
            },
            "required": ["path", "content"],
        },
    },
    # ── Memory tools ─────────────────────────────────────────────────────
    {
        "name": "memory_note",
        "description": "Sauvegarder une note/memoire rapide pour rappel ulterieur dans le vault.",
        "input_schema": {
            "type": "object",
            "properties": {
                "content": {"type": "string", "description": "Contenu de la memoire."},
                "category": {"type": "string", "description": "Categorie (defaut 'general').", "default": "general"},
                "tags": {"type": "array", "items": {"type": "string"}, "description": "Tags optionnels."},
            },
            "required": ["content"],
        },
    },
    {
        "name": "learning_log",
        "description": "Consigner un apprentissage ou insight dans le vault.",
        "input_schema": {
            "type": "object",
            "properties": {
                "topic": {"type": "string", "description": "Sujet de l'apprentissage."},
                "insight": {"type": "string", "description": "L'insight ou la lecon apprise."},
                "source": {"type": "string", "description": "Origine (URL, livre, conversation...)."},
                "confidence": {"type": "string", "enum": ["low", "medium", "high"], "description": "Niveau de confiance.", "default": "medium"},
            },
            "required": ["topic", "insight"],
        },
    },
    {
        "name": "recall",
        "description": "Rechercher dans les memoires et apprentissages sauvegardes via GraphRAG.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Requete de recherche."},
                "limit": {"type": "integer", "description": "Nombre max de resultats (defaut 5).", "default": 5},
            },
            "required": ["query"],
        },
    },
    {
        "name": "summarize_recent_memories",
        "description": "Lister les memoires et apprentissages recents (N derniers jours).",
        "input_schema": {
            "type": "object",
            "properties": {
                "days": {"type": "integer", "description": "Nombre de jours a remonter (defaut 7).", "default": 7},
            },
            "required": [],
        },
    },
    # ── Web search & browse ──────────────────────────────────────────────
    {
        "name": "web_search",
        "description": "Recherche web via SearXNG (meta-moteur auto-heberge). Lecture seule.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Requete de recherche."},
                "num_results": {"type": "integer", "description": "Nombre de resultats (defaut 10, max 50).", "default": 10},
                "categories": {"type": "string", "description": "Categories SearXNG (general, news, science...).", "default": "general"},
            },
            "required": ["query"],
        },
    },
    {
        "name": "web_browse",
        "description": "Naviguer vers une URL et extraire le contenu texte via Browserless/Playwright.",
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "URL a visiter (http:// ou https://)."},
                "extract_text": {"type": "boolean", "description": "Extraire le contenu texte (defaut true).", "default": True},
            },
            "required": ["url"],
        },
    },
    {
        "name": "deep_research",
        "description": "Recherche approfondie multi-sources : SearXNG + navigation des top N pages + extraction des passages pertinents. Retourne un dict structure avec attribution des sources.",
        "input_schema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Question ou sujet de recherche."},
                "depth": {"type": "integer", "description": "Nombre de sources a naviguer (1-8, defaut 3).", "default": 3},
                "categories": {"type": "string", "description": "Categories SearXNG.", "default": "general"},
            },
            "required": ["query"],
        },
    },
    # ── Email tools ──────────────────────────────────────────────────────
    {
        "name": "email_draft",
        "description": "Creer un brouillon d'email pour approbation (action ORANGE — necessite confirmation WhatsApp).",
        "input_schema": {
            "type": "object",
            "properties": {
                "to": {"type": "string", "description": "Adresse email du destinataire."},
                "subject": {"type": "string", "description": "Objet de l'email."},
                "body": {"type": "string", "description": "Corps de l'email."},
            },
            "required": ["to", "subject", "body"],
        },
    },
    # ── Calendar & reminders ─────────────────────────────────────────────
    {
        "name": "create_reminder",
        "description": "Creer un rappel sous forme de fichier Markdown dans 99_Inbox/.",
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Titre du rappel."},
                "datetime_str": {"type": "string", "description": "Date/heure d'echeance (ISO ou lisible)."},
                "description": {"type": "string", "description": "Description detaillee optionnelle."},
            },
            "required": ["title", "datetime_str"],
        },
    },
    {
        "name": "list_reminders",
        "description": "Lister tous les rappels en attente dans 99_Inbox/.",
        "input_schema": {
            "type": "object",
            "properties": {},
            "required": [],
        },
    },
    {
        "name": "complete_reminder",
        "description": "Archiver un rappel termine.",
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Nom du fichier rappel ou chemin complet."},
            },
            "required": ["path"],
        },
    },
    # ── Scheduler ────────────────────────────────────────────────────────
    {
        "name": "scheduler_create",
        "description": "Creer une tache planifiee proactive (cron + action + niveau d'autonomie).",
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Nom unique de la tache."},
                "cron": {"type": "string", "description": "Expression cron 5 champs (ex: '0 6 * * *')."},
                "action": {"type": "string", "description": "Description/prompt de l'action a executer."},
                "level": {"type": "string", "enum": ["GREEN", "YELLOW", "ORANGE"], "description": "Niveau d'autonomie.", "default": "GREEN"},
            },
            "required": ["name", "cron", "action"],
        },
    },
    {
        "name": "scheduler_list",
        "description": "Lister toutes les taches planifiees.",
        "input_schema": {
            "type": "object",
            "properties": {
                "enabled_only": {"type": "boolean", "description": "Uniquement les taches actives (defaut true).", "default": True},
            },
            "required": [],
        },
    },
    {
        "name": "scheduler_toggle",
        "description": "Activer ou desactiver une tache planifiee.",
        "input_schema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Nom de la tache."},
                "enabled": {"type": "boolean", "description": "True pour activer, False pour desactiver."},
            },
            "required": ["name", "enabled"],
        },
    },
    # ── Social tools ─────────────────────────────────────────────────────
    {
        "name": "instagram_draft",
        "description": "Creer un brouillon de post Instagram (action ORANGE — necessite approbation).",
        "input_schema": {
            "type": "object",
            "properties": {
                "content": {"type": "string", "description": "Description du contenu visuel ou URL de l'image."},
                "caption": {"type": "string", "description": "Legende du post."},
                "hashtags": {"type": "array", "items": {"type": "string"}, "description": "Liste de hashtags."},
            },
            "required": ["content", "caption"],
        },
    },
    {
        "name": "instagram_post",
        "description": "Publier un brouillon Instagram approuve via l'API Instagram Graph.",
        "input_schema": {
            "type": "object",
            "properties": {
                "draft_path": {"type": "string", "description": "Chemin vers le fichier brouillon dans le vault."},
            },
            "required": ["draft_path"],
        },
    },
    {
        "name": "social_analytics",
        "description": "Recuperer les analytics Instagram (impressions, reach, vues profil).",
        "input_schema": {
            "type": "object",
            "properties": {
                "platform": {"type": "string", "description": "Plateforme (actuellement 'instagram' uniquement).", "default": "instagram"},
                "period": {"type": "string", "enum": ["7d", "30d", "90d"], "description": "Periode d'analyse.", "default": "7d"},
            },
            "required": [],
        },
    },
    # ── Productivity tools ───────────────────────────────────────────────
    {
        "name": "summarize_url",
        "description": "Recuperer le contenu texte d'une URL et retourner les N premiers mots.",
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "URL a resumer."},
                "max_words": {"type": "integer", "description": "Nombre max de mots (defaut 200).", "default": 200},
            },
            "required": ["url"],
        },
    },
    {
        "name": "translate",
        "description": "Creer une demande de traduction sous forme de note Markdown dans le vault.",
        "input_schema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Texte a traduire."},
                "target_language": {"type": "string", "description": "Code langue cible (defaut 'fr').", "default": "fr"},
                "source_language": {"type": "string", "description": "Code langue source (defaut 'auto').", "default": "auto"},
            },
            "required": ["text"],
        },
    },
    {
        "name": "pdf_extract",
        "description": "Extraire le texte d'un fichier PDF local via PyMuPDF.",
        "input_schema": {
            "type": "object",
            "properties": {
                "file_path": {"type": "string", "description": "Chemin absolu vers le fichier PDF."},
                "max_pages": {"type": "integer", "description": "Nombre max de pages a extraire (defaut 10).", "default": 10},
            },
            "required": ["file_path"],
        },
    },
    {
        "name": "create_learning_note",
        "description": "Creer une note d'apprentissage structuree dans le vault.",
        "input_schema": {
            "type": "object",
            "properties": {
                "topic": {"type": "string", "description": "Sujet de la note."},
                "content": {"type": "string", "description": "Contenu initial de la note."},
                "tags": {"type": "array", "items": {"type": "string"}, "description": "Tags Obsidian optionnels."},
            },
            "required": ["topic", "content"],
        },
    },
    # ── Auto-amélioration ────────────────────────────────────────────────
    {
        "name": "request_improvement",
        "description": (
            "Signaler un manque de capacité et déclencher une boucle d'amélioration autonome. "
            "À appeler IMMÉDIATEMENT quand un outil échoue ou retourne une erreur. "
            "Ne jamais dire 'je ne peux pas' sans appeler cet outil d'abord. "
            "L'improvement-worker traitera la demande, appellera Claude pour générer "
            "un correctif, et notifiera the Operator via WhatsApp pour validation (APPROVE {id})."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "gap": {
                    "type": "string",
                    "description": (
                        "Description précise du manque ou de l'erreur. "
                        "Ex: 'pdf_extract échoue: ImportError PyMuPDF non installé' "
                        "Ex: 'vault_search indisponible: GraphRAG connexion refusée'"
                    ),
                },
                "context": {
                    "type": "string",
                    "description": "Ce que the Operator voulait faire quand le problème est survenu.",
                    "default": "",
                },
                "urgency": {
                    "type": "string",
                    "enum": ["low", "medium", "high"],
                    "description": "Niveau d'urgence de la demande.",
                    "default": "medium",
                },
            },
            "required": ["gap"],
        },
    },
    # ── AgentOps relay (abonnements d'abord) ─────────────────────────────
    {
        "name": "agentops_create_mission",
        "description": (
            "Créer une mission AgentOps Markdown dans le vault pour déléguer une tâche "
            "à Codex, Claude Code, Gemini, Perplexity ou un humain sans lancer Foreman "
            "ni dépenser d'API automatiquement. À privilégier pour le coding, les "
            "handoffs inter-agents et les améliorations non urgentes."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Titre court de la mission."},
                "mission": {"type": "string", "description": "Ce qu'il faut accomplir."},
                "why": {"type": "string", "description": "Valeur stratégique pour the Operator.", "default": ""},
                "context": {"type": "string", "description": "Contexte EXOCORTEX ou conversationnel.", "default": ""},
                "current_state": {"type": "string", "description": "État actuel et blocages connus.", "default": ""},
                "allowed_scope": {"type": "array", "items": {"type": "string"}, "description": "Dossiers/fichiers autorisés."},
                "out_of_scope": {"type": "string", "description": "Ce que l'agent ne doit pas toucher.", "default": ""},
                "acceptance_criteria": {"type": "array", "items": {"type": "string"}, "description": "Critères de réussite."},
                "budget_policy": {"type": "string", "description": "Politique de budget.", "default": "subscriptions_first"},
                "risk": {"type": "string", "enum": ["low", "medium", "high"], "description": "Niveau de risque.", "default": "medium"},
                "recommended_agent": {"type": "string", "enum": ["codex", "claude", "gemini", "perplexity", "human"], "description": "Artisan IA recommandé.", "default": "codex"},
                "handoff_expected": {"type": "string", "description": "Format de compte rendu attendu.", "default": ""},
                "graphrag_findings": {"type": "string", "description": "Résultats GraphRAG pertinents.", "default": ""},
            },
            "required": ["title", "mission"],
        },
    },
    {
        "name": "agentops_request_improvement",
        "description": (
            "Créer une mission d'amélioration AgentOps quand JARVIS rencontre une limite, "
            "au lieu de lancer directement une boucle Foreman/API coûteuse. Utilise "
            "GraphRAG si nécessaire, puis place le travail dans requests_pending/."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "gap": {"type": "string", "description": "Limite ou erreur rencontrée."},
                "context": {"type": "string", "description": "Ce que the Operator voulait faire.", "default": ""},
                "urgency": {"type": "string", "enum": ["low", "medium", "high"], "description": "Urgence.", "default": "medium"},
                "related_files": {"type": "array", "items": {"type": "string"}, "description": "Fichiers/dossiers concernés."},
                "recommended_agent": {"type": "string", "enum": ["codex", "claude", "gemini", "perplexity", "human"], "description": "Artisan recommandé.", "default": "codex"},
                "graphrag_findings": {"type": "string", "description": "Contexte GraphRAG pertinent.", "default": ""},
            },
            "required": ["gap"],
        },
    },
    {
        "name": "agentops_list_missions",
        "description": "Lister les missions AgentOps en attente, prises, archivées ou les handoffs.",
        "input_schema": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["pending", "claimed", "archived", "handoffs"], "description": "Type d'éléments à lister.", "default": "pending"},
                "limit": {"type": "integer", "description": "Nombre maximum de résultats.", "default": 10},
            },
            "required": [],
        },
    },
    # ── Foreman (Chef de Chantier) ─────────────────────────────────────
    {
        "name": "foreman_submit_blueprint",
        "description": (
            "Soumettre un Blueprint au Foreman pour implementation autonome. "
            "Le Foreman analysera le Blueprint, creera un plan d'implementation, "
            "et demandera l'approbation de the Operator via WhatsApp avant de lancer le travail. "
            "Un Blueprint est un document Markdown decrivant un projet a implementer."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "title": {"type": "string", "description": "Titre du projet."},
                "blueprint_markdown": {
                    "type": "string",
                    "description": (
                        "Contenu Markdown du Blueprint. Doit inclure les sections : "
                        "Objectif, Etapes, Criteres d'acceptation. "
                        "Peut aussi inclure : Contraintes, Budget, Contexte technique."
                    ),
                },
                "budget_usd": {
                    "type": "number",
                    "description": "Budget maximum en USD (defaut 10).",
                    "default": 10.0,
                },
            },
            "required": ["title", "blueprint_markdown"],
        },
    },
    {
        "name": "foreman_status",
        "description": "Voir le statut d'un Blueprint ou de tous les Blueprints actifs dans le Foreman.",
        "input_schema": {
            "type": "object",
            "properties": {
                "blueprint_id": {
                    "type": "string",
                    "description": "ID du Blueprint (optionnel, vide = tous les actifs).",
                    "default": "",
                },
            },
            "required": [],
        },
    },
    {
        "name": "foreman_pause",
        "description": "Mettre en pause un Blueprint en cours d'execution dans le Foreman.",
        "input_schema": {
            "type": "object",
            "properties": {
                "blueprint_id": {"type": "string", "description": "ID du Blueprint a mettre en pause."},
            },
            "required": ["blueprint_id"],
        },
    },
    {
        "name": "foreman_resume",
        "description": "Reprendre un Blueprint en pause dans le Foreman.",
        "input_schema": {
            "type": "object",
            "properties": {
                "blueprint_id": {"type": "string", "description": "ID du Blueprint a reprendre."},
            },
            "required": ["blueprint_id"],
        },
    },
    # ── Instagram / Media analysis ──────────────────────────────────────
    {
        "name": "analyze_instagram_video",
        "description": (
            "Analyser le contenu d'une video Instagram a partir de son URL. "
            "Telecharge la video via yt-dlp, extrait l'audio, le transcrit avec Whisper, "
            "extrait des frames cles, analyse le tout avec Claude Vision, "
            "et sauvegarde un resume structure dans le vault (99_Inbox/)."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "url": {
                    "type": "string",
                    "description": "URL Instagram (post, reel ou story).",
                },
            },
            "required": ["url"],
        },
    },
    # ── Code orchestration ───────────────────────────────────────────────
    {
        "name": "code_request_claude",
        "description": "Formuler et sauvegarder une requete de coding structuree pour Claude Code CLI dans le vault. Cree un document Markdown dans 99_Inbox/ avec la tache, le contexte et les fichiers concernes.",
        "input_schema": {
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "Description de ce qui doit etre code ou modifie."},
                "context": {"type": "string", "description": "Contexte additionnel (architecture, contraintes...)."},
                "files": {"type": "array", "items": {"type": "string"}, "description": "Fichiers concernes."},
            },
            "required": ["task"],
        },
    },
    {
        "name": "code_request_gemini",
        "description": "Formuler et sauvegarder une requete de coding structuree pour Gemini CLI dans le vault.",
        "input_schema": {
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "Description de ce qui doit etre code ou modifie."},
                "context": {"type": "string", "description": "Contexte additionnel."},
                "model": {"type": "string", "description": "Modele Gemini cible (defaut gemini-2.0-flash).", "default": "gemini-2.0-flash"},
            },
            "required": ["task"],
        },
    },
    {
        "name": "code_review",
        "description": "Generer une checklist de code review structuree dans le vault.",
        "input_schema": {
            "type": "object",
            "properties": {
                "description": {"type": "string", "description": "Ce qui a ete change et pourquoi."},
                "diff_or_path": {"type": "string", "description": "Diff unifie ou chemin des fichiers modifies."},
                "checklist": {"type": "array", "items": {"type": "string"}, "description": "Items de checklist personnalises."},
            },
            "required": ["description"],
        },
    },
]


# ---------------------------------------------------------------------------
# OpenAI function-calling format (for OpenRouter and compatible providers)
# ---------------------------------------------------------------------------


def _convert_to_openai_tools(
    anthropic_tools: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Convert Anthropic tool definitions to OpenAI function-calling format.

    Anthropic: {"name", "description", "input_schema": {JSON Schema}}
    OpenAI:    {"type": "function", "function": {"name", "description", "parameters": {JSON Schema}}}
    """
    return [
        {
            "type": "function",
            "function": {
                "name": tool["name"],
                "description": tool["description"],
                "parameters": tool["input_schema"],
            },
        }
        for tool in anthropic_tools
    ]


OPENAI_TOOL_DEFINITIONS: list[dict[str, Any]] = _convert_to_openai_tools(
    TOOL_DEFINITIONS
)


# ---------------------------------------------------------------------------
# Lazy module cache
# ---------------------------------------------------------------------------

_module_cache: dict[str, Any] = {}


def _get_module(module_name: str) -> Any:
    """Import a skill module lazily and cache it."""
    if module_name not in _module_cache:
        try:
            _module_cache[module_name] = importlib.import_module(module_name)
            logger.info("Skill module loaded: %s", module_name)
        except ImportError as exc:
            logger.error("Cannot import skill module %s: %s", module_name, exc)
            raise
    return _module_cache[module_name]


# ---------------------------------------------------------------------------
# Tool → (module, function) dispatch table
# ---------------------------------------------------------------------------

_DISPATCH: dict[str, tuple[str, str]] = {
    # vault_tools.py
    "vault_read": ("vault_tools", "vault_read"),
    "vault_write": ("vault_tools", "vault_write"),
    "vault_append": ("vault_tools", "vault_append"),
    "vault_search": ("vault_tools", "vault_search"),
    "vault_list": ("vault_tools", "vault_list"),
    "vault_create": ("vault_tools", "vault_create"),
    # memory_tools.py
    "memory_note": ("memory_tools", "memory_note"),
    "learning_log": ("memory_tools", "learning_log"),
    "recall": ("memory_tools", "recall"),
    "summarize_recent_memories": ("memory_tools", "summarize_recent_memories"),
    # web_search.py
    "web_search": ("web_search", "web_search"),
    # web_browse.py
    "web_browse": ("web_browse", "web_browse"),
    # deep_research.py
    "deep_research": ("deep_research", "deep_research"),
    # email_tools.py
    "email_draft": ("email_tools", "email_draft"),
    # calendar_tools.py
    "create_reminder": ("calendar_tools", "create_reminder"),
    "list_reminders": ("calendar_tools", "list_reminders"),
    "complete_reminder": ("calendar_tools", "complete_reminder"),
    # scheduler.py
    "scheduler_create": ("scheduler", "scheduler_create"),
    "scheduler_list": ("scheduler", "scheduler_list"),
    "scheduler_toggle": ("scheduler", "scheduler_toggle"),
    # social_tools.py
    "instagram_draft": ("social_tools", "instagram_draft"),
    "instagram_post": ("social_tools", "instagram_post"),
    "social_analytics": ("social_tools", "social_analytics"),
    # productivity_tools.py
    "summarize_url": ("productivity_tools", "summarize_url"),
    "translate": ("productivity_tools", "translate"),
    "pdf_extract": ("productivity_tools", "pdf_extract"),
    "create_learning_note": ("productivity_tools", "create_learning_note"),
    # improvement_tools.py
    "request_improvement": ("improvement_tools", "request_improvement"),
    # agentops_tools.py
    "agentops_create_mission": ("agentops_tools", "agentops_create_mission"),
    "agentops_request_improvement": ("agentops_tools", "agentops_request_improvement"),
    "agentops_list_missions": ("agentops_tools", "agentops_list_missions"),
    # foreman_tools.py
    "foreman_submit_blueprint": ("foreman_tools", "foreman_submit_blueprint"),
    "foreman_status": ("foreman_tools", "foreman_status"),
    "foreman_pause": ("foreman_tools", "foreman_pause"),
    "foreman_resume": ("foreman_tools", "foreman_resume"),
    # instagram_tools.py
    "analyze_instagram_video": ("instagram_tools", "analyze_instagram_video"),
    # code_orchestration.py
    "code_request_claude": ("code_orchestration", "code_request_claude"),
    "code_request_gemini": ("code_orchestration", "code_request_gemini"),
    "code_review": ("code_orchestration", "code_review"),
}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


async def execute_tool(tool_name: str, tool_input: dict[str, Any]) -> str:
    """Execute a tool by name with the given input and return a JSON string.

    Handles both sync and async skill functions transparently.

    Args:
        tool_name: Name of the tool (must exist in _DISPATCH).
        tool_input: Dictionary of input parameters for the tool.

    Returns:
        JSON-encoded string of the tool result.
    """
    if tool_name not in _DISPATCH:
        error_msg = f"Outil inconnu : '{tool_name}'"
        logger.error("execute_tool: %s", error_msg)
        return json.dumps({"error": error_msg})

    module_name, func_name = _DISPATCH[tool_name]

    try:
        module = _get_module(module_name)
        func = getattr(module, func_name)
    except (ImportError, AttributeError) as exc:
        error_msg = f"Impossible de charger l'outil {tool_name}: {exc}"
        logger.error("execute_tool: %s", error_msg)
        return json.dumps({"error": error_msg})

    try:
        result = func(**tool_input)

        # Handle coroutines (async functions)
        if asyncio.iscoroutine(result):
            result = await result

        # Serialize the result
        if isinstance(result, str):
            return result
        return json.dumps(result, ensure_ascii=False, default=str)

    except Exception as exc:
        error_msg = f"Erreur lors de l'execution de {tool_name}: {exc}"
        logger.exception("execute_tool: %s", error_msg)
        return json.dumps({"error": error_msg})
