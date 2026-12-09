"""Telegram Bot API client, macOS Keychain storage, chunking, and chat pairing."""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from typing import Any, Callable

from finance.keychain import MacOSKeychainStore, SecretStore

KEYCHAIN_SERVICE = "finance-ledger-telegram"
KEYCHAIN_BOT_TOKEN_ACCOUNT = "bot-token"
KEYCHAIN_CHAT_ID_ACCOUNT = "chat-id"

TELEGRAM_API_BASE = "https://api.telegram.org"
MAX_MESSAGE_CHARS = 4000

_SAFE_BOT_TOKEN = re.compile(r"^[0-9]{5,15}:[A-Za-z0-9_-]{20,100}$")
_SAFE_CHAT_ID = re.compile(r"^-?[0-9]{5,20}$")

Opener = Callable[[urllib.request.Request, int], Any]


class TelegramError(Exception):
    """Raised when Telegram configuration, Keychain access, or API calls fail."""


class TransientTelegramError(TelegramError):
    """Raised on transient network resets/timeouts (e.g. idle long-poll socket drops)."""


class KeychainStore(MacOSKeychainStore):
    """Stores Telegram bot token and paired chat ID in the macOS login Keychain."""

    def __init__(self, service: str = KEYCHAIN_SERVICE) -> None:
        super().__init__(service, error_cls=TelegramError)


def validate_bot_token(token: str) -> str:
    cleaned = token.strip()
    if not _SAFE_BOT_TOKEN.match(cleaned):
        raise TelegramError(
            "Invalid Telegram Bot Token format. Expected '<digits>:<token>' from @BotFather."
        )
    return cleaned


def validate_chat_id(chat_id: str | int) -> str:
    cleaned = str(chat_id).strip()
    if not _SAFE_CHAT_ID.match(cleaned):
        raise TelegramError(f"Invalid Telegram chat ID: {cleaned!r}")
    return cleaned


def _default_open(req: urllib.request.Request, timeout: int) -> Any:
    return urllib.request.urlopen(req, timeout=timeout)


def api_call(
    token: str,
    method: str,
    payload: dict[str, Any] | None = None,
    *,
    opener: Opener | None = None,
    timeout: int = 35,
    retries: int = 3,
) -> Any:
    """Invoke a Telegram Bot API method with transient-network retries and no token leaks."""
    tok = validate_bot_token(token)
    url = f"{TELEGRAM_API_BASE}/bot{tok}/{method}"
    data = json.dumps(payload or {}).encode("utf-8")
    open_fn = opener or _default_open
    max_attempts = max(1, int(retries))

    last_exc: Exception | None = None
    raw = ""
    for attempt in range(1, max_attempts + 1):
        req = urllib.request.Request(
            url,
            data=data,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "Connection": "close",
                "User-Agent": "finance-telegram/2.0",
            },
        )
        try:
            with open_fn(req, timeout) as resp:
                raw = resp.read().decode("utf-8")
            last_exc = None
            break
        except urllib.error.HTTPError as exc:
            code = exc.code
            detail = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
                parsed_err = json.loads(err_body)
                detail = parsed_err.get("description", "")
            except Exception:
                pass
            finally:
                exc.close()
            if code in (429, 500, 502, 503, 504) and attempt < max_attempts:
                time.sleep(min(2 * attempt, 5))
                continue
            suffix = f" ({detail})" if detail else ""
            raise TelegramError(f"Telegram API '{method}' failed with HTTP {code}{suffix}.") from exc
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            last_exc = exc
            if attempt < max_attempts:
                time.sleep(min(attempt, 3))
                continue
            reason = exc.reason if isinstance(exc, urllib.error.URLError) else str(exc)
            raise TransientTelegramError(
                f"Could not reach Telegram API after {max_attempts} attempts: {reason}"
            ) from exc

    if last_exc is not None:
        raise TransientTelegramError(f"Could not reach Telegram API: {last_exc}") from last_exc

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise TelegramError(f"Telegram API '{method}' returned invalid JSON.") from exc

    if not isinstance(parsed, dict) or not parsed.get("ok"):
        desc = parsed.get("description", "unknown error") if isinstance(parsed, dict) else "unexpected payload"
        raise TelegramError(f"Telegram API '{method}' returned error: {desc}")
    return parsed.get("result")


