"""Command-line interface for ``finance-telegram``."""

from __future__ import annotations

import argparse
import getpass
import json
import sys
from pathlib import Path

from finance.config import DEFAULT_DB
from finance.telegram.client import (
    KEYCHAIN_BOT_TOKEN_ACCOUNT,
    KEYCHAIN_CHAT_ID_ACCOUNT,
    KeychainStore,
    TelegramError,
    get_me,
    pair_chat,
    send_message,
    validate_bot_token,
    validate_chat_id,
)
from finance.telegram.formatters import format_help
from finance.telegram.listener import run_listener


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="finance-telegram", description="Two-way Telegram assistant for Finance Ledger.")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="Path to SQLite DB (default ~/Finance/finance.db)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    setup_p = sub.add_parser("setup", help="save Telegram BotFather token to macOS Keychain and verify")
    setup_p.add_argument("--token-file", type=Path, help="read bot token from a file")
    setup_p.add_argument("--stdin", action="store_true", help="read bot token from stdin")

    pair_p = sub.add_parser("pair", help="pair with your personal Telegram chat ID")
    pair_p.add_argument("--chat-id", help="explicit chat ID (if omitted, waits for you to message the bot)")
    pair_p.add_argument("--timeout", type=int, default=120, help="seconds to wait for /start (default 120)")

    sub.add_parser("status", help="show Telegram bot & pairing status")

    send_p = sub.add_parser("send", help="send a message to your paired Telegram chat")
    send_p.add_argument("message", nargs="*", help="message text (reads from stdin if omitted)")
    send_p.add_argument("--if-configured", action="store_true", help="skip cleanly if Telegram is not paired yet")

    listen_p = sub.add_parser("listen", help="run the two-way Telegram long-polling bot listener")
    listen_p.add_argument("--poll-timeout", type=int, default=30)

    sub.add_parser("disconnect", help="remove stored Telegram credentials from macOS Keychain")

    args = parser.parse_args(argv)
    store = KeychainStore()

    try:
        if args.cmd == "setup":
            if args.token_file:
                raw_token = args.token_file.read_text(encoding="utf-8").strip()
            elif args.stdin:
                raw_token = sys.stdin.read().strip()
            else:
                raw_token = getpass.getpass("Paste Telegram Bot Token from @BotFather (hidden): ").strip()
            token = validate_bot_token(raw_token)
            me = get_me(token)
            store.set(KEYCHAIN_BOT_TOKEN_ACCOUNT, token)
            print(
                json.dumps(
                    {
                        "ok": True,
                        "saved_to_keychain": True,
                        "bot_id": me.get("id"),
                        "username": me.get("username"),
                        "first_name": me.get("first_name"),
                        "bot_link": f"https://t.me/{me.get('username')}" if me.get("username") else None,
                    },
                    indent=2,
                )
            )
        elif args.cmd == "pair":
            token = store.get(KEYCHAIN_BOT_TOKEN_ACCOUNT)
            if not token:
                raise TelegramError("Bot token not saved yet. Run `finance-telegram setup` first.")
            if args.chat_id:
                cid = validate_chat_id(args.chat_id)
                info = {"chat_id": cid, "username": "", "first_name": ""}
            else:
                info = pair_chat(token, timeout_seconds=args.timeout)
            store.set(KEYCHAIN_CHAT_ID_ACCOUNT, info["chat_id"])
            send_message(
                token,
                info["chat_id"],
                "Connected to your Finance & Email Assistant!\n\n" + format_help(),
            )
            print(json.dumps({"ok": True, "paired": True, **info}, indent=2))
        elif args.cmd == "status":
            token = store.get(KEYCHAIN_BOT_TOKEN_ACCOUNT)
            cid = store.get(KEYCHAIN_CHAT_ID_ACCOUNT)
            bot_info = None
            if token:
                try:
                    me = get_me(token)
                    bot_info = {"username": me.get("username"), "first_name": me.get("first_name")}
                except TelegramError:
                    bot_info = {"error": "stored token failed getMe check"}
            print(
                json.dumps(
                    {
                        "token_configured": bool(token),
                        "chat_paired": bool(cid),
                        "chat_id": cid,
                        "bot": bot_info,
                    },
                    indent=2,
                )
            )
        elif args.cmd == "send":
            token = store.get(KEYCHAIN_BOT_TOKEN_ACCOUNT)
            cid = store.get(KEYCHAIN_CHAT_ID_ACCOUNT)
            if not token or not cid:
                if args.if_configured:
                    print(json.dumps({"ok": True, "skipped": True, "reason": "Telegram not configured"}, indent=2))
                    return
                raise TelegramError("Telegram is not configured/paired. Run `finance-telegram setup` and `pair` first.")
            text = " ".join(args.message).strip() if args.message else sys.stdin.read().strip()
            if not text:
                raise TelegramError("Message text is empty.")
            sent = send_message(token, cid, text)
            print(
                json.dumps(
                    {"ok": True, "chunks_sent": len(sent), "message_ids": [m.get("message_id") for m in sent]},
                    indent=2,
                )
            )
        elif args.cmd == "listen":
            run_listener(args.db, store, poll_timeout=args.poll_timeout)
        elif args.cmd == "disconnect":
            store.delete(KEYCHAIN_BOT_TOKEN_ACCOUNT)
            store.delete(KEYCHAIN_CHAT_ID_ACCOUNT)
            print(json.dumps({"ok": True, "disconnected": True}, indent=2))
    except TelegramError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2), file=sys.stderr)
        sys.exit(1)
