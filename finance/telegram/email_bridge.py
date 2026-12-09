"""Gmail search-plan builder, read-only fetch bridge, and confirmation-gated /draft & /send."""

from __future__ import annotations

import json
import re
import subprocess
import threading
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable

from finance.config import DEFAULT_GMAIL_MCP_BIN, DEFAULT_GMAIL_MCP_PYTHON, load_config

GMAIL_MCP_PYTHON = DEFAULT_GMAIL_MCP_PYTHON
GMAIL_MCP_BIN = DEFAULT_GMAIL_MCP_BIN
_GMAIL_HELPER_SCRIPT = Path(__file__).resolve().parent.parent / "gmail_helper.py"

_BASE_EMAIL_KEYWORDS = (
    "email", "emails", "mail", "inbox", "gmail", "unread", "digest",
    "message", "messages", "receipt", "receipts", "statement", "invoice",
    "work", "school", "personal",
    "assignment", "assignments", "deadline", "deadlines", "homework",
    "canvas", "syllabus", "exam", "exams", "midterm", "final", "course", "class", "professor",
)

_BASE_SCHOOL_HINTS = (
    "school", "university", "college", "canvas", "assignment", "assignments",
    "homework", "deadline", "deadlines", "exam", "exams", "quiz", "midterm",
    "final", "syllabus", "professor", "course", "class", "lecture", "grade",
)
_BASE_WORK_HINTS = ("work",)
_BASE_PERSONAL_HINTS = ("personal",)

_MONTH_MAP = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}

_STOPWORDS = {
    "the", "and", "for", "with", "this", "that", "have", "from", "what", "how",
    "much", "did", "spend", "spent", "last", "month", "week", "year", "about",
    "show", "tell", "list", "give", "any", "all", "are", "was", "were", "can",
    "you", "email", "emails", "mail", "inbox", "gmail", "school", "work",
    "personal", "find", "check", "look", "get", "since", "onward", "after",
    "before", "recent", "latest", "today", "summary", "summarize", "unread",
    "there", "their", "they", "them", "been", "being", "into", "over", "under",
}

_PENDING_SENDS_LOCK = threading.Lock()
_PENDING_SENDS: dict[str, dict[str, Any]] = {}
_PENDING_SEND_TTL_SECS = 300


def _hint_sets() -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    cfg = load_config()
    school = _BASE_SCHOOL_HINTS + cfg.extra_school_hints
    work = _BASE_WORK_HINTS + cfg.extra_work_hints
    personal = _BASE_PERSONAL_HINTS + cfg.extra_personal_hints
    all_kw = _BASE_EMAIL_KEYWORDS + cfg.extra_school_hints + cfg.extra_work_hints + cfg.extra_personal_hints
    return school, work, personal, all_kw


def needs_email_context(user_text: str, mode: str) -> bool:
    if mode == "digest":
        return True
    _, _, _, all_kw = _hint_sets()
    lower = user_text.lower()
    return any(re.search(rf"\b{re.escape(k)}\b", lower) for k in all_kw)


def extract_date_filter(user_text: str, today: date | None = None) -> str:
    """Parse an explicit or relative date range from user_text into a Gmail search date filter."""
    ref = today or datetime.now(timezone.utc).astimezone().date()
    lower = user_text.lower()

    # 1. Explicit ISO date: YYYY-MM-DD
    m = re.search(r"\b(20\d{2})-(\d{1,2})-(\d{1,2})\b", lower)
    if m:
        try:
            d = date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            return f"after:{d.strftime('%Y/%m/%d')}"
        except ValueError:
            pass

    # 2. Explicit Month Day (e.g. "Nov 25", "November 25th", "Nov 25, 2026")
    month_pat = "|".join(_MONTH_MAP.keys())
    m = re.search(rf"\b({month_pat})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?(?:,?\s*(20\d{{2}}))?\b", lower)
    if m:
        month = _MONTH_MAP[m.group(1)]
        day = int(m.group(2))
        year = int(m.group(3)) if m.group(3) else ref.year
        try:
            d = date(year, month, day)
            if not m.group(3) and (d - ref).days > 7:
                d = date(year - 1, month, day)
            return f"after:{d.strftime('%Y/%m/%d')}"
        except ValueError:
            pass

    # 3. Explicit MM/DD or MM/DD/YYYY
    m = re.search(r"\b(\d{1,2})/(\d{1,2})(?:/(20\d{2}))?\b", lower)
    if m:
        month, day = int(m.group(1)), int(m.group(2))
        year = int(m.group(3)) if m.group(3) else ref.year
        try:
            d = date(year, month, day)
            if not m.group(3) and (d - ref).days > 7:
                d = date(year - 1, month, day)
            return f"after:{d.strftime('%Y/%m/%d')}"
        except ValueError:
            pass

    # 4. Relative durations
    m = re.search(r"\b(?:last|past)\s+(\d+)\s+days?\b", lower)
    if m:
        return f"newer_than:{min(int(m.group(1)), 365)}d"
    m = re.search(r"\b(?:last|past)\s+(\d+)\s+weeks?\b", lower)
    if m:
        return f"newer_than:{min(int(m.group(1)) * 7, 365)}d"
    if re.search(r"\b(?:last|past)\s+month\b", lower):
        return "newer_than:31d"
    if re.search(r"\b(?:last|past)\s+week\b", lower):
        return "newer_than:8d"

    return "newer_than:21d"


