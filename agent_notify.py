#!/usr/bin/env python3
"""CLI entrypoint for sending AI agent task-completion notifications to Telegram."""

from __future__ import annotations

from finance.hooks.agent_notify import (
    MAX_SUMMARY_CHARS,
    MAX_TASK_CHARS,
    build_notification_message,
    clean_for_phone,
    detect_watched_project,
    handle_hook_payload,
    main,
    read_last_from_transcript,
    send_telegram_notification,
)

__all__ = [
    "MAX_SUMMARY_CHARS",
    "MAX_TASK_CHARS",
    "build_notification_message",
    "clean_for_phone",
    "detect_watched_project",
    "handle_hook_payload",
    "main",
    "read_last_from_transcript",
    "send_telegram_notification",
]

if __name__ == "__main__":
    main()
