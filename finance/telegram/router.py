"""Incoming Telegram text router mapping commands to local handlers or AI."""

from __future__ import annotations

import sqlite3
import subprocess
from pathlib import Path
from typing import Callable

from finance import simplefin
from finance.config import DEFAULT_DB
from finance.telegram import ai, email_bridge, formatters
from finance.telegram.client import Opener


def handle_incoming_text(
    conn: sqlite3.Connection,
    text: str,
    *,
    db_path: Path = DEFAULT_DB,
    sf_store: simplefin.SecretStore | None = None,
    sf_opener: Opener | None = None,
    agent_dispatcher: Callable[[str, str], str] | None = None,
    async_reply_fn: Callable[[str], None] | None = None,
    chat_key: str = "default",
    send_runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> str:
    """Route a message from the authorized Telegram user to a local ledger command or AI handler."""
    cleaned = text.strip()
    if not cleaned:
        return formatters.format_help()

    pending_reply = email_bridge.handle_pending_confirmation(chat_key, cleaned, runner=send_runner)
    if pending_reply is not None:
        return pending_reply

    parts = cleaned.split(None, 1)
    cmd = parts[0].lower()
    if "@" in cmd and cmd.startswith("/"):
        cmd = cmd.split("@", 1)[0]
    arg = parts[1].strip() if len(parts) > 1 else ""

    if cmd in ("/start", "/help", "help"):
        return formatters.format_help()
    if cmd in ("/summary", "summary"):
        return formatters.format_summary(conn)
    if cmd in ("/balances", "/accounts", "balances", "balance", "accounts"):
        return formatters.format_balances(conn)
    if cmd in ("/subs", "/subscriptions", "subs", "subscriptions"):
        return formatters.format_subs(conn)
    if cmd in ("/upcoming", "/due", "/reminders", "upcoming", "due", "reminders"):
        d = int(arg) if arg.isdigit() else 14
        return formatters.format_upcoming(conn, days=d)
    if cmd in ("/remind", "remind"):
        return formatters.handle_remind_command(conn, arg)
    if cmd in ("/statement", "statement"):
        return formatters.handle_statement_command(conn, arg)
    if cmd in ("/recent", "recent"):
        n = int(arg) if arg.isdigit() else 10
        return formatters.format_recent(conn, limit=n)
    if cmd in ("/spend", "spend"):
        d = int(arg) if arg.isdigit() else 30
        return formatters.format_spend(conn, days=d)
    if cmd in ("/search", "search"):
        return formatters.format_search(conn, arg)
    if cmd in ("/sync", "sync"):
        try:
            return formatters.run_sync_command(conn, sf_store=sf_store, opener=sf_opener)
        except simplefin.SimpleFINError as exc:
            return f"Sync failed: {exc}"
    if cmd in ("/draft", "draft"):
        return email_bridge.handle_email_send_command(arg, as_draft=True, chat_key=chat_key, runner=send_runner)
    if cmd in ("/send",):
        return email_bridge.handle_email_send_command(arg, as_draft=False, chat_key=chat_key, runner=send_runner)

    dispatcher = agent_dispatcher or (
        lambda txt, m: ai.dispatch_agent_query(txt, mode=m, db_path=db_path, async_reply_fn=async_reply_fn)
    )
    if cmd == "/digest":
        return dispatcher("Run on-demand digest", "digest")
    if cmd == "/emails":
        query = arg or "Summarize my most recent important emails across connected accounts."
        return dispatcher(query, "question")
    return dispatcher(cleaned, "question")