def build_email_search_plan(
    user_text: str,
    *,
    mode: str = "question",
    today: date | None = None,
) -> dict[str, Any]:
    """Build a targeted account + date + keyword Gmail search plan from natural-language text."""
    school_hints, work_hints, personal_hints, _ = _hint_sets()
    lower = user_text.lower()
    aliases: list[str] = []
    if any(re.search(rf"\b{re.escape(k)}\b", lower) for k in school_hints):
        aliases.append("school")
    if any(re.search(rf"\b{re.escape(k)}\b", lower) for k in work_hints):
        aliases.append("work")
    if any(re.search(rf"\b{re.escape(k)}\b", lower) for k in personal_hints):
        aliases.append("personal")

    date_filter = "newer_than:7d" if mode == "digest" else extract_date_filter(user_text, today=today)
    base_filter = f"{date_filter} -in:sent -in:drafts"

    queries: list[str] = []
    if mode != "digest":
        if any(
            re.search(rf"\b{k}\b", lower)
            for k in (
                "assignment", "assignments", "deadline", "deadlines", "due", "homework",
                "exam", "exams", "quiz", "canvas", "course", "syllabus", "midterm", "final",
            )
        ):
            queries.append(
                "(assignment OR deadline OR due OR canvas OR exam OR quiz OR homework OR project OR paper OR midterm OR final OR announcement OR syllabus) "
                + base_filter
            )
        else:
            kws = [w for w in re.findall(r"[a-z0-9']{3,}", lower) if w not in _STOPWORDS and not w.isdigit()]
            if kws:
                queries.append(f"({' OR '.join(kws[:5])}) {base_filter}")

    queries.append(base_filter)
    max_per_query = 30 if len(aliases) == 1 else 15
    return {
        "aliases": aliases or None,
        "date_filter": date_filter,
        "queries": queries,
        "max_per_query": max_per_query,
        "max_full_bodies": 15,
        "max_body_chars": 1400,
    }


def fetch_readonly_emails(
    queries: list[str] | str = "-in:sent -in:drafts newer_than:21d",
    *,
    aliases: list[str] | None = None,
    max_per_query: int = 25,
    max_full_bodies: int = 15,
    max_body_chars: int = 1400,
    python_bin: Path | None = None,
) -> dict[str, Any]:
    """Read-only Gmail search + body extraction via ``finance/gmail_helper.py``."""
    exe = python_bin or GMAIL_MCP_PYTHON
    if not exe.exists():
        return {"accounts": [], "messages": [], "note": "gmail-readonly-mcp venv not found"}

    query_list = [queries] if isinstance(queries, str) else list(queries)
    plan_json = json.dumps(
        {
            "queries": query_list,
            "aliases": aliases,
            "max_per_query": max_per_query,
            "max_full_bodies": max_full_bodies,
            "max_body_chars": max_body_chars,
        }
    )
    try:
        proc = subprocess.run(
            [str(exe), str(_GMAIL_HELPER_SCRIPT), plan_json],
            capture_output=True,
            text=True,
            timeout=35,
        )
        if proc.returncode != 0:
            return {"accounts": [], "messages": [], "errors": [proc.stderr.strip()[:200]]}
        return json.loads(proc.stdout)
    except Exception as exc:
        return {"accounts": [], "messages": [], "errors": [str(exc)]}


