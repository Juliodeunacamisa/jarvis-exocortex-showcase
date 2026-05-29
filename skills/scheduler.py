"""Scheduler skill — manage proactive scheduled tasks for JARVIS v2."""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)

VAULT_PATH = Path(os.getenv("VAULT_PATH", "/vault"))
_VALID_LEVELS = {"GREEN", "YELLOW", "ORANGE"}


async def scheduler_create(
    name: str,
    cron: str,
    action: str,
    level: str = "GREEN",
) -> dict:
    """Create a new scheduled task entry saved to {VAULT_PATH}/99_Inbox/_scheduler_{name}.yaml.

    Args:
        name:   Unique task name (used in filename).
        cron:   Standard 5-field cron expression (e.g. "0 6 * * *").
        action: Description / prompt of what the agent should do.
        level:  Autonomy level — GREEN (auto), YELLOW (notify), ORANGE (ask approval).
                RED is rejected.

    Returns:
        {status, task_name, cron, level, config_path} on success.
        {error: str} on failure.
    """
    try:
        level = level.upper()
        if level not in _VALID_LEVELS:
            return {
                "error": (
                    f"Invalid level '{level}'. Must be one of {sorted(_VALID_LEVELS)}. "
                    "RED is not permitted for scheduled tasks."
                )
            }

        inbox_dir = VAULT_PATH / "99_Inbox"
        inbox_dir.mkdir(parents=True, exist_ok=True)

        config_path = inbox_dir / f"_scheduler_{name}.yaml"

        task_data = {
            "name": name,
            "cron": cron,
            "action": action,
            "level": level,
            "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "enabled": True,
            "last_run": None,
            "run_count": 0,
        }

        with open(config_path, "w", encoding="utf-8") as f:
            yaml.dump(task_data, f, allow_unicode=True, default_flow_style=False)

        logger.info("Scheduler task created: name=%s cron=%s level=%s", name, cron, level)

        return {
            "status": "created",
            "task_name": name,
            "cron": cron,
            "level": level,
            "config_path": str(config_path),
        }

    except Exception as exc:
        logger.exception("scheduler_create failed for name=%s", name)
        return {"error": str(exc)}


async def scheduler_list(enabled_only: bool = True) -> dict:
    """List all scheduled tasks from {VAULT_PATH}/99_Inbox/_scheduler_*.yaml.

    Args:
        enabled_only: When True (default) only return tasks with enabled=True.

    Returns:
        {tasks: [...], count: int} on success.
        {error: str} on failure.
    """
    try:
        inbox_dir = VAULT_PATH / "99_Inbox"

        if not inbox_dir.exists():
            return {"tasks": [], "count": 0}

        task_files = sorted(inbox_dir.glob("_scheduler_*.yaml"))
        tasks = []

        for task_file in task_files:
            try:
                with open(task_file, encoding="utf-8") as f:
                    data = yaml.safe_load(f)

                if not isinstance(data, dict):
                    logger.warning("Skipping malformed scheduler file: %s", task_file)
                    continue

                if enabled_only and not data.get("enabled", True):
                    continue

                tasks.append(
                    {
                        "name": data.get("name", ""),
                        "cron": data.get("cron", ""),
                        "action": data.get("action", ""),
                        "level": data.get("level", "GREEN"),
                        "enabled": data.get("enabled", True),
                        "last_run": data.get("last_run"),
                        "run_count": data.get("run_count", 0),
                    }
                )
            except Exception as exc:
                logger.warning("Could not parse scheduler file %s: %s", task_file, exc)
                continue

        logger.info(
            "scheduler_list: found %d tasks (enabled_only=%s)", len(tasks), enabled_only
        )
        return {"tasks": tasks, "count": len(tasks)}

    except Exception as exc:
        logger.exception("scheduler_list failed")
        return {"error": str(exc)}


async def scheduler_toggle(name: str, enabled: bool) -> dict:
    """Enable or disable a scheduled task by name.

    Finds {VAULT_PATH}/99_Inbox/_scheduler_{name}.yaml and updates the `enabled` field.

    Args:
        name:    Task name (must match the filename suffix).
        enabled: True to enable, False to disable.

    Returns:
        {status, task_name, enabled} on success.
        {error: str} on failure (including "task not found").
    """
    try:
        config_path = VAULT_PATH / "99_Inbox" / f"_scheduler_{name}.yaml"

        if not config_path.exists():
            return {"error": f"task not found: {name}"}

        with open(config_path, encoding="utf-8") as f:
            data = yaml.safe_load(f)

        if not isinstance(data, dict):
            return {"error": f"malformed scheduler file for task: {name}"}

        data["enabled"] = enabled

        with open(config_path, "w", encoding="utf-8") as f:
            yaml.dump(data, f, allow_unicode=True, default_flow_style=False)

        logger.info("scheduler_toggle: task=%s enabled=%s", name, enabled)

        return {
            "status": "updated",
            "task_name": name,
            "enabled": enabled,
        }

    except Exception as exc:
        logger.exception("scheduler_toggle failed for name=%s", name)
        return {"error": str(exc)}
