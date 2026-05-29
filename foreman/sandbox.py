"""Sandbox — operations fichier/bash securisees dans le workspace.

Toutes les operations sont contraintes au workspace_root.
Le code JARVIS (jarvis_root) est accessible en lecture seule.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from pathlib import Path

logger = logging.getLogger(__name__)

# Commandes bash bloquees (patterns dangereux)
_BLOCKED_BASH_PATTERNS: list[re.Pattern] = [
    re.compile(r"\brm\s+-rf\s+/\b"),
    re.compile(r"\bdd\s+if="),
    re.compile(r"\bmkfs\b"),
    re.compile(r"\bchmod\s+777\s+/"),
    re.compile(r"\bcurl\b.*\|\s*sh"),
    re.compile(r"\bwget\b.*\|\s*sh"),
    re.compile(r"\b(cat|echo)\b.*>\s*/etc/"),
    re.compile(r"\brm\s+-rf\s+\*"),
    re.compile(r"\bshutdown\b"),
    re.compile(r"\breboot\b"),
]


class Sandbox:
    """Environnement sandbox pour les operations fichier et bash."""

    def __init__(self, workspace_root: str | Path, jarvis_root: str | Path) -> None:
        self.workspace_root = Path(workspace_root).resolve()
        self.jarvis_root = Path(jarvis_root).resolve()
        self.workspace_root.mkdir(parents=True, exist_ok=True)

    def _resolve_path(self, path: str, write: bool = False) -> Path:
        """Resout un chemin relatif et verifie qu'il est dans les limites."""
        # Essai workspace d'abord
        resolved = (self.workspace_root / path).resolve()
        if str(resolved).startswith(str(self.workspace_root)):
            return resolved

        # Lecture seule : acces JARVIS autorise
        if not write:
            resolved = (self.jarvis_root / path).resolve()
            if str(resolved).startswith(str(self.jarvis_root)):
                return resolved

        raise PermissionError(
            f"Acces refuse: '{path}' est hors des limites autorisees."
        )

    def read_file(self, path: str) -> str:
        """Lire un fichier du workspace ou du code JARVIS (lecture seule)."""
        resolved = self._resolve_path(path, write=False)
        if not resolved.is_file():
            return f"[ERREUR] Fichier introuvable: {path}"
        try:
            content = resolved.read_text(encoding="utf-8")
            # Limiter la taille de retour pour ne pas exploser le contexte
            if len(content) > 50_000:
                return content[:50_000] + f"\n\n[TRONQUE — fichier fait {len(content)} caracteres]"
            return content
        except Exception as exc:
            return f"[ERREUR] Lecture impossible: {exc}"

    def write_file(self, path: str, content: str) -> str:
        """Ecrire un fichier dans le workspace uniquement."""
        resolved = self._resolve_path(path, write=True)
        try:
            resolved.parent.mkdir(parents=True, exist_ok=True)
            resolved.write_text(content, encoding="utf-8")
            logger.info("Fichier ecrit: %s (%d chars)", resolved, len(content))
            return f"Fichier ecrit: {path} ({len(content)} caracteres)"
        except Exception as exc:
            return f"[ERREUR] Ecriture impossible: {exc}"

    def list_directory(self, path: str = ".") -> str:
        """Lister les fichiers d'un repertoire."""
        resolved = self._resolve_path(path, write=False)
        if not resolved.is_dir():
            return f"[ERREUR] Repertoire introuvable: {path}"
        try:
            entries = sorted(resolved.iterdir())
            lines = []
            for entry in entries[:200]:  # max 200 entrees
                prefix = "d " if entry.is_dir() else "f "
                rel = entry.relative_to(resolved)
                lines.append(f"{prefix}{rel}")
            result = "\n".join(lines)
            if len(entries) > 200:
                result += f"\n\n[... {len(entries) - 200} entrees supplémentaires]"
            return result if result else "(repertoire vide)"
        except Exception as exc:
            return f"[ERREUR] Listing impossible: {exc}"

    async def bash_command(self, command: str, timeout: int = 120) -> str:
        """Executer une commande bash dans le workspace."""
        # Verification de securite
        for pattern in _BLOCKED_BASH_PATTERNS:
            if pattern.search(command):
                return f"[BLOQUE] Commande dangereuse detectee: {command[:80]}"

        try:
            proc = await asyncio.create_subprocess_shell(
                command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(self.workspace_root),
                env={
                    **os.environ,
                    "HOME": str(self.workspace_root),
                },
            )
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=timeout
            )
            output = stdout.decode("utf-8", errors="replace")
            errors = stderr.decode("utf-8", errors="replace")

            result_parts = []
            if output:
                result_parts.append(f"STDOUT:\n{output[:10_000]}")
            if errors:
                result_parts.append(f"STDERR:\n{errors[:5_000]}")
            result_parts.append(f"EXIT CODE: {proc.returncode}")

            result = "\n".join(result_parts)

            if len(result) > 15_000:
                result = result[:15_000] + "\n[TRONQUE]"

            return result

        except asyncio.TimeoutError:
            return f"[TIMEOUT] Commande terminee apres {timeout}s: {command[:80]}"
        except Exception as exc:
            return f"[ERREUR] Execution impossible: {exc}"

    def search_files(self, pattern: str, path: str = ".") -> str:
        """Rechercher un pattern dans les fichiers (grep-like)."""
        resolved = self._resolve_path(path, write=False)
        if not resolved.is_dir():
            return f"[ERREUR] Repertoire introuvable: {path}"

        try:
            compiled = re.compile(pattern)
        except re.error as exc:
            return f"[ERREUR] Pattern regex invalide: {exc}"

        matches: list[str] = []
        files_searched = 0

        for root, _dirs, files in os.walk(resolved):
            for fname in files:
                fpath = Path(root) / fname
                # Ignorer binaires, .git, __pycache__
                if ".git" in fpath.parts or "__pycache__" in fpath.parts:
                    continue
                if fpath.suffix in (".pyc", ".so", ".o", ".bin", ".png", ".jpg", ".pdf"):
                    continue
                files_searched += 1
                if files_searched > 500:
                    matches.append("[LIMITE] Plus de 500 fichiers parcourus, arret.")
                    break
                try:
                    content = fpath.read_text(encoding="utf-8", errors="replace")
                    for i, line in enumerate(content.splitlines(), 1):
                        if compiled.search(line):
                            rel = fpath.relative_to(resolved)
                            matches.append(f"{rel}:{i}: {line.strip()[:120]}")
                            if len(matches) >= 100:
                                break
                except Exception:
                    continue
            if len(matches) >= 100:
                break

        if not matches:
            return f"Aucun resultat pour '{pattern}' dans {path} ({files_searched} fichiers parcourus)"
        return "\n".join(matches)
