"""Email watermarks, transactions, accounts, SimpleFIN status, and ledger summary queries."""

from __future__ import annotations

import sqlite3
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any

from finance import simplefin
from finance.config import load_config
from finance.db import canonical_merchant, compute_txn_hash, now_iso
from finance.subscriptions import monthly_equivalent


def get_watermark(
    conn: sqlite3.Connection,
    account_email: str | None = None,
    default_lookback_hours: int = 14,
) -> list[dict[str, Any]]:
    fallback_epoch = int(time.time()) - default_lookback_hours * 3600
    if account_email:
        row = conn.execute(
            "SELECT account_email, alias, last_epoch, last_run_at, last_message_id "
            "FROM email_watermarks WHERE lower(account_email) = lower(?)",
            (account_email,),
        ).fetchone()
        if row:
            item = dict(row)
            item["gmail_query"] = f"after:{item['last_epoch']} -in:sent -in:drafts"
            return [item]
        return [
            {
                "account_email": account_email,
                "alias": "",
                "last_epoch": fallback_epoch,
                "last_run_at": None,
                "last_message_id": None,
                "gmail_query": f"after:{fallback_epoch} -in:sent -in:drafts",
            }
        ]
    rows = conn.execute(
        "SELECT account_email, alias, last_epoch, last_run_at, last_message_id FROM email_watermarks ORDER BY alias"
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["gmail_query"] = f"after:{item['last_epoch']} -in:sent -in:drafts"
        out.append(item)
    return out


def set_watermark(
    conn: sqlite3.Connection,
    account_email: str,
    alias: str,
    epoch: int | None = None,
    message_id: str | None = None,
) -> dict[str, Any]:
    ts = int(epoch if epoch is not None else time.time())
    run_at = now_iso()
    conn.execute(
        """
        INSERT INTO email_watermarks (account_email, alias, last_epoch, last_run_at, last_message_id)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(account_email) DO UPDATE SET
            alias = excluded.alias,
            last_epoch = excluded.last_epoch,
            last_run_at = excluded.last_run_at,
            last_message_id = COALESCE(excluded.last_message_id, email_watermarks.last_message_id)
        """,
        (account_email.strip().lower(), alias.strip().lower(), ts, run_at, message_id),
    )
    conn.commit()
    return get_watermark(conn, account_email)[0]


def add_transaction(
    conn: sqlite3.Connection,
    *,
    txn_date: str,
    merchant: str,
    amount: float,
    currency: str = "USD",
    direction: str = "debit",
    account_source: str = "",
    owner_tag: str = "Personal",
    source_type: str = "email",
    source_ref: str = "",
    raw_description: str = "",
    category: str = "Uncategorized",
) -> tuple[bool, int]:
    canon = canonical_merchant(merchant)
    txn_hash = compute_txn_hash(txn_date, canon, amount, currency, source_type, source_ref)
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO transactions (
            txn_hash, txn_date, merchant, merchant_canonical, amount, currency,
            direction, account_source, owner_tag, source_type, source_ref,
            raw_description, category, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            txn_hash,
            txn_date,
            merchant.strip(),
            canon,
            round(float(amount), 2),
            currency.upper(),
            direction,
            account_source,
            owner_tag,
            source_type,
            source_ref,
            raw_description,
            category,
            now_iso(),
        ),
    )
    conn.commit()
    if cur.rowcount == 0:
        existing = conn.execute("SELECT id FROM transactions WHERE txn_hash = ?", (txn_hash,)).fetchone()
        return False, int(existing["id"])
    return True, int(cur.lastrowid)


def list_accounts(conn: sqlite3.Connection, owner_tag: str | None = None) -> list[dict[str, Any]]:
    if owner_tag:
        rows = conn.execute(
            "SELECT * FROM accounts WHERE lower(owner_tag) = lower(?) ORDER BY owner_tag, org_name, name",
            (owner_tag,),
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM accounts ORDER BY owner_tag, org_name, name").fetchall()
    return [dict(r) for r in rows]


def tag_account(
    conn: sqlite3.Connection,
    account_ref: str,
    owner_tag: str,
    *,
    backfill_transactions: bool = True,
) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM accounts WHERE id = ? OR lower(name) = lower(?)",
        (account_ref, account_ref),
    ).fetchone()
    if row is None:
        matches = conn.execute(
            "SELECT * FROM accounts WHERE lower(name) LIKE ? OR lower(org_name || ' - ' || name) LIKE ?",
            (f"%{account_ref.lower()}%", f"%{account_ref.lower()}%"),
        ).fetchall()
        if len(matches) == 1:
            row = matches[0]
        elif len(matches) > 1:
            names = [f"{m['id']} ({m['org_name']} - {m['name']})" for m in matches]
            raise ValueError(f"Ambiguous account '{account_ref}'. Matches: {', '.join(names)}")
        else:
            raise ValueError(f"No account found matching '{account_ref}'.")

    conn.execute("UPDATE accounts SET owner_tag = ? WHERE id = ?", (owner_tag, row["id"]))
    updated_txns = 0
    if backfill_transactions:
        cur = conn.execute(
            "UPDATE transactions SET owner_tag = ? WHERE account_id = ?",
            (owner_tag, row["id"]),
        )
        updated_txns = cur.rowcount
    conn.commit()
    updated = dict(conn.execute("SELECT * FROM accounts WHERE id = ?", (row["id"],)).fetchone())
    updated["transactions_retagged"] = updated_txns
    return updated


