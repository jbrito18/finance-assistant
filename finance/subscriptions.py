"""Subscription tracking, price-hike detection, and recurring charge discovery."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from finance.db import canonical_merchant, now_iso


def upsert_subscription(
    conn: sqlite3.Connection,
    *,
    display_name: str,
    expected_amount: float,
    cadence: str = "monthly",
    owner_tag: str = "Personal",
    category: str = "General",
    currency: str = "USD",
    last_charge_date: str | None = None,
    next_expected_date: str | None = None,
    payment_source: str = "",
    email_account: str = "",
    status: str = "active",
    notes: str = "",
) -> dict[str, Any]:
    canon = canonical_merchant(display_name)
    prev = conn.execute(
        "SELECT expected_amount, status FROM subscriptions WHERE merchant_canonical = ?", (canon,)
    ).fetchone()
    price_changed = False
    previous_amount = None
    if prev and abs(float(prev["expected_amount"]) - round(float(expected_amount), 2)) >= 0.01:
        price_changed = True
        previous_amount = float(prev["expected_amount"])
        if status == "active" and round(float(expected_amount), 2) > previous_amount:
            status = "price_increased"

    conn.execute(
        """
        INSERT INTO subscriptions (
            merchant_canonical, display_name, owner_tag, category, cadence,
            expected_amount, currency, last_charge_date, next_expected_date,
            payment_source, email_account, status, notes, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(merchant_canonical) DO UPDATE SET
            display_name = excluded.display_name,
            owner_tag = excluded.owner_tag,
            category = CASE WHEN excluded.category != 'General' THEN excluded.category ELSE subscriptions.category END,
            cadence = excluded.cadence,
            expected_amount = excluded.expected_amount,
            currency = excluded.currency,
            last_charge_date = COALESCE(excluded.last_charge_date, subscriptions.last_charge_date),
            next_expected_date = COALESCE(excluded.next_expected_date, subscriptions.next_expected_date),
            payment_source = CASE WHEN excluded.payment_source != '' THEN excluded.payment_source ELSE subscriptions.payment_source END,
            email_account = CASE WHEN excluded.email_account != '' THEN excluded.email_account ELSE subscriptions.email_account END,
            status = excluded.status,
            notes = CASE WHEN excluded.notes != '' THEN excluded.notes ELSE subscriptions.notes END,
            updated_at = excluded.updated_at
        """,
        (
            canon,
            display_name.strip(),
            owner_tag,
            category,
            cadence,
            round(float(expected_amount), 2),
            currency.upper(),
            last_charge_date,
            next_expected_date,
            payment_source,
            email_account,
            status,
            notes,
            now_iso(),
        ),
    )
    conn.commit()
    row = dict(conn.execute("SELECT * FROM subscriptions WHERE merchant_canonical = ?", (canon,)).fetchone())
    row["price_changed"] = price_changed
    row["previous_amount"] = previous_amount
    return row


def monthly_equivalent(amount: float, cadence: str) -> float:
    c = cadence.lower()
    if c in ("annual", "yearly"):
        return amount / 12.0
    if c == "quarterly":
        return amount / 3.0
    if c == "weekly":
        return amount * 52.0 / 12.0
    return amount


def _classify_cadence(median_gap_days: float) -> tuple[str, int] | None:
    if 6 <= median_gap_days <= 8:
        return "weekly", 7
    if 25 <= median_gap_days <= 35:
        return "monthly", 30
    if 85 <= median_gap_days <= 96:
        return "quarterly", 90
    if 355 <= median_gap_days <= 375:
        return "annual", 365
    return None


def detect_recurring_charges(
    conn: sqlite3.Connection,
    *,
    lookback_days: int = 180,
    apply: bool = False,
) -> list[dict[str, Any]]:
    """Detect recurring debit charges from ledger transactions (optionally upserting into subscriptions)."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=lookback_days)).date().isoformat()
    rows = conn.execute(
        """
        SELECT txn_date, merchant, merchant_canonical, amount, currency, account_source, owner_tag
        FROM transactions
        WHERE direction = 'debit' AND pending = 0 AND txn_date >= ?
        ORDER BY merchant_canonical, txn_date ASC
        """,
        (cutoff,),
    ).fetchall()

    grouped: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        grouped.setdefault(row["merchant_canonical"], []).append(row)

    candidates: list[dict[str, Any]] = []
    for canon, items in grouped.items():
        if len(items) < 2:
            continue
        by_date: dict[str, sqlite3.Row] = {}
        for item in items:
            by_date[item["txn_date"]] = item
        ordered_dates = sorted(by_date.keys())
        if len(ordered_dates) < 2:
            continue

        parsed_dates = [datetime.strptime(d, "%Y-%m-%d").date() for d in ordered_dates]
        gaps = [(parsed_dates[i] - parsed_dates[i - 1]).days for i in range(1, len(parsed_dates))]
        sorted_gaps = sorted(gaps)
        mid = len(sorted_gaps) // 2
        median_gap = (
            float(sorted_gaps[mid])
            if len(sorted_gaps) % 2 == 1
            else (sorted_gaps[mid - 1] + sorted_gaps[mid]) / 2.0
        )

        cadence_info = _classify_cadence(median_gap)
        if cadence_info is None:
            continue
        cadence, step_days = cadence_info

        amounts = [float(by_date[d]["amount"]) for d in ordered_dates]
        latest = by_date[ordered_dates[-1]]
        latest_amt = amounts[-1]
        prev_amt = amounts[-2]
        min_amt, max_amt = min(amounts), max(amounts)
        if min_amt > 0 and (max_amt - min_amt) > max(5.0, min_amt * 0.35):
            continue

        next_expected = (parsed_dates[-1] + timedelta(days=step_days)).isoformat()
        candidate: dict[str, Any] = {
            "merchant_canonical": canon,
            "display_name": latest["merchant"],
            "owner_tag": latest["owner_tag"],
            "cadence": cadence,
            "latest_amount": round(latest_amt, 2),
            "previous_amount": round(prev_amt, 2),
            "price_changed": abs(latest_amt - prev_amt) >= 0.01,
            "currency": latest["currency"],
            "occurrences": len(ordered_dates),
            "median_gap_days": median_gap,
            "last_charge_date": ordered_dates[-1],
            "next_expected_date": next_expected,
            "payment_source": latest["account_source"],
        }
        if apply:
            upserted = upsert_subscription(
                conn,
                display_name=candidate["display_name"],
                expected_amount=candidate["latest_amount"],
                cadence=cadence,
                owner_tag=candidate["owner_tag"],
                currency=candidate["currency"],
                last_charge_date=candidate["last_charge_date"],
                next_expected_date=candidate["next_expected_date"],
                payment_source=candidate["payment_source"],
                notes=f"Auto-detected from {len(ordered_dates)} transactions",
            )
            candidate["subscription_id"] = upserted["id"]
            candidate["status"] = upserted["status"]
        candidates.append(candidate)

    return sorted(candidates, key=lambda c: (-c["latest_amount"], c["display_name"].lower()))
