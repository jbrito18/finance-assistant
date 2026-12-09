"""Local Telegram command formatters and SimpleFIN / reminder handlers."""

from __future__ import annotations

import re
import sqlite3
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any

from finance import reminders, simplefin, subscriptions, transactions
from finance.config import load_config
from finance.db import canonical_merchant, compute_txn_hash, now_iso
from finance.telegram.client import Opener

MAX_DAILY_SYNCS_SOFT_CAP = 20  # Stay safely below SimpleFIN's 24 req/day cap.


def format_usd(amount: float | None, currency: str = "USD") -> str:
    if amount is None:
        return "n/a"
    sign = "-" if amount < 0 else ""
    val = abs(float(amount))
    if currency.upper() == "USD":
        return f"{sign}${val:,.2f}"
    return f"{sign}{val:,.2f} {currency.upper()}"


def format_help() -> str:
    return (
        "Finance & Email Assistant Commands:\n"
        "/summary — Net balances, subscriptions & 30d spend\n"
        "/balances — All connected bank & card balances\n"
        "/subs — Tracked recurring subscriptions\n"
        "/upcoming [days] — Payments & subs due soon (default 14d)\n"
        "/remind <name> <day|YYYY-MM-DD> [$amt] — Add payment reminder\n"
        "/statement <card> $<amt> — Set a card's statement balance\n"
        "/recent [N] — Latest transactions (default 10)\n"
        "/spend [days] — Top merchants & spend (default 30d)\n"
        "/search <text> — Search transactions\n"
        "/sync — Sync SimpleFIN bank/card data now\n"
        "/emails [query] — Ask AI to scan/summarize emails\n"
        "/draft <acct> <to> | <subj> | <body> — Save a Gmail draft\n"
        "/send <acct> <to> | <subj> | <body> — Send email (asks YES to confirm)\n"
        "/digest — Run an on-demand email + finance digest\n"
        "/help — Show this help\n\n"
        "Or just text any question (e.g. 'did I get any receipts from Apple this week?')."
    )


def _format_stale_warning(stale_accounts: list[dict[str, Any]]) -> str:
    if not stale_accounts:
        return ""
    names = ", ".join(
        f"{a['name']} (last updated {a['balance_date']})" for a in stale_accounts
    )
    return (
        f"⚠️ Stale on SimpleFIN: {names}. "
        "Reconnect/refresh in SimpleFIN Bridge (beta-bridge.simplefin.org)."
    )


def format_balances(conn: sqlite3.Connection, *, today: date | None = None) -> str:
    accts = transactions.list_accounts(conn)
    if not accts:
        return "No synced accounts yet. Run `finance-ledger simplefin sync` first."
    stmt_by_acct = {
        r["account_id"]: r["statement_balance"]
        for r in conn.execute(
            "SELECT account_id, statement_balance FROM payment_reminders "
            "WHERE status = 'active' AND account_id != '' AND statement_balance IS NOT NULL"
        ).fetchall()
    }
    stale = simplefin.find_stale_accounts(
        conn,
        stale_after_days=load_config().stale_account_days,
        today=today,
    )
    stale_ids = {s["id"] for s in stale}

    lines = ["Account Balances:"]
    totals: dict[str, float] = {}
    for a in accts:
        cur = a["currency"]
        bal = a["balance"]
        if bal is not None:
            totals[cur] = totals.get(cur, 0.0) + float(bal)
        tag = f" [{a['owner_tag']}]" if a["owner_tag"] != "Personal" else ""
        stmt = stmt_by_acct.get(a["id"])
        stmt_str = f" (stmt {format_usd(stmt, cur)})" if stmt is not None else ""
        stale_str = f" [stale: {a['balance_date']}]" if a["id"] in stale_ids else ""
        lines.append(f"• {a['name']}{tag}: {format_usd(bal, cur)}{stmt_str}{stale_str}")
    if totals:
        net_parts = [format_usd(v, k) for k, v in sorted(totals.items())]
        lines.append(f"\nNet total: {', '.join(net_parts)}")
    warn = _format_stale_warning(stale)
    if warn:
        lines.append(f"\n{warn}")
    return "\n".join(lines)


def format_summary(conn: sqlite3.Connection, *, today: date | None = None) -> str:
    s = transactions.build_summary(conn, today=today)
    net_parts = [format_usd(v, k) for k, v in sorted(s["balances_by_currency"].items())] or ["$0.00"]
    lines = [
        "Finance Summary:",
        f"• Accounts: {s['account_count']} (Net: {', '.join(net_parts)})",
        f"• Last 30d spend: {format_usd(s['last_30d_debit_total'])} ({s['last_30d_transaction_count']} txns)",
        f"• Active subs: {s['active_subscription_count']} (~{format_usd(s['estimated_monthly_subs_usd'])}/mo, {format_usd(s['estimated_annual_subs_usd'])}/yr)",
    ]
    if s["last_simplefin_sync"]:
        lines.append(f"• Last bank sync: {s['last_simplefin_sync']['finished_at']}")
    warn = _format_stale_warning(s.get("stale_accounts") or [])
    if warn:
        lines.append(f"\n{warn}")
    return "\n".join(lines)


