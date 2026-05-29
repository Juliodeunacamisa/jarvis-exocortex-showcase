"""Git Manager — operations git sur le workspace du Foreman.

Branche par Blueprint, commit par tache terminee.
"""

from __future__ import annotations

import logging
import subprocess
from pathlib import Path

logger = logging.getLogger(__name__)


class GitManager:
    """Gere les operations git dans le workspace du Foreman."""

    def __init__(self, workspace_root: str | Path) -> None:
        self.workspace_root = Path(workspace_root).resolve()

    def _run(self, *args: str, check: bool = True) -> str:
        """Execute une commande git dans le workspace."""
        try:
            result = subprocess.run(
                ["git", *args],
                cwd=str(self.workspace_root),
                capture_output=True,
                text=True,
                timeout=30,
                check=check,
            )
            return result.stdout.strip()
        except subprocess.CalledProcessError as exc:
            logger.error("Git error: git %s -> %s", " ".join(args), exc.stderr.strip())
            raise
        except subprocess.TimeoutExpired:
            logger.error("Git timeout: git %s", " ".join(args))
            raise

    def init_repo(self) -> None:
        """Initialise le repo git si pas deja fait."""
        git_dir = self.workspace_root / ".git"
        if git_dir.is_dir():
            logger.info("Git repo deja initialise: %s", self.workspace_root)
            return
        self.workspace_root.mkdir(parents=True, exist_ok=True)
        self._run("init")
        # Creer un .gitignore
        gitignore = self.workspace_root / ".gitignore"
        gitignore.write_text(
            "__pycache__/\n*.pyc\n.env\n.env.*\n*.egg-info/\nvenv/\n.venv/\n",
            encoding="utf-8",
        )
        self._run("add", ".gitignore")
        self._run("commit", "-m", "Initial workspace setup")
        logger.info("Git repo initialise: %s", self.workspace_root)

    def has_commits(self) -> bool:
        """Verifie si le repo a au moins un commit."""
        try:
            self._run("rev-parse", "HEAD")
            return True
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            return False

    def create_branch(self, branch_name: str) -> None:
        """Cree et checkout une nouvelle branche."""
        try:
            self._run("checkout", "-b", branch_name)
            logger.info("Branche creee: %s", branch_name)
        except subprocess.CalledProcessError:
            # La branche existe deja, on switch dessus
            self._run("checkout", branch_name)
            logger.info("Switch vers branche existante: %s", branch_name)

    def commit(self, message: str) -> str:
        """Stage tous les changements et commit. Retourne le SHA."""
        self._run("add", "-A")
        # Verifier qu'il y a des changements
        status = self._run("status", "--porcelain")
        if not status:
            logger.info("Rien a committer.")
            return ""
        self._run("commit", "-m", message)
        sha = self._run("rev-parse", "--short", "HEAD")
        logger.info("Commit: %s (%s)", message[:60], sha)
        return sha

    def get_diff(self, from_ref: str = "main", to_ref: str = "HEAD") -> str:
        """Retourne le diff entre deux refs."""
        try:
            return self._run("diff", f"{from_ref}..{to_ref}", check=False)
        except Exception:
            return "(diff indisponible)"

    def get_current_branch(self) -> str:
        """Retourne le nom de la branche courante."""
        try:
            return self._run("branch", "--show-current")
        except Exception:
            return "main"

    def rollback_last_commit(self) -> None:
        """Annule le dernier commit (soft reset)."""
        try:
            self._run("reset", "--soft", "HEAD~1")
            logger.info("Dernier commit annule (soft reset).")
        except subprocess.CalledProcessError:
            logger.warning("Impossible d'annuler le dernier commit.")

    def checkout_main(self) -> None:
        """Retourne sur la branche main."""
        try:
            self._run("checkout", "main")
        except subprocess.CalledProcessError:
            logger.warning("Impossible de revenir sur main.")
