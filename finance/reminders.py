"""Payment due-date reminders, close-date statement snapshots, and deduplicated alerts."""

from __future__ import annotations

import calendar
import sqlite3
from datetime import date, datetime, timedelta, timezone
from typing import Any

from finance.db import now_iso


def _add_months_clamped(d: date, months: int, target_day: int | None = None) -> date:
    total = (d.year * 12 + (d.month - 1)) + months
    year = total // 12
    month = (total % 12) + 1
    day = target_day if target_day is not None else d.day
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(max(1, day), last_day))


def _next_date_for_day_of_month(due_day: int, today: date | None = None) -> str:
    ref = today or datetime.now(timezone.utc).astimezone().date()
    clamped = min(max(1, due_day), calendar.monthrange(ref.year, ref.month)[1])
    candidate = date(ref.year, ref.month, clamped)
    if candidate < ref:
        candidate = _add_months_clamped(ref, 1, target_day=due_day)
    return candidate.isoformat()


def _advance_past_due_date(due_date_str: str, cadence: str, due_day: int | None, today: date) -> str:
    d = date.fromisoformat(due_date_str)
    c = cadence.lower()
    if c == "once" or d >= today:
        return due_date_str
    while d < today:
        if c == "weekly":
            d = d + timedelta(days=7)
        elif c == "monthly":
            d = _add_months_clamped(d, 1, target_day=due_day or d.day)
        elif c == "quarterly":
            d = _add_months_clamped(d, 3, target_day=due_day or d.day)
        elif c in ("annual", "yearly"):
            d = _add_months_clamped(d, 12, target_day=due_day or d.day)
        else:
            break
    return d.isoformat()


def _most_recent_close_date(close_day: int, today: date) -> date:
    clamped = min(max(1, close_day), calendar.monthrange(today.year, today.month)[1])
    candidate = date(today.year, today.month, clamped)
    if candidate > today:
        candidate = _add_months_clamped(today, -1, target_day=close_day)
    return candidate