def format_subs(conn: sqlite3.Connection) -> str:
    rows = conn.execute(
        "SELECT * FROM subscriptions ORDER BY CASE status WHEN 'price_increased' THEN 0 "
        "WHEN 'active' THEN 1 WHEN 'trial' THEN 2 ELSE 3 END, expected_amount DESC"
    ).fetchall()
    if not rows:
        return "No subscriptions tracked yet."
    lines = ["Subscriptions:"]
    active_monthly = 0.0
    for r in rows:
        amt = format_usd(r["expected_amount"], r["currency"])
        status_badge = "" if r["status"] == "active" else f" [{r['status'].upper()}]"
        nxt = f" (next {r['next_expected_date']})" if r["next_expected_date"] and r["status"] == "active" else ""
        lines.append(f"• {r['display_name']}: {amt}/{r['cadence']}{status_badge}{nxt}")
        if r["status"] in ("active", "trial", "price_increased"):
            active_monthly += subscriptions.monthly_equivalent(float(r["expected_amount"]), r["cadence"])
    lines.append(f"\nActive total: ~{format_usd(active_monthly)}/mo ({format_usd(active_monthly * 12)}/yr)")
    return "\n".join(lines)


def format_recent(conn: sqlite3.Connection, limit: int = 10) -> str:
    n = max(1, min(int(limit), 30))
    rows = conn.execute(
        "SELECT txn_date, merchant, amount, currency, direction, account_source, pending "
        "FROM transactions ORDER BY txn_date DESC, id DESC LIMIT ?",
        (n,),
    ).fetchall()
    if not rows:
        return "No transactions recorded yet."
    lines = [f"Latest {len(rows)} transactions:"]
    for r in rows:
        signed = -float(r["amount"]) if r["direction"] == "debit" else float(r["amount"])
        pend = " [pending]" if r["pending"] else ""
        acct = f" ({r['account_source']})" if r["account_source"] else ""
        lines.append(f"• {r['txn_date']} | {r['merchant']}: {format_usd(signed, r['currency'])}{pend}{acct}")
    return "\n".join(lines)


def format_spend(conn: sqlite3.Connection, days: int = 30) -> str:
    d = max(1, min(int(days), 365))
    cutoff = (datetime.now(timezone.utc) - timedelta(days=d)).date().isoformat()
    tot = conn.execute(
        "SELECT COUNT(*) AS cnt, COALESCE(SUM(amount), 0) AS total "
        "FROM transactions WHERE direction = 'debit' AND txn_date >= ?",
        (cutoff,),
    ).fetchone()
    top = conn.execute(
        "SELECT merchant, COUNT(*) AS cnt, SUM(amount) AS total "
        "FROM transactions WHERE direction = 'debit' AND txn_date >= ? "
        "GROUP BY merchant_canonical ORDER BY total DESC LIMIT 10",
        (cutoff,),
    ).fetchall()
    lines = [f"Spend (last {d} days): {format_usd(tot['total'])} across {tot['cnt']} debits"]
    if top:
        lines.append("\nTop merchants:")
        for r in top:
            lines.append(f"• {r['merchant']}: {format_usd(r['total'])} ({r['cnt']}x)")
    return "\n".join(lines)


def format_upcoming(conn: sqlite3.Connection, days: int = 14) -> str:
    d = max(1, min(int(days), 90))
    items = reminders.list_upcoming_payments(conn, within_days=d, include_already_alerted=True)
    if not items:
        return f"No payments or subscriptions due in the next {d} days."
    return reminders.format_payment_reminder_message(items, within_days=d)


def handle_remind_command(conn: sqlite3.Connection, arg: str) -> str:
    """Parse ``/remind <name> <day|YYYY-MM-DD> [$amount]`` and save a payment reminder."""
    tokens = arg.strip().split()
    if len(tokens) < 2:
        return (
            "Usage:\n"
            "• /remind Rewards Card 15 (15th of every month)\n"
            "• /remind Rent 1 $2000\n"
            "• /remind Car Insurance 2027-01-15 $180"
        )

    amount: float | None = None
    if tokens[-1].startswith("$"):
        try:
            amount = float(tokens[-1][1:].replace(",", ""))
            tokens = tokens[:-1]
        except ValueError:
            return f"Could not parse amount '{tokens[-1]}'."

    if len(tokens) < 2:
        return "Provide both a name and a due day (1-31) or date (YYYY-MM-DD)."

    when_raw = tokens[-1].lower().rstrip("stndrdth")
    name = " ".join(tokens[:-1]).strip()
    if not name:
        return "Reminder name is empty."

    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", tokens[-1]):
            row = reminders.upsert_payment_reminder(
                conn,
                name=name,
                next_due_date=tokens[-1],
                cadence="once",
                expected_amount=amount,
                account_ref=name,
            )
        elif when_raw.isdigit():
            day = int(when_raw)
            row = reminders.upsert_payment_reminder(
                conn,
                name=name,
                due_day=day,
                cadence="monthly",
                expected_amount=amount,
                account_ref=name,
            )
        else:
            return f"Expected a day of month (1-31) or YYYY-MM-DD date, got '{tokens[-1]}'."
    except ValueError as exc:
        return f"Could not save reminder: {exc}"

    amt_str = f" (${row['expected_amount']:,.2f})" if row["expected_amount"] is not None else ""
    return (
        f"Saved reminder: {row['name']}{amt_str} — next due {row['next_due_date']} "
        f"({row['cadence']}). I'll text you 7 days before."
    )


