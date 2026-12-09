"""Send short, phone-readable agent task-completion summaries to Telegram.

Supports Claude Code Stop hooks, Antigravity Stop hooks, Codex notify hooks, and direct CLI calls.
Watched repositories are configured via ``config.json`` (``notify_projects``) or
``FINANCE_NOTIFY_PROJECTS`` (e.g. ``"My Web App=my-web-repo;My Mobile App=my-ios-app"``).
Always exits 0 and outputs ``{}`` in hook mode so it never blocks or breaks an agent run.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Sequence

from finance.config import ProjectRule, load_config
from finance.telegram import client as tg_client

MAX_SUMMARY_CHARS = 550
MAX_TASK_CHARS = 100


def _git_info(cwd: str) -> tuple[str, str]:
    """Return ``(origin_url_lower, branch_name)`` for a directory, or ``('', '')`` if not a git repo."""
    if not cwd or not os.path.isdir(cwd):
        return "", ""
    try:
        origin = subprocess.run(
            ["git", "-C", cwd, "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        remote_url = origin.stdout.strip().lower() if origin.returncode == 0 else ""
        br = subprocess.run(
            ["git", "-C", cwd, "symbolic-ref", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        branch = br.stdout.strip() if br.returncode == 0 else ""
        return remote_url, branch
    except Exception:
        return "", ""


def detect_watched_project(
    paths: list[str],
    *,
    rules: Sequence[ProjectRule] | None = None,
) -> tuple[str, str] | None:
    """Return ``(project_label, branch)`` if any path matches a configured project rule, else ``None``."""
    active_rules = tuple(rules) if rules is not None else load_config().notify_projects
    if not active_rules:
        return None

    seen: list[str] = []
    for raw in paths:
        if not raw:
            continue
        p = str(raw).strip()
        if p and p not in seen:
            seen.append(p)

    # First pass: fast substring match on folder/worktree path.
    for p in seen:
        lower = p.lower()
        for rule in active_rules:
            if any(h in lower for h in rule.hints):
                _, branch = _git_info(p)
                return rule.label, branch

    # Fallback: check git origin URL (catches worktrees whose folder names differ from the repo name).
    for p in seen:
        remote_url, branch = _git_info(p)
        if not remote_url:
            continue
        for rule in active_rules:
            if any(h in remote_url for h in rule.hints):
                return rule.label, branch

    return None


def clean_for_phone(text: str, *, max_chars: int = MAX_SUMMARY_CHARS) -> str:
    """Convert Markdown-heavy agent output into a short, readable plain-text summary."""
    if not text:
        return ""
    s = text.replace("\r\n", "\n").strip()

    s = re.sub(r"```[\s\S]*?```", "", s)
    s = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", s)
    s = re.sub(r"(?m)^\s{0,3}#{1,6}\s+", "", s)
    s = re.sub(r"(?m)^\s*>\s?", "", s)
    s = re.sub(r"(?m)^\s*[-*_]{3,}\s*$", "", s)
    s = re.sub(r"\*\*([^*]+)\*\*", r"\1", s)
    s = re.sub(r"__([^_]+)__", r"\1", s)
    s = re.sub(r"`([^`]+)`", r"\1", s)

    cleaned_lines: list[str] = []
    for line in s.splitlines():
        stripped = line.strip()
        if not stripped:
            if cleaned_lines and cleaned_lines[-1] != "":
                cleaned_lines.append("")
            continue
        if re.fullmatch(r"\|?[\s:|-]+\|?", stripped):
            continue
        if stripped.startswith("|") and stripped.endswith("|"):
            cells = [c.strip() for c in stripped.strip("|").split("|") if c.strip()]
            stripped = " · ".join(cells)
        cleaned_lines.append(stripped)

    result = "\n".join(cleaned_lines).strip()
    result = re.sub(r"\n{3,}", "\n\n", result)

    if len(result) <= max_chars:
        return result

    cut = result.rfind("\n", 0, max_chars)
    if cut < max_chars // 2:
        m = list(re.finditer(r"[.!?](?:\s|$)", result[:max_chars]))
        cut = m[-1].end() if m else result.rfind(" ", 0, max_chars)
    if cut < max_chars // 3:
        cut = max_chars
    return result[:cut].rstrip() + "…"


def _extract_text_from_content(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str) and item.strip():
                parts.append(item.strip())
            elif isinstance(item, dict):
                if item.get("type") == "text" and isinstance(item.get("text"), str):
                    parts.append(item["text"].strip())
                elif isinstance(item.get("text"), str) and "type" not in item:
                    parts.append(item["text"].strip())
        return "\n".join(p for p in parts if p).strip()
    return ""


def read_last_from_transcript(transcript_path: str) -> tuple[str, str]:
    """Read ``(last_user_text, last_assistant_text)`` from a Claude or Antigravity JSONL transcript."""
    if not transcript_path:
        return "", ""
    path = Path(transcript_path).expanduser()
    if not path.is_file():
        return "", ""

    last_user = ""
    last_assistant = ""
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if size > 262_144:
                fh.seek(size - 262_144)
                fh.readline()
            raw_lines = fh.read().decode("utf-8", errors="replace").splitlines()
    except Exception:
        return "", ""

    for line in raw_lines:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue

        msg = obj.get("message") if isinstance(obj.get("message"), dict) else obj
        role = str(msg.get("role") or obj.get("role") or obj.get("type") or "").lower()
        text = ""
        for key in ("content", "text", "response", "output", "userInput"):
            if key in msg:
                text = _extract_text_from_content(msg.get(key))
                if text:
                    break
        if not text:
            for key in ("assistant_message", "model_response", "final_response"):
                if isinstance(obj.get(key), str) and obj[key].strip():
                    role = "assistant"
                    text = obj[key].strip()
                    break

        if not text:
            continue
        if role in ("assistant", "model", "assistant_message"):
            last_assistant = text
        elif role in ("user", "human", "user_message"):
            if not text.startswith("Context handoff") and not text.startswith("<SYSTEM_MESSAGE>"):
                last_user = text

    return last_user, last_assistant


def build_notification_message(
    *,
    project_label: str,
    branch: str = "",
    agent_name: str = "",
    task_text: str = "",
    summary_text: str = "",
    error_text: str = "",
) -> str:
    icon = "❌" if error_text else "✅"
    header = f"{icon} {project_label}"
    meta_parts: list[str] = []
    if branch and branch != "main":
        meta_parts.append(branch)
    if agent_name:
        meta_parts.append(agent_name)
    if meta_parts:
        header += f" ({', '.join(meta_parts)})"

    lines = [header]
    clean_task = clean_for_phone(task_text, max_chars=MAX_TASK_CHARS).replace("\n", " ").strip()
    if clean_task:
        lines.append(f"Task: {clean_task}")

    if error_text:
        clean_err = clean_for_phone(error_text, max_chars=300)
        lines.append(f"Error: {clean_err}")
    elif summary_text:
        clean_summary = clean_for_phone(summary_text, max_chars=MAX_SUMMARY_CHARS)
        if clean_summary:
            lines.append("")
            lines.append(clean_summary)
    else:
        lines.append("Task completed.")

    return "\n".join(lines).strip()


def send_telegram_notification(
    message: str,
    *,
    store: tg_client.SecretStore | None = None,
    opener: tg_client.Opener | None = None,
) -> bool:
    tg_store = store or tg_client.KeychainStore()
    token = tg_store.get(tg_client.KEYCHAIN_BOT_TOKEN_ACCOUNT)
    chat_id = tg_store.get(tg_client.KEYCHAIN_CHAT_ID_ACCOUNT)
    if not token or not chat_id:
        return False
    tg_client.send_message(token, chat_id, message, opener=opener)
    return True


def handle_hook_payload(
    source: str,
    payload: dict[str, Any],
    *,
    store: tg_client.SecretStore | None = None,
    opener: tg_client.Opener | None = None,
    rules: Sequence[ProjectRule] | None = None,
) -> bool:
    """Inspect a hook payload; if it matches a watched repo, send a Telegram summary."""
    paths: list[str] = []
    if isinstance(payload.get("cwd"), str):
        paths.append(payload["cwd"])
    if isinstance(payload.get("workspacePaths"), list):
        paths.extend(str(p) for p in payload["workspacePaths"] if p)
    if os.environ.get("CLAUDE_PROJECT_DIR"):
        paths.append(os.environ["CLAUDE_PROJECT_DIR"])

    detected = detect_watched_project(paths, rules=rules)
    if not detected:
        return False
    project_label, branch = detected

    task_text = ""
    summary_text = ""
    error_text = ""
    agent_name = source.capitalize()

    if source == "claude":
        if payload.get("stop_hook_active"):
            return False
        agent_name = "Claude"
        summary_text = str(payload.get("last_assistant_message") or "").strip()
        t_user, t_asst = read_last_from_transcript(str(payload.get("transcript_path") or ""))
        task_text = t_user
        if not summary_text:
            summary_text = t_asst
    elif source == "antigravity":
        if payload.get("fullyIdle") is False:
            return False
        reason = str(payload.get("terminationReason") or "")
        if reason in ("USER_CANCELED",):
            return False
        agent_name = "Antigravity"
        task_text = str(payload.get("lastUserInput") or "").strip()
        error_text = str(payload.get("error") or "").strip() if reason == "ERROR" else ""
        t_user, t_asst = read_last_from_transcript(str(payload.get("transcriptPath") or ""))
        if not task_text:
            task_text = t_user
        summary_text = t_asst
    elif source == "codex":
        event_type = str(payload.get("type") or "")
        if event_type and event_type != "agent-turn-complete":
            return False
        agent_name = "Codex"
        summary_text = str(payload.get("last-assistant-message") or payload.get("last_assistant_message") or "").strip()
        inputs = payload.get("input-messages") or payload.get("input_messages")
        if isinstance(inputs, list) and inputs:
            task_text = str(inputs[-1]).strip()

    if not summary_text and not error_text and not task_text:
        return False

    msg = build_notification_message(
        project_label=project_label,
        branch=branch,
        agent_name=agent_name,
        task_text=task_text,
        summary_text=summary_text,
        error_text=error_text,
    )
    return send_telegram_notification(msg, store=store, opener=opener)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="agent-notify",
        description="Send AI agent task-completion summaries to Telegram for watched repositories.",
    )
    parser.add_argument("--source", choices=("claude", "antigravity", "codex"), help="hook event source")
    parser.add_argument("--text", help="direct summary text to send")
    parser.add_argument("--repo", default="Project", help="repo label for direct --text mode")
    parser.add_argument("extra", nargs="*", help="optional JSON arg passed by Codex notify hook")
    args = parser.parse_args(argv)

    try:
        if args.text:
            msg = build_notification_message(project_label=args.repo, summary_text=args.text)
            ok = send_telegram_notification(msg)
            print(json.dumps({"ok": ok}))
            return

        raw = ""
        if args.source == "codex" and args.extra:
            raw = args.extra[-1]
        elif not sys.stdin.isatty():
            raw = sys.stdin.read()

        payload = json.loads(raw) if raw.strip() else {}
        if isinstance(payload, dict) and args.source:
            handle_hook_payload(args.source, payload)
    except Exception:
        pass

    if args.source in ("claude", "antigravity"):
        print("{}")