def get_simplefin_status(
    conn: sqlite3.Connection,
    *,
    store: simplefin.SecretStore | None = None,
    stale_after_days: int | None = None,
    today: date | None = None,
) -> dict[str, Any]:
    secret_store = store or simplefin.KeychainStore()
    access_url = secret_store.get()
    configured = bool(access_url)
    host = None
    if access_url:
        try:
            base_url, _ = simplefin.parse_access_url(access_url)
            host = base_url
        except simplefin.SimpleFINError:
            host = None

    last_run = conn.execute(
        "SELECT * FROM sync_runs WHERE source = 'simplefin' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    day_ago = (datetime.now(timezone.utc) - timedelta(hours=24)).astimezone().isoformat(timespec="seconds")
    runs_24h = conn.execute(
        "SELECT COUNT(*) AS cnt FROM sync_runs WHERE source = 'simplefin' AND started_at >= ?",
        (day_ago,),
    ).fetchone()["cnt"]
    acct_count = conn.execute(
        "SELECT COUNT(*) AS cnt FROM accounts WHERE source = 'simplefin'"
    ).fetchone()["cnt"]

    threshold = stale_after_days if stale_after_days is not None else load_config().stale_account_days
    stale = simplefin.find_stale_accounts(conn, stale_after_days=threshold, today=today)

    return {
        "configured": configured,
        "endpoint": host,
        "account_count": int(acct_count),
        "sync_runs_last_24h": int(runs_24h),
        "last_sync": dict(last_run) if last_run else None,
        "stale_accounts": stale,
    }


def build_summary(conn: sqlite3.Connection, *, today: date | None = None) -> dict[str, Any]:
    subs = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM subscriptions WHERE status IN ('active', 'trial', 'price_increased') ORDER BY owner_tag, display_name"
        ).fetchall()
    ]
    by_owner: dict[str, float] = {}
    total_monthly = 0.0
    for s in subs:
        meq = monthly_equivalent(float(s["expected_amount"]), s["cadence"])
        total_monthly += meq
        by_owner[s["owner_tag"]] = round(by_owner.get(s["owner_tag"], 0.0) + meq, 2)
    recent_cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).date().isoformat()
    txn_row = conn.execute(
        "SELECT COUNT(*) AS cnt, COALESCE(SUM(CASE WHEN direction='debit' THEN amount ELSE 0 END), 0) AS spend "
        "FROM transactions WHERE txn_date >= ?",
        (recent_cutoff,),
    ).fetchone()
    accts = list_accounts(conn)
    balances_by_currency: dict[str, float] = {}
    for acct in accts:
        if acct["balance"] is not None:
            cur = acct["currency"]
            balances_by_currency[cur] = round(balances_by_currency.get(cur, 0.0) + float(acct["balance"]), 2)
    last_sf = conn.execute(
        "SELECT finished_at, accounts_synced, txns_added, txns_updated, errors_json "
        "FROM sync_runs WHERE source = 'simplefin' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    stale = simplefin.find_stale_accounts(
        conn,
        stale_after_days=load_config().stale_account_days,
        today=today,
    )
    return {
        "active_subscription_count": len(subs),
        "estimated_monthly_subs_usd": round(total_monthly, 2),
        "estimated_annual_subs_usd": round(total_monthly * 12.0, 2),
        "monthly_subs_by_owner": by_owner,
        "last_30d_transaction_count": int(txn_row["cnt"]),
        "last_30d_debit_total": round(float(txn_row["spend"]), 2),
        "account_count": len(accts),
        "balances_by_currency": balances_by_currency,
        "accounts": accts,
        "stale_accounts": stale,
        "last_simplefin_sync": dict(last_sf) if last_sf else None,
        "subscriptions": subs,
    }
