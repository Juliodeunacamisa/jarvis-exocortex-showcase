"""Blueprint Parser — transforme un Markdown en plan de taches structure.

Parse les sections du Blueprint (Objectif, Contraintes, Etapes, Criteres)
puis appelle Claude API (Opus) pour generer un plan de taches precis
avec descriptions detaillees, fichiers attendus et criteres de verification.
"""

from __future__ import annotations

import json
import logging
import re

import httpx

logger = logging.getLogger(__name__)

_API_URL: str = "https://openrouter.ai/api/v1/chat/completions"
_PLANNING_MODEL: str = "anthropic/claude-opus-4-6"
_TIMEOUT: float = 120.0  # Planning peut etre long


class BlueprintParser:
    """Parse et planifie un Blueprint Markdown."""

    def __init__(self, openrouter_api_key: str) -> None:
        self._api_key = openrouter_api_key

    def _extract_sections(self, markdown: str) -> dict[str, str]:
        """Extrait les sections du Blueprint a partir des headers Markdown."""
        sections: dict[str, str] = {}
        current_section = "intro"
        current_content: list[str] = []

        for line in markdown.splitlines():
            header_match = re.match(r"^#{1,3}\s+(.+)$", line)
            if header_match:
                # Sauvegarder la section precedente
                if current_content:
                    sections[current_section.lower().strip()] = "\n".join(current_content).strip()
                current_section = header_match.group(1)
                current_content = []
            else:
                current_content.append(line)

        # Sauvegarder la derniere section
        if current_content:
            sections[current_section.lower().strip()] = "\n".join(current_content).strip()

        return sections

    def _find_section(self, sections: dict[str, str], *keywords: str) -> str:
        """Trouve une section par mots-cles dans le titre."""
        for key, value in sections.items():
            for keyword in keywords:
                if keyword in key:
                    return value
        return ""

    async def parse_and_plan(
        self, markdown: str, codebase_context: str = ""
    ) -> dict:
        """Parse le Blueprint et genere un plan de taches via Claude API.

        Returns:
            {
                "success": True/False,
                "goal": str,
                "constraints": list[str],
                "acceptance_criteria": list[str],
                "tasks": [
                    {
                        "title": str,
                        "description": str,
                        "expected_files": list[str],
                        "verification": {"type": "syntax|test|endpoint|custom", ...},
                        "difficulty": "easy|medium|hard"
                    }
                ],
                "error": str | None
            }
        """
        # Extraction des sections
        sections = self._extract_sections(markdown)

        goal = self._find_section(sections, "objectif", "goal", "but", "intro")
        constraints_text = self._find_section(sections, "contrainte", "constraint", "regle")
        steps_text = self._find_section(sections, "etape", "step", "tache", "plan")
        acceptance_text = self._find_section(
            sections, "critere", "acceptance", "validation", "succes"
        )
        context_text = self._find_section(sections, "contexte", "context", "technique")
        budget_text = self._find_section(sections, "budget", "cout", "cost")

        # Extraire les contraintes en liste
        constraints = [
            line.strip("- ").strip()
            for line in constraints_text.splitlines()
            if line.strip().startswith("-") or line.strip().startswith("*")
        ]

        # Extraire les criteres d'acceptation
        acceptance = [
            line.strip("- []").strip()
            for line in acceptance_text.splitlines()
            if line.strip()
        ]

        # Appel a Claude pour generer le plan de taches detaille
        system_prompt = (
            "Tu es un architecte logiciel senior specialise en Python/Docker/FastAPI. "
            "On te donne un Blueprint de projet (objectif + etapes brutes + contexte). "
            "Tu dois produire un plan d'implementation precis sous forme de taches JSON.\n\n"
            "Chaque tache doit etre ATOMIQUE : une seule unite de travail "
            "qu'un codeur IA peut accomplir en une session.\n\n"
            "Reponds UNIQUEMENT avec un JSON valide, sans markdown, sans explication."
        )

        user_prompt = f"""Analyse ce Blueprint et genere un plan de taches detaille.

## Objectif
{goal or "(non precise — deduis-le du contenu)"}

## Etapes brutes (fournies par le demandeur)
{steps_text or "(aucune — genere les etapes toi-meme)"}

## Contraintes
{constraints_text or "(aucune)"}

## Criteres d'acceptation
{acceptance_text or "(aucun specifie)"}

## Contexte technique
{context_text}

## Structure du codebase existant
{codebase_context[:3000] if codebase_context else "(non disponible)"}

## Blueprint complet (brut)
{markdown[:5000]}

---

Genere un JSON avec cette structure exacte :
{{
  "tasks": [
    {{
      "title": "Titre court et precis de la tache",
      "description": "Description detaillee de ce qu'il faut faire, avec les noms de fichiers, fonctions, imports necessaires. Sois TRES precis.",
      "expected_files": ["chemin/fichier1.py", "chemin/fichier2.py"],
      "verification": {{
        "type": "syntax",
        "description": "Comment verifier que la tache est reussie"
      }},
      "difficulty": "easy|medium|hard"
    }}
  ]
}}

IMPORTANT:
- Maximum 10 taches par Blueprint
- Chaque tache doit etre independante et testable
- Ordonne les taches par dependance (les fondations d'abord)
- "difficulty" determine le modele utilise (easy=Sonnet, hard=Opus)
- Les fichiers dans "expected_files" sont relatifs au workspace
"""

        try:
            async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
                response = await client.post(
                    _API_URL,
                    headers={
                        "Authorization": f"Bearer {self._api_key}",
                        "Content-Type": "application/json",
                        "HTTP-Referer": "https://jarvis.example.com",
                        "X-Title": "JARVIS Foreman",
                    },
                    json={
                        "model": _PLANNING_MODEL,
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt},
                        ],
                        "temperature": 0.2,
                        "max_tokens": 4096,
                    },
                )
                response.raise_for_status()
                data = response.json()
                content = data["choices"][0]["message"]["content"].strip()

                # Nettoyer le JSON (enlever markdown si present)
                content = re.sub(r"^```json\s*\n?", "", content)
                content = re.sub(r"\n?```\s*$", "", content)
                content = content.strip()

                plan = json.loads(content)
                tasks = plan.get("tasks", [])

                if not tasks:
                    return {
                        "success": False,
                        "error": "Le plan genere ne contient aucune tache.",
                        "goal": goal,
                        "constraints": constraints,
                        "acceptance_criteria": acceptance,
                        "tasks": [],
                    }

                logger.info(
                    "Plan genere: %d taches pour Blueprint", len(tasks)
                )
                return {
                    "success": True,
                    "goal": goal,
                    "constraints": constraints,
                    "acceptance_criteria": acceptance,
                    "tasks": tasks,
                    "error": None,
                }

        except json.JSONDecodeError as exc:
            logger.error("JSON invalide dans la reponse Claude: %s", exc)
            return {
                "success": False,
                "error": f"Reponse Claude non parseable: {exc}",
                "goal": goal,
                "constraints": constraints,
                "acceptance_criteria": acceptance,
                "tasks": [],
            }
        except httpx.HTTPStatusError as exc:
            error = f"API error HTTP {exc.response.status_code}: {exc.response.text[:200]}"
            logger.error("Planning failed: %s", error)
            return {
                "success": False, "error": error,
                "goal": goal, "constraints": constraints,
                "acceptance_criteria": acceptance, "tasks": [],
            }
        except Exception as exc:
            logger.exception("Erreur inattendue lors du planning")
            return {
                "success": False, "error": str(exc),
                "goal": goal, "constraints": constraints,
                "acceptance_criteria": acceptance, "tasks": [],
            }