def parse_email_command(arg: str) -> tuple[str, str, str, str] | None:
    """Parse ``<alias> <to> | <subject> | <body>`` into ``(alias, to, subject, body)``."""
    parts = [p.strip() for p in arg.split("|", 2)]
    if len(parts) != 3 or not all(parts):
        return None
    head_tokens = parts[0].split(None, 1)
    if len(head_tokens) != 2:
        return None
    alias, to_addr = head_tokens[0].strip(), head_tokens[1].strip()
    subject, body = parts[1], parts[2]
    if not alias or "@" not in to_addr or not subject or not body:
        return None
    return alias, to_addr, subject, body


def execute_gmail_send(
    *,
    from_alias: str,
    to_addr: str,
    subject: str,
    body: str,
    as_draft: bool,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> str:
    subcmd = "draft" if as_draft else "send"
    cmd = [
        str(GMAIL_MCP_BIN),
        subcmd,
        "--from",
        from_alias,
        "--to",
        to_addr,
        "--subject",
        subject,
    ]
    run_fn = runner or subprocess.run
    try:
        proc = run_fn(cmd, input=body, capture_output=True, text=True, timeout=30)
    except Exception as exc:
        return f"Could not run gmail-mcp {subcmd}: {exc}"
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip()
        return f"Email {subcmd} failed: {err or f'exit {proc.returncode}'}"
    try:
        data = json.loads(proc.stdout)
        sender_email = data.get("from_email") or from_alias
        if as_draft:
            return f'Draft saved in {from_alias} ({sender_email}) to {to_addr}: "{subject}"'
        return f'Sent from {from_alias} ({sender_email}) to {to_addr}: "{subject}"'
    except Exception:
        return f"Email {'draft saved' if as_draft else 'sent'} ({from_alias} -> {to_addr})."


def handle_pending_confirmation(
    chat_key: str,
    cleaned: str,
    *,
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> str | None:
    """Resolve an active /send confirmation if ``cleaned`` is YES or NO, else return None."""
    with _PENDING_SENDS_LOCK:
        pending = _PENDING_SENDS.get(chat_key)
        if pending is None:
            return None
        if time.time() > pending["expires_at"]:
            _PENDING_SENDS.pop(chat_key, None)
            return None
        lower = cleaned.lower()
        if lower in ("yes", "y", "confirm", "send"):
            _PENDING_SENDS.pop(chat_key, None)
            confirmed = dict(pending)
        elif lower in ("no", "n", "cancel", "stop"):
            _PENDING_SENDS.pop(chat_key, None)
            return "Cancelled — email was not sent."
        else:
            return None

    return execute_gmail_send(
        from_alias=confirmed["from_alias"],
        to_addr=confirmed["to_addr"],
        subject=confirmed["subject"],
        body=confirmed["body"],
        as_draft=False,
        runner=runner,
    )


def handle_email_send_command(
    arg: str,
    *,
    as_draft: bool,
    chat_key: str = "default",
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
) -> str:
    parsed = parse_email_command(arg)
    if not parsed:
        cmd = "/draft" if as_draft else "/send"
        return (
            f"Usage: {cmd} <personal|work|school> <to@email.com> | <Subject> | <Body>\n"
            f"Example: {cmd} work alice@example.com | Quick update | Hey Alice, all set!"
        )
    alias, to_addr, subject, body = parsed
    if as_draft:
        return execute_gmail_send(
            from_alias=alias,
            to_addr=to_addr,
            subject=subject,
            body=body,
            as_draft=True,
            runner=runner,
        )
    with _PENDING_SENDS_LOCK:
        _PENDING_SENDS[chat_key] = {
            "from_alias": alias,
            "to_addr": to_addr,
            "subject": subject,
            "body": body,
            "expires_at": time.time() + _PENDING_SEND_TTL_SECS,
        }
    preview = body if len(body) <= 500 else (body[:500].rstrip() + "…")
    return (
        "Confirm email to send:\n"
        f"From: {alias}\n"
        f"To: {to_addr}\n"
        f"Subject: {subject}\n\n"
        f"{preview}\n\n"
        "Reply YES to send, or NO to cancel (expires in 5 min)."
    )
