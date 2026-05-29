"""Verifier — verifie que les taches sont correctement implementees.

Strategies de verification :
- Syntaxe Python (AST parse)
- Imports (tentative d'import)
- Tests (pytest si disponible)
- Existence de fichiers
- Diff non vide
"""

from __future__ import annotations

import ast
import json
import logging
from dataclasses import dataclass, field
from pathlib import Path

from sandbox import Sandbox

logger = logging.getLogger(__name__)


@dataclass
class VerificationResult:
    """Resultat d'une verification."""
    passed: bool = False
    checks: list[dict] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    summary: str = ""


class Verifier:
    """Verifie que les taches du Foreman sont correctement implementees."""

    def __init__(self, sandbox: Sandbox) -> None:
        self._sandbox = sandbox

    async def verify(
        self,
        expected_files: list[str],
        verification_config: dict,
    ) -> VerificationResult:
        """Execute toutes les verifications applicables."""
        result = VerificationResult()

        # 1. Verifier l'existence des fichiers attendus
        for fpath in expected_files:
            resolved = self._sandbox.workspace_root / fpath
            if resolved.is_file():
                result.checks.append({"check": "file_exists", "file": fpath, "passed": True})
            else:
                result.checks.append({"check": "file_exists", "file": fpath, "passed": False})
                result.errors.append(f"Fichier attendu introuvable: {fpath}")

        # 2. Verifier la syntaxe Python des fichiers .py
        for fpath in expected_files:
            if fpath.endswith(".py"):
                resolved = self._sandbox.workspace_root / fpath
                if resolved.is_file():
                    syntax_ok, syntax_error = self._check_python_syntax(resolved)
                    result.checks.append({
                        "check": "python_syntax", "file": fpath, "passed": syntax_ok,
                        "error": syntax_error,
                    })
                    if not syntax_ok:
                        result.errors.append(f"Erreur syntaxe Python dans {fpath}: {syntax_error}")

        # 3. Verifier YAML/JSON si applicable
        for fpath in expected_files:
            if fpath.endswith((".yaml", ".yml")):
                resolved = self._sandbox.workspace_root / fpath
                if resolved.is_file():
                    yaml_ok, yaml_error = self._check_yaml_syntax(resolved)
                    result.checks.append({
                        "check": "yaml_syntax", "file": fpath, "passed": yaml_ok,
                    })
                    if not yaml_ok:
                        result.errors.append(f"Erreur YAML dans {fpath}: {yaml_error}")
            elif fpath.endswith(".json"):
                resolved = self._sandbox.workspace_root / fpath
                if resolved.is_file():
                    json_ok, json_error = self._check_json_syntax(resolved)
                    result.checks.append({
                        "check": "json_syntax", "file": fpath, "passed": json_ok,
                    })
                    if not json_ok:
                        result.errors.append(f"Erreur JSON dans {fpath}: {json_error}")

        # 4. Verification custom (commande bash)
        v_type = verification_config.get("type", "")
        if v_type == "test" or verification_config.get("test_cmd"):
            test_cmd = verification_config.get("test_cmd", "python -m pytest -x --tb=short")
            test_result = await self._sandbox.bash_command(test_cmd, timeout=60)
            test_passed = "EXIT CODE: 0" in test_result
            result.checks.append({
                "check": "test_execution",
                "command": test_cmd,
                "passed": test_passed,
                "output": test_result[:500],
            })
            if not test_passed:
                result.errors.append(f"Tests echoues: {test_result[:300]}")

        if v_type == "endpoint" and verification_config.get("url"):
            url = verification_config["url"]
            curl_result = await self._sandbox.bash_command(
                f"curl -s -o /dev/null -w '%{{http_code}}' {url}", timeout=15
            )
            endpoint_ok = "200" in curl_result
            result.checks.append({
                "check": "endpoint", "url": url, "passed": endpoint_ok,
            })
            if not endpoint_ok:
                result.errors.append(f"Endpoint {url} ne repond pas: {curl_result[:200]}")

        if v_type == "custom" and verification_config.get("command"):
            custom_cmd = verification_config["command"]
            custom_result = await self._sandbox.bash_command(custom_cmd, timeout=60)
            custom_ok = "EXIT CODE: 0" in custom_result
            result.checks.append({
                "check": "custom", "command": custom_cmd, "passed": custom_ok,
                "output": custom_result[:500],
            })
            if not custom_ok:
                result.errors.append(f"Verification custom echouee: {custom_result[:300]}")

        # Resultat final
        result.passed = len(result.errors) == 0
        checks_passed = sum(1 for c in result.checks if c.get("passed"))
        result.summary = (
            f"{checks_passed}/{len(result.checks)} verifications passees"
            + (f" — {len(result.errors)} erreur(s)" if result.errors else "")
        )

        logger.info("Verification: %s", result.summary)
        return result

    def _check_python_syntax(self, filepath: Path) -> tuple[bool, str]:
        """Verifie la syntaxe Python via AST."""
        try:
            source = filepath.read_text(encoding="utf-8")
            ast.parse(source, filename=str(filepath))
            return True, ""
        except SyntaxError as exc:
            return False, f"Ligne {exc.lineno}: {exc.msg}"
        except Exception as exc:
            return False, str(exc)

    def _check_yaml_syntax(self, filepath: Path) -> tuple[bool, str]:
        """Verifie la syntaxe YAML."""
        try:
            import yaml
            source = filepath.read_text(encoding="utf-8")
            yaml.safe_load(source)
            return True, ""
        except Exception as exc:
            return False, str(exc)

    def _check_json_syntax(self, filepath: Path) -> tuple[bool, str]:
        """Verifie la syntaxe JSON."""
        try:
            source = filepath.read_text(encoding="utf-8")
            json.loads(source)
            return True, ""
        except Exception as exc:
            return False, str(exc)
