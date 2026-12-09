#!/usr/bin/env python3
"""Backwards-compatible entrypoint and public API facade for ``finance-telegram``."""

from __future__ import annotations

from finance.telegram.ai import answer_with_codex, build_ai_context, dispatch_agent_query
from finance.telegram.cli import main
from finance.telegram.client import (
    KEYCHAIN_BOT_TOKEN_ACCOUNT,
    KEYCHAIN_CHAT_ID_ACCOUNT,
    KEYCHAIN_SERVICE,
    MAX_MESSAGE_CHARS,
    TELEGRAM_API_BASE,
    KeychainStore,
    Opener,
    SecretStore,
    TelegramError,
    TransientTelegramError,
    api_call,
    get_me,
    get_updates,
    pair_chat,
    send_message,
    send_typing,
    split_message,
    validate_bot_token,
    validate_chat_id,
)
from finance.telegram.email_bridge import (
    GMAIL_MCP_BIN,
    GMAIL_MCP_PYTHON,
    build_email_search_plan,
    execute_gmail_send,
    extract_date_filter,
    fetch_readonly_emails,
    handle_email_send_command,
    needs_email_context,
    parse_email_command,
)
from finance.telegram.formatters import (
    MAX_DAILY_SYNCS_SOFT_CAP,
    format_balances,
    format_help,
    format_recent,
    format_search,
    format_spend,
    format_subs,
    format_summary,
    format_upcoming,
    format_usd,
    handle_remind_command,
    handle_statement_command,
    run_sync_command,
)
from finance.telegram.listener import run_listener
from finance.telegram.router import handle_incoming_text

__all__ = [
    "GMAIL_MCP_BIN",
    "GMAIL_MCP_PYTHON",
    "KEYCHAIN_BOT_TOKEN_ACCOUNT",
    "KEYCHAIN_CHAT_ID_ACCOUNT",
    "KEYCHAIN_SERVICE",
    "KeychainStore",
    "MAX_DAILY_SYNCS_SOFT_CAP",
    "MAX_MESSAGE_CHARS",
    "Opener",
    "SecretStore",
    "TELEGRAM_API_BASE",
    "TelegramError",
    "TransientTelegramError",
    "answer_with_codex",
    "api_call",
    "build_ai_context",
    "build_email_search_plan",
    "dispatch_agent_query",
    "execute_gmail_send",
    "extract_date_filter",
    "fetch_readonly_emails",
    "format_balances",
    "format_help",
    "format_recent",
    "format_search",
    "format_spend",
    "format_subs",
    "format_summary",
    "format_upcoming",
    "format_usd",
    "get_me",
    "get_updates",
    "handle_email_send_command",
    "handle_incoming_text",
    "handle_remind_command",
    "handle_statement_command",
    "main",
    "needs_email_context",
    "pair_chat",
    "parse_email_command",
    "run_listener",
    "run_sync_command",
    "send_message",
    "send_typing",
    "split_message",
    "validate_bot_token",
    "validate_chat_id",
]

if __name__ == "__main__":
    main()