def handle_statement_command(conn: sqlite3.Connection, arg: str) -> str:
    """Parse ``/statement <card> $<amount>`` and save the card's current statement balance."""
    tokens = arg.strip().split()
    if len(tokens) < 2:
        return "Usage: /statement Rewards Card $1250"
    amt_raw = tokens[-1].lstrip("$").replace(",", "")
    try:
        amount = float(amt_raw)
    except ValueError:
        return f"Could not parse statement balance '{tokens[-1]}'. Example: /statement Rewards Card $1250"
    name = " ".join(tokens[:-1]).strip()
    if not name:
        return "Provide a card name, e.g. /statement Rewards Card $1250"
    try:
        row = reminders.upsert_payment_reminder(
            conn,
            name=name,
            kind="credit_card",
            statement_balance=amount,
            account_ref=name,
        )
    except ValueError as exc:
        return f"Could not update statement balance: {exc}"
    return (
        f"Updated {row['name']}: statement balance ${row['statement_balance']:,.2f} "
        f"(due {row['next_due_date']})."
    )


def format_search(conn: sqlite3.Connection, query: str) -> str:
    q = query.strip()
    if not q:
        return "Usage: /search <merchant or keyword>"
    like = f"%{q.lower()}%"
    rows = conn.execute(
        "SELECT txn_date, merchant, amount, currency, direction, account_source "
        "FROM transactions "
        "WHERE lower(merchant) LIKE ? OR lower(raw_description) LIKE ? "
        "ORDER BY txn_date DESC, id DESC LIMIT 15",
        (like, like),
    ).fetchall()
    if not rows:
        return f"No transactions found matching '{q}'."
    total_debits = sum(float(r["amount"]) for r in rows if r["direction"] == "debit")
    lines = [f"Matches for '{q}' (showing {len(rows)}, debits {format_usd(total_debits)}):"]
    for r in rows:
        signed = -float(r["amount"]) if r["direction"] == "debit" else float(r["amount"])
        lines.append(f"• {r['txn_date']} | {r['merchant']}: {format_usd(signed, r['currency'])}")
    return "\n".join(lines)


def run_sync_command(
    conn: sqlite3.Connection,
    *,
    sf_store: simplefin.SecretStore | None = None,
    opener: Opener | None = None,
    today: date | None = None,
) -> str:
    cfg = load_config()
    status = transactions.get_simplefin_status(conn, store=sf_store, stale_after_days=cfg.stale_account_days, today=today)
    if not status["configured"]:
        return "SimpleFIN is not connected yet. Run `finance-ledger simplefin claim` on the host machine."
    if status["sync_runs_last_24h"] >= MAX_DAILY_SYNCS_SOFT_CAP:
        return (
            f"Sync paused to protect SimpleFIN's 24/day limit "
            f"({status['sync_runs_last_24h']} syncs in the last 24h)."
        )
    store = sf_store or simplefin.KeychainStore()
    access_url = store.get()
    assert access_url is not None
    started = now_iso()
    now_ts = int(time.time())
    payload = simplefin.fetch_accounts(
        access_url,
        start_date=now_ts - 14 * 86400,
        end_date=now_ts,
        pending=True,
        opener=opener,
    )
    res = simplefin.sync_payload_to_db(
        conn,
        payload,
        started_at=started,
        now_iso_fn=now_iso,
        canonical_merchant_fn=canonical_merchant,
        compute_txn_hash_fn=compute_txn_hash,
        stale_after_days=cfg.stale_account_days,
        today=today,
    )
    snaps = reminders.capture_close_date_statements(conn)
    lines = [
        f"Sync complete: {res['accounts_synced']} accounts, "
        f"{res['txns_added']} new, {res['txns_updated']} updated."
    ]
    if snaps:
        snap_desc = ", ".join(f"{s['card_name']} ${s['statement_balance']:,.2f}" for s in snaps)
        lines.append(f"Captured closing statement balances: {snap_desc}")
    warn = _format_stale_warning(res.get("stale_accounts") or [])
    if warn:
        lines.append(warn)
    if res["errors"]:
        lines.append(f"Warnings: {res['errors']}")
    return "\n".join(lines)
