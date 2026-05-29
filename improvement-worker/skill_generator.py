"""Skill Generator — génère du code Python via Claude API.

Appelle Claude (claude-sonnet-4-6 via OpenRouter) avec :
- La description du manque identifié par JARVIS
- Les fichiers de skills existants comme exemples de format
- Des contraintes de sécurité strictes

Retourne le code Python généré + une description courte.
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path

import httpx

logger = logging.getLogger(__name__)

OPENROUTER_API_KEY: str = os.getenv("OPENROUTER_API_KEY", "")
SKILLS_DIR: Path = Path(os.getenv("SKILLS_DIR", "/opt/openclaw/skills"))

# Modèle pour la génération de code (Sonnet = bon rapport qualité/coût)
_MODEL: str = "anthropic/claude-sonnet-4-6"
_API_URL: str = "https://openrouter.ai/api/v1/chat/completions"
_TIMEOUT: float = 60.0

# Patterns interdits dans le code généré (safety check basique)
_FORBIDDEN_PATTERNS: list[re.Pattern] = [
    re.compile(r"\bos\.system\b"),
    re.compile(r"\bsubprocess\b"),
    re.compile(r"\beval\s*\("),
    re.compile(r"\bexec\s*\("),
    re.compile(r"\b__import__\s*\("),
    re.compile(r"\bopen\s*\([^)]*[\"\']/etc"),
    re.compile(r"\bopen\s*\([^)]*[\"\']/proc"),
    re.compile(r"\bopen\s*\([^)]*[\"\']~"),
    re.compile(r"\bshutil\.rmtree\b"),
    re.compile(r"\bos\.remove\b"),
    re.compile(r"\bos\.unlink\b"),
]


def _load_skill_examples() -> str:
    """Charge les 2 premiers skills existants comme exemples de format."""
    examples: list[str] = []
    try:
        skill_files = sorted(SKILLS_DIR.glob("*.py"))[:2]
        for skill_file in skill_files:
            if skill_file.name.startswith("_"):
                continue
            content = skill_file.read_text(encoding="utf-8")
            # Limiter à 100 lignes par exemple
            lines = content.splitlines()[:100]
            examples.append(f"# === Exemple: {skill_file.name} ===\n" + "\n".join(lines))
    except Exception as exc:
        logger.warning("Could not load skill examples: %s", exc)
    return "\n\n".join(examples) if examples else ""


def safety_check(code: str) -> tuple[bool, str]:
    """Vérifie que le code généré ne contient pas de patterns dangereux.

    Returns:
        (is_safe, reason) — True si safe, False + raison si problème détecté.
    """
    for pattern in _FORBIDDEN_PATTERNS:
        match = pattern.search(code)
        if match:
            return False, f"Pattern interdit détecté: {match.group()}"
    return True, "ok"


def extract_skill_name(code: str, gap: str) -> str:
    """Extrait le nom du skill depuis le code Python généré."""
    # Cherche la première fonction def xxx(
    match = re.search(r"^def\s+(\w+)\s*\(", code, re.MULTILINE)
    if match:
        return match.group(1)
    # Fallback: dérive du gap
    slug = re.sub(r"[^a-z0-9]+", "_", gap.lower())[:30].strip("_")
    return f"skill_{slug}"


async def generate_skill(gap: str, context: str) -> dict:
    """Appelle Claude API pour générer un skill Python correctif.

    Args:
        gap: Description du manque ou de l'erreur.
        context: Ce que the Operator voulait faire.

    Returns:
        {
          "success": bool,
          "skill_name": str,
          "code": str,
          "description": str,
          "error": str | None
        }
    """
    if not OPENROUTER_API_KEY:
        return {
            "success": False,
            "error": "OPENROUTER_API_KEY non configurée",
            "skill_name": "",
            "code": "",
            "description": "",
        }

    examples = _load_skill_examples()
    examples_section = (
        f"\n\n## Exemples de skills existants (respecte ce format)\n\n{examples}"
        if examples
        else ""
    )

    system_prompt = (
        "Tu es un expert Python qui crée des skills pour un agent IA (JARVIS). "
        "Les skills sont des fichiers Python avec des fonctions async qui retournent "
        "toujours un dict JSON-sérialisable. Ils ne doivent JAMAIS utiliser : "
        "os.system, subprocess, eval, exec, __import__, rm, shutil.rmtree, ou accéder "
        "à des fichiers hors du vault (/app/vault ou /opt/vault). "
        "Réponds UNIQUEMENT avec le code Python, sans markdown, sans explication."
    )

    user_prompt = f"""Crée un skill Python pour résoudre ce problème détecté par JARVIS :

## Problème
{gap}

## Contexte
the Operator voulait : {context or "(non précisé)"}

## Contraintes
- Fonction async, retourne toujours un dict
- Gestion d'erreurs complète (try/except, never raise)
- Utilise les variables d'environnement VAULT_PATH, REDIS_URL si nécessaire
- Imports standards Python + bibliothèques déjà disponibles : httpx, redis, pymupdf (fitz), pyyaml
- Commentaires en français
- Un seul fichier, une ou plusieurs fonctions{examples_section}

Code Python :"""

    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
            response = await client.post(
                _API_URL,
                headers={
                    "Authorization": f"Bearer {OPENROUTER_API_KEY}",
                    "Content-Type": "application/json",
                },
                json={
                    "model": _MODEL,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    "temperature": 0.2,
                    "max_tokens": 2000,
                },
            )
            response.raise_for_status()
            data = response.json()
            code = data["choices"][0]["message"]["content"].strip()

            # Nettoie les blocs markdown si présents
            code = re.sub(r"^```python\s*\n?", "", code)
            code = re.sub(r"\n?```\s*$", "", code)
            code = code.strip()

            is_safe, reason = safety_check(code)
            if not is_safe:
                logger.warning("Generated code failed safety check: %s", reason)
                return {
                    "success": False,
                    "error": f"Code rejeté (safety check): {reason}",
                    "skill_name": "",
                    "code": code,
                    "description": "",
                }

            skill_name = extract_skill_name(code, gap)
            # Description courte = première ligne de commentaire ou docstring
            desc_match = re.search(r'"""(.+?)"""', code, re.DOTALL)
            description = (
                desc_match.group(1).strip().splitlines()[0]
                if desc_match
                else f"Correctif pour: {gap[:80]}"
            )

            logger.info("Skill generated successfully: %s", skill_name)
            return {
                "success": True,
                "skill_name": skill_name,
                "code": code,
                "description": description,
                "error": None,
            }

    except httpx.HTTPStatusError as exc:
        error = f"API error HTTP {exc.response.status_code}: {exc.response.text[:200]}"
        logger.error("Skill generation failed: %s", error)
        return {"success": False, "error": error, "skill_name": "", "code": "", "description": ""}

    except Exception as exc:
        logger.exception("Unexpected error during skill generation")
        return {"success": False, "error": str(exc), "skill_name": "", "code": "", "description": ""}