def upsert_payment_reminder(
    conn: sqlite3.Connection,
    *,
    name: str,
    next_due_date: str | None = None,
    due_day: int | None = None,
    cadence: str = "monthly",
    kind: str = "bill",
    expected_amount: float | None = None,
    currency: str = "USD",
    account_ref: str = "",
    owner_tag: str = "Personal",
    status: str = "active",
    notes: str = "",
    close_day: int | None = None,
    statement_balance: float | None = None,
    statement_date: str | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    ref_today = today or datetime.now(timezone.utc).astimezone().date()
    existing = conn.execute("SELECT * FROM payment_reminders WHERE lower(name) = lower(?)", (name.strip(),)).fetchone()
    canonical_name = existing["name"] if existing else name.strip()

    if next_due_date:
        parsed = date.fromisoformat(next_due_date)
        resolved_date = parsed.isoformat()
        resolved_day = due_day if due_day is not None else (parsed.day if cadence == "monthly" else None)
    elif due_day is not None:
        if not (1 <= due_day <= 31):
            raise ValueError("due_day must be between 1 and 31.")
        resolved_day = due_day
        resolved_date = _next_date_for_day_of_month(due_day, today=ref_today)
    elif existing:
        resolved_date = existing["next_due_date"]
        resolved_day = existing["due_day"]
    else:
        raise ValueError("Provide either next_due_date (YYYY-MM-DD) or due_day (1-31).")

    if close_day is not None and not (1 <= close_day <= 31):
        raise ValueError("close_day must be between 1 and 31.")

    account_id = ""
    if account_ref.strip():
        acct = conn.execute(
            "SELECT id FROM accounts WHERE id = ? OR lower(name) LIKE ? LIMIT 1",
            (account_ref.strip(), f"%{account_ref.strip().lower()}%"),
        ).fetchone()
        if acct:
            account_id = acct["id"]
    elif existing:
        account_id = existing["account_id"]

    amt_val = round(float(expected_amount), 2) if expected_amount is not None else None
    stmt_bal_val = round(abs(float(statement_balance)), 2) if statement_balance is not None else None
    stmt_date_val = None
    if statement_date:
        stmt_date_val = date.fromisoformat(statement_date).isoformat()
    elif stmt_bal_val is not None:
        effective_close = close_day if close_day is not None else (existing["close_day"] if existing else None)
        stmt_date_val = (
            _most_recent_close_date(effective_close, ref_today).isoformat()
            if effective_close
            else ref_today.isoformat()
        )

    now_ts = now_iso()
    conn.execute(
        """
        INSERT INTO payment_reminders (
            name, kind, due_day, next_due_date, cadence, expected_amount,
            currency, account_id, owner_tag, status, notes, updated_at,
            close_day, statement_balance, statement_date
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(name) DO UPDATE SET
            kind = excluded.kind,
            due_day = COALESCE(excluded.due_day, payment_reminders.due_day),
            next_due_date = excluded.next_due_date,
            cadence = excluded.cadence,
            expected_amount = COALESCE(excluded.expected_amount, payment_reminders.expected_amount),
            currency = excluded.currency,
            account_id = CASE WHEN excluded.account_id != '' THEN excluded.account_id ELSE payment_reminders.account_id END,
            owner_tag = excluded.owner_tag,
            status = excluded.status,
            notes = CASE WHEN excluded.notes != '' THEN excluded.notes ELSE payment_reminders.notes END,
            updated_at = excluded.updated_at,
            close_day = COALESCE(excluded.close_day, payment_reminders.close_day),
            statement_balance = COALESCE(excluded.statement_balance, payment_reminders.statement_balance),
            statement_date = COALESCE(excluded.statement_date, payment_reminders.statement_date)
        """,
        (
            canonical_name,
            kind if not existing or kind != "bill" else existing["kind"],
            resolved_day,
            resolved_date,
            cadence,
            amt_val,
            currency.upper(),
            account_id,
            owner_tag,
            status,
            notes,
            now_ts,
            close_day,
            stmt_bal_val,
            stmt_date_val,
        ),
    )

    if stmt_bal_val is not None and stmt_date_val and account_id:
        conn.execute(
            """
            INSERT INTO statement_snapshots (account_id, card_name, statement_date, statement_balance, source, captured_at)
            VALUES (?, ?, ?, ?, 'manual', ?)
            ON CONFLICT(account_id, statement_date) DO UPDATE SET
                card_name = excluded.card_name,
                statement_balance = excluded.statement_balance,
                source = excluded.source,
                captured_at = excluded.captured_at
            """,
            (account_id, canonical_name, stmt_date_val, stmt_bal_val, now_ts),
        )

    conn.commit()
    return dict(conn.execute("SELECT * FROM payment_reminders WHERE name = ?", (canonical_name,)).fetchone())


def capture_close_date_statements(
    conn: sqlite3.Connection,
    *,
    today: date | None = None,
    grace_days: int = 2,
) -> list[dict[str, Any]]:
    """Snapshot credit card statement balances automatically on (or within grace_days after) each card's close_day."""
    ref_today = today or datetime.now(timezone.utc).astimezone().date()
    rows = conn.execute(
        """
        SELECT r.*, a.balance AS live_balance
        FROM payment_reminders r
        JOIN accounts a ON a.id = r.account_id
        WHERE r.status = 'active'
          AND r.close_day IS NOT NULL
          AND r.account_id != ''
          AND a.balance IS NOT NULL
        """
    ).fetchall()

    captured: list[dict[str, Any]] = []
    now_ts = now_iso()
    for r in rows:
        close_dt = _most_recent_close_date(int(r["close_day"]), ref_today)
        days_since_close = (ref_today - close_dt).days
        if not (0 <= days_since_close <= grace_days):
            continue
        close_iso = close_dt.isoformat()
        already = conn.execute(
            "SELECT 1 FROM statement_snapshots WHERE account_id = ? AND statement_date = ?",
            (r["account_id"], close_iso),
        ).fetchone()
        if already is not None:
            continue
        if r["statement_date"] and r["statement_date"] >= close_iso:
            continue

        live_bal = float(r["live_balance"])
        stmt_bal = round(abs(live_bal), 2) if live_bal < 0 else 0.0
        conn.execute(
            """
            INSERT OR IGNORE INTO statement_snapshots (account_id, card_name, statement_date, statement_balance, source, captured_at)
            VALUES (?, ?, ?, ?, 'auto_close', ?)
            """,
            (r["account_id"], r["name"], close_iso, stmt_bal, now_ts),
        )
        conn.execute(
            """
            UPDATE payment_reminders
            SET statement_balance = ?, statement_date = ?, updated_at = ?
            WHERE id = ?
            """,
            (stmt_bal, close_iso, now_ts, r["id"]),
        )
        captured.append(
            {
                "card_name": r["name"],
                "account_id": r["account_id"],
                "statement_date": close_iso,
                "statement_balance": stmt_bal,
            }
        )

    if captured:
        conn.commit()
    return captured


def remove_payment_reminder(conn: sqlite3.Connection, ref: str) -> bool:
    cur = conn.execute(
        "DELETE FROM payment_reminders WHERE CAST(id AS TEXT) = ? OR lower(name) = lower(?)",
        (ref.strip(), ref.strip()),
    )
    conn.commit()
    return cur.rowcount > 0


def list_upcoming_payments(
    conn: sqlite3.Connection,
    *,
    within_days: int = 7,
    today: date | None = None,
    include_already_alerted: bool = True,
) -> list[dict[str, Any]]:
    """Return active payment_reminders and subscriptions due within ``within_days``."""
    ref_today = today or datetime.now(timezone.utc).astimezone().date()
    horizon = ref_today + timedelta(days=max(0, int(within_days)))
    items: list[dict[str, Any]] = []

    rem_rows = conn.execute(
        "SELECT * FROM payment_reminders WHERE status = 'active' ORDER BY next_due_date ASC, name ASC"
    ).fetchall()
    for r in rem_rows:
        due_str = _advance_past_due_date(r["next_due_date"], r["cadence"], r["due_day"], ref_today)
        if due_str != r["next_due_date"]:
            conn.execute(
                "UPDATE payment_reminders SET next_due_date = ?, updated_at = ? WHERE id = ?",
                (due_str, now_iso(), r["id"]),
            )
        due_dt = date.fromisoformat(due_str)
        if not (ref_today <= due_dt <= horizon):
            continue
        alert_key = f"payment_reminder:reminder:{r['id']}:{due_str}"
        already_sent = conn.execute("SELECT 1 FROM alerts_sent WHERE alert_key = ?", (alert_key,)).fetchone() is not None
        if already_sent and not include_already_alerted:
            continue

        live_balance = None
        account_label = ""
        if r["account_id"]:
            acct = conn.execute("SELECT name, balance FROM accounts WHERE id = ?", (r["account_id"],)).fetchone()
            if acct:
                account_label = acct["name"]
                live_balance = acct["balance"]

        items.append(
            {
                "source": "reminder",
                "id": r["id"],
                "name": r["name"],
                "kind": r["kind"],
                "due_date": due_str,
                "days_until": (due_dt - ref_today).days,
                "amount": r["expected_amount"],
                "statement_balance": r["statement_balance"],
                "statement_date": r["statement_date"],
                "close_day": r["close_day"],
                "live_account_balance": live_balance,
                "currency": r["currency"],
                "payment_source": account_label,
                "owner_tag": r["owner_tag"],
                "cadence": r["cadence"],
                "alert_key": alert_key,
                "already_sent": already_sent,
            }
        )

    sub_rows = conn.execute(
        """
        SELECT * FROM subscriptions
        WHERE status IN ('active', 'trial', 'price_increased')
          AND next_expected_date IS NOT NULL
          AND next_expected_date != ''
        ORDER BY next_expected_date ASC, display_name ASC
        """
    ).fetchall()
    for s in sub_rows:
        due_str = _advance_past_due_date(s["next_expected_date"], s["cadence"], None, ref_today)
        if due_str != s["next_expected_date"]:
            conn.execute(
                "UPDATE subscriptions SET next_expected_date = ?, updated_at = ? WHERE id = ?",
                (due_str, now_iso(), s["id"]),
            )
        due_dt = date.fromisoformat(due_str)
        if not (ref_today <= due_dt <= horizon):
            continue
        alert_key = f"payment_reminder:sub:{s['id']}:{due_str}"
        already_sent = conn.execute("SELECT 1 FROM alerts_sent WHERE alert_key = ?", (alert_key,)).fetchone() is not None
        if already_sent and not include_already_alerted:
            continue

        items.append(
            {
                "source": "subscription",
                "id": s["id"],
                "name": s["display_name"],
                "kind": "subscription",
                "due_date": due_str,
                "days_until": (due_dt - ref_today).days,
                "amount": float(s["expected_amount"]),
                "statement_balance": None,
                "statement_date": None,
                "close_day": None,
                "live_account_balance": None,
                "currency": s["currency"],
                "payment_source": s["payment_source"],
                "owner_tag": s["owner_tag"],
                "cadence": s["cadence"],
                "alert_key": alert_key,
                "already_sent": already_sent,
            }
        )

    conn.commit()
    items.sort(key=lambda item: (item["due_date"], item["name"].lower()))
    return items


def format_payment_reminder_message(items: list[dict[str, Any]], *, within_days: int = 7) -> str:
    if not items:
        return ""
    lines = [f"⏰ Upcoming Payment Reminders (next {within_days} days):"]
    for item in items:
        days = int(item["days_until"])
        when = "today" if days == 0 else ("tomorrow" if days == 1 else f"in {days} days")
        amt_part = ""
        if item.get("statement_balance") is not None:
            stmt_bal = float(item["statement_balance"])
            amt_part = f" — statement balance ${stmt_bal:,.2f}"
            if item.get("live_account_balance") is not None:
                live_abs = abs(float(item["live_account_balance"]))
                if abs(live_abs - stmt_bal) >= 1.0:
                    amt_part += f" (current ${live_abs:,.2f})"
        elif item["amount"] is not None:
            amt_part = f" — ${float(item['amount']):,.2f}"
        elif item["live_account_balance"] is not None:
            bal = abs(float(item["live_account_balance"]))
            amt_part = f" — current balance ${bal:,.2f}"
        src_part = f" ({item['payment_source']})" if item["payment_source"] else ""
        lines.append(f"• {item['name']}{amt_part} — due {item['due_date']} ({when}){src_part}")
    return "\n".join(lines)


def send_due_payment_reminders(
    conn: sqlite3.Connection,
    *,
    within_days: int = 7,
    today: date | None = None,
    send: bool = True,
    sender_fn: Any = None,
) -> dict[str, Any]:
    pending = list_upcoming_payments(conn, within_days=within_days, today=today, include_already_alerted=False)
    if not pending:
        return {"ok": True, "due_count": 0, "sent": False, "items": []}

    message = format_payment_reminder_message(pending, within_days=within_days)
    if not send:
        return {"ok": True, "due_count": len(pending), "sent": False, "message": message, "items": pending}

    if sender_fn is not None:
        sender_fn(message)
        channel = "telegram"
    else:
        from finance.telegram import client as tg_client

        tg_store = tg_client.KeychainStore()
        tok = tg_store.get(tg_client.KEYCHAIN_BOT_TOKEN_ACCOUNT)
        cid = tg_store.get(tg_client.KEYCHAIN_CHAT_ID_ACCOUNT)
        if not tok or not cid:
            raise RuntimeError("Telegram is not configured/paired yet.")
        tg_client.send_message(tok, cid, message)
        channel = "telegram"

    sent_at = now_iso()
    for item in pending:
        conn.execute(
            "INSERT OR IGNORE INTO alerts_sent (alert_key, channel, sent_at, summary) VALUES (?, ?, ?, ?)",
            (item["alert_key"], channel, sent_at, f"{item['name']} due {item['due_date']}"),
        )
    conn.commit()
    return {"ok": True, "due_count": len(pending), "sent": True, "channel": channel, "message": message, "items": pending}
