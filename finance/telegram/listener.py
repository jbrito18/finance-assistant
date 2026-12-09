"""Two-way Telegram long-polling daemon locked to the single paired chat ID."""

from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

from finance.db import connect, now_iso
from finance.telegram.client import (
    KEYCHAIN_BOT_TOKEN_ACCOUNT,
    KEYCHAIN_CHAT_ID_ACCOUNT,
    SecretStore,
    TelegramError,
    TransientTelegramError,
    get_updates,
    send_message,
    send_typing,
)
from finance.telegram.router import handle_incoming_text


def _load_offset(offset_file: Path) -> int | None:
    try:
        raw = offset_file.read_text(encoding="utf-8").strip()
        return int(raw) if raw.isdigit() else None
    except Exception:
        return None


def _save_offset(offset_file: Path, offset: int) -> None:
    try:
        tmp = offset_file.with_suffix(".tmp")
        tmp.write_text(f"{int(offset)}\n", encoding="utf-8")
        os.chmod(tmp, 0o600)
        tmp.replace(offset_file)
    except Exception:
        pass


def run_listener(
    db_path: Path,
    store: SecretStore,
    *,
    poll_timeout: int = 30,
) -> None:
    """Long-polling loop listening for messages from the paired chat ID only."""
    token = store.get(KEYCHAIN_BOT_TOKEN_ACCOUNT)
    allowed_chat_id = store.get(KEYCHAIN_CHAT_ID_ACCOUNT)
    if not token or not allowed_chat_id:
        raise TelegramError(
            "Telegram bot is not fully configured. Run `finance-telegram setup` and `finance-telegram pair` first."
        )

    offset_file = db_path.parent / ".telegram_offset"
    offset: int | None = _load_offset(offset_file)
    backoff = 2
    transient_streak = 0
    print(f"[{now_iso()}] finance-telegram listener started (authorized chat_id={allowed_chat_id})", flush=True)

    while True:
        try:
            updates = get_updates(token, offset=offset, timeout=poll_timeout)
            backoff = 2
            transient_streak = 0
            for upd in updates:
                uid = int(upd.get("update_id", 0))
                offset = uid + 1
                _save_offset(offset_file, offset)
                msg = upd.get("message") or {}
                chat = msg.get("chat") or {}
                cid = str(chat.get("id") or "")
                text = msg.get("text") or ""
                if not cid or not text:
                    continue
                if cid != allowed_chat_id:
                    print(f"[{now_iso()}] Ignored unauthorized message from chat_id={cid}", file=sys.stderr, flush=True)
                    continue

                print(f"[{now_iso()}] Received message from chat_id={cid} (len={len(text)})", flush=True)
                send_typing(token, cid)
                stop_typing = threading.Event()

                def _keep_typing(_cid: str = cid, _stop: threading.Event = stop_typing) -> None:
                    while not _stop.wait(4.0):
                        send_typing(token, _cid)

                typing_thread = threading.Thread(target=_keep_typing, daemon=True)
                typing_thread.start()

                conn = connect(db_path)
                is_async = False
                try:
                    def _send_async(msg_text: str, _cid: str = cid, _stop: threading.Event = stop_typing) -> None:
                        _stop.set()
                        try:
                            if msg_text:
                                send_message(token, _cid, msg_text)
                                print(f"[{now_iso()}] Sent async reply to chat_id={_cid} (len={len(msg_text)})", flush=True)
                        except Exception as exc:
                            print(f"[{now_iso()}] Async reply error: {exc}", file=sys.stderr, flush=True)

                    reply = handle_incoming_text(conn, text, db_path=db_path, async_reply_fn=_send_async, chat_key=cid)
                    if not reply:
                        is_async = True
                finally:
                    conn.close()
                if reply:
                    stop_typing.set()
                    send_message(token, cid, reply)
                    print(f"[{now_iso()}] Sent reply to chat_id={cid} (len={len(reply)})", flush=True)
                elif not is_async:
                    stop_typing.set()
        except KeyboardInterrupt:
            print(f"[{now_iso()}] finance-telegram listener stopped.", flush=True)
            return
        except TransientTelegramError as exc:
            transient_streak += 1
            # Idle long-poll socket drops happen normally; only log persistent streaks.
            if transient_streak >= 3:
                print(
                    f"[{now_iso()}] Telegram transient poll error (x{transient_streak}): {exc} (retrying in {backoff}s)",
                    file=sys.stderr,
                    flush=True,
                )
            time.sleep(min(backoff, 10) if transient_streak < 3 else backoff)
            backoff = min(backoff * 2, 60)
        except TelegramError as exc:
            print(f"[{now_iso()}] Telegram poll error: {exc} (retrying in {backoff}s)", file=sys.stderr, flush=True)
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)
        except Exception as exc:
            print(f"[{now_iso()}] Unexpected listener error: {exc} (retrying in {backoff}s)", file=sys.stderr, flush=True)
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)
