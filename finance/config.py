"""Centralized configuration and path resolution for the Finance Assistant.

Loads optional local overrides from ``<FINANCE_HOME>/config.json`` (gitignored) and
environment variables so personal settings never need to live in source control.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_ROOT = Path(os.environ.get("FINANCE_HOME", "~/Finance")).expanduser()
DEFAULT_DB = DEFAULT_ROOT / "finance.db"
DEFAULT_CONFIG_PATH = Path(
    os.environ.get("FINANCE_CONFIG", str(DEFAULT_ROOT / "config.json"))
).expanduser()

DEFAULT_LOCAL_BIN = Path(os.environ.get("FINANCE_BIN_DIR", "~/.local/bin")).expanduser()
DEFAULT_GMAIL_MCP_DIR = Path(
    os.environ.get("GMAIL_MCP_DIR", "~/gmail-readonly-mcp")
).expanduser()
DEFAULT_GMAIL_MCP_PYTHON = Path(
    os.environ.get("GMAIL_MCP_PYTHON", str(DEFAULT_GMAIL_MCP_DIR / ".venv/bin/python"))
).expanduser()
DEFAULT_GMAIL_MCP_BIN = Path(
    os.environ.get("GMAIL_MCP_BIN", str(DEFAULT_LOCAL_BIN / "gmail-mcp"))
).expanduser()
DEFAULT_FINANCE_LEDGER_BIN = Path(
    os.environ.get("FINANCE_LEDGER_BIN", str(DEFAULT_LOCAL_BIN / "finance-ledger"))
).expanduser()
DEFAULT_FINANCE_TELEGRAM_BIN = Path(
    os.environ.get("FINANCE_TELEGRAM_BIN", str(DEFAULT_LOCAL_BIN / "finance-telegram"))
).expanduser()

DEFAULT_STALE_ACCOUNT_DAYS = int(os.environ.get("FINANCE_STALE_ACCOUNT_DAYS", "2"))


@dataclass(frozen=True)
class ProjectRule:
    """Matches a local repository path or git remote URL to a notification label."""

    label: str
    hints: tuple[str, ...]


@dataclass(frozen=True)
class AppConfig:
    """Runtime configuration resolved from defaults, config.json, and env vars."""

    assistant_owner: str = "Personal"
    imessage_fallback_script: Path | None = None
    extra_school_hints: tuple[str, ...] = ()
    extra_work_hints: tuple[str, ...] = ()
    extra_personal_hints: tuple[str, ...] = ()
    notify_projects: tuple[ProjectRule, ...] = field(default_factory=tuple)
    stale_account_days: int = DEFAULT_STALE_ACCOUNT_DAYS


def _load_json_config(config_path: Path | None = None) -> dict[str, Any]:
    path = config_path or DEFAULT_CONFIG_PATH
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _as_tuple(value: Any) -> tuple[str, ...]:
    if isinstance(value, str):
        items = [v.strip().lower() for v in value.split(",") if v.strip()]
        return tuple(items)
    if isinstance(value, list):
        return tuple(str(v).strip().lower() for v in value if str(v).strip())
    return ()


def _parse_project_rules(raw: Any) -> tuple[ProjectRule, ...]:
    rules: list[ProjectRule] = []
    if isinstance(raw, list):
        for item in raw:
            if not isinstance(item, dict):
                continue
            label = str(item.get("label") or "").strip()
            hints = _as_tuple(item.get("hints"))
            if label and hints:
                rules.append(ProjectRule(label=label, hints=hints))
    elif isinstance(raw, str) and raw.strip():
        # Env format: "Label A=hint1,hint2;Label B=hint3"
        for entry in raw.split(";"):
            if "=" not in entry:
                continue
            label, rhs = entry.split("=", 1)
            label = label.strip()
            hints = _as_tuple(rhs)
            if label and hints:
                rules.append(ProjectRule(label=label, hints=hints))
    return tuple(rules)


def load_config(config_path: Path | None = None) -> AppConfig:
    """Load runtime config from optional JSON file with environment variable overrides."""
    data = _load_json_config(config_path)

    owner = (
        os.environ.get("FINANCE_ASSISTANT_OWNER")
        or str(data.get("assistant_owner") or "").strip()
        or "Personal"
    )

    imsg_raw = os.environ.get("FINANCE_IMESSAGE_SCRIPT") or data.get("imessage_fallback_script")
    imsg_path = Path(str(imsg_raw)).expanduser() if imsg_raw else None

    school_hints = _as_tuple(os.environ.get("FINANCE_SCHOOL_HINTS") or data.get("extra_school_hints"))
    work_hints = _as_tuple(os.environ.get("FINANCE_WORK_HINTS") or data.get("extra_work_hints"))
    personal_hints = _as_tuple(os.environ.get("FINANCE_PERSONAL_HINTS") or data.get("extra_personal_hints"))

    env_projects = os.environ.get("FINANCE_NOTIFY_PROJECTS")
    notify_projects = _parse_project_rules(
        env_projects if env_projects is not None else data.get("notify_projects")
    )

    stale_raw = os.environ.get("FINANCE_STALE_ACCOUNT_DAYS", data.get("stale_account_days", DEFAULT_STALE_ACCOUNT_DAYS))
    try:
        stale_days = max(1, int(stale_raw))
    except (TypeError, ValueError):
        stale_days = DEFAULT_STALE_ACCOUNT_DAYS

    return AppConfig(
        assistant_owner=owner,
        imessage_fallback_script=imsg_path,
        extra_school_hints=school_hints,
        extra_work_hints=work_hints,
        extra_personal_hints=personal_hints,
        notify_projects=notify_projects,
        stale_account_days=stale_days,
    )