def split_message(text: str, max_len: int = MAX_MESSAGE_CHARS) -> list[str]:
    """Split long messages cleanly on newline or space boundaries for Telegram's 4096-char limit."""
    stripped = text.strip()
    if not stripped:
        return []
    if len(stripped) <= max_len:
        return [stripped]

    chunks: list[str] = []
    remaining = stripped
    while len(remaining) > max_len:
        cut = remaining.rfind("\n", 0, max_len)
        if cut < max_len // 3:
            cut = remaining.rfind(" ", 0, max_len)
        if cut < max_len // 3:
            cut = max_len
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)
    return chunks


def get_me(token: str, *, opener: Opener | None = None) -> dict[str, Any]:
    return api_call(token, "getMe", {}, opener=opener, timeout=15)


def send_message(
    token: str,
    chat_id: str | int,
    text: str,
    *,
    opener: Opener | None = None,
) -> list[dict[str, Any]]:
    cid = validate_chat_id(chat_id)
    chunks = split_message(text)
    if not chunks:
        raise TelegramError("Message text is empty.")
    sent: list[dict[str, Any]] = []
    for chunk in chunks:
        res = api_call(
            token,
            "sendMessage",
            {
                "chat_id": cid,
                "text": chunk,
                "disable_web_page_preview": True,
            },
            opener=opener,
            timeout=20,
        )
        sent.append(res)
    return sent


def send_typing(token: str, chat_id: str | int, *, opener: Opener | None = None) -> None:
    try:
        api_call(
            token,
            "sendChatAction",
            {"chat_id": validate_chat_id(chat_id), "action": "typing"},
            opener=opener,
            timeout=10,
            retries=1,
        )
    except TelegramError:
        pass


def get_updates(
    token: str,
    *,
    offset: int | None = None,
    timeout: int = 30,
    opener: Opener | None = None,
) -> list[dict[str, Any]]:
    payload: dict[str, Any] = {
        "timeout": timeout,
        "allowed_updates": ["message"],
    }
    if offset is not None:
        payload["offset"] = int(offset)
    result = api_call(token, "getUpdates", payload, opener=opener, timeout=timeout + 10, retries=1)
    return result if isinstance(result, list) else []


def pair_chat(
    token: str,
    *,
    timeout_seconds: int = 120,
    opener: Opener | None = None,
) -> dict[str, Any]:
    """Wait for the user to send a message to the bot and return their chat metadata."""
    deadline = time.time() + timeout_seconds
    offset: int | None = None
    now_ts = int(time.time())

    while time.time() < deadline:
        remaining = max(1, min(20, int(deadline - time.time())))
        updates = get_updates(token, offset=offset, timeout=remaining, opener=opener)
        for upd in updates:
            uid = int(upd.get("update_id", 0))
            offset = uid + 1
            msg = upd.get("message") or {}
            chat = msg.get("chat") or {}
            msg_date = int(msg.get("date") or 0)
            if chat.get("id") is not None and (msg_date == 0 or (now_ts - msg_date) <= 600):
                return {
                    "chat_id": validate_chat_id(chat["id"]),
                    "username": chat.get("username") or "",
                    "first_name": chat.get("first_name") or "",
                    "last_update_id": uid,
                }
    raise TelegramError(
        f"Timed out after {timeout_seconds}s waiting for a message to your bot. "
        "Open your bot in Telegram, press Start (or send 'hi'), and run pairing again."
    )


__all__ = [
    "KEYCHAIN_BOT_TOKEN_ACCOUNT",
    "KEYCHAIN_CHAT_ID_ACCOUNT",
    "KEYCHAIN_SERVICE",
    "KeychainStore",
    "MAX_MESSAGE_CHARS",
    "Opener",
    "SecretStore",
    "TELEGRAM_API_BASE",
    "TelegramError",
    "TransientTelegramError",
    "api_call",
    "get_me",
    "get_updates",
    "pair_chat",
    "send_message",
    "send_typing",
    "split_message",
    "validate_bot_token",
    "validate_chat_id",
]
