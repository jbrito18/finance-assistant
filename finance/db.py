"""SQLite database schema, connection management, and schema migrations."""

from __future__ import annotations

import hashlib
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from finance.config import DEFAULT_DB

SCHEMA_VERSION = 2

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;

CREATE TABLE IF NOT EXISTS email_watermarks (
    account_email TEXT PRIMARY KEY,
    alias TEXT NOT NULL,
    last_epoch INTEGER NOT NULL,
    last_run_at TEXT NOT NULL,
    last_message_id TEXT
);

CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    txn_hash TEXT NOT NULL UNIQUE,
    txn_date TEXT NOT NULL,
    merchant TEXT NOT NULL,
    merchant_canonical TEXT NOT NULL,
    amount REAL NOT NULL,
    currency TEXT NOT NULL DEFAULT 'USD',
    direction TEXT NOT NULL DEFAULT 'debit',
    account_source TEXT NOT NULL DEFAULT '',
    owner_tag TEXT NOT NULL DEFAULT 'Personal',
    source_type TEXT NOT NULL DEFAULT 'email',
    source_ref TEXT NOT NULL DEFAULT '',
    raw_description TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT 'Uncategorized',
    created_at TEXT NOT NULL,
    pending INTEGER NOT NULL DEFAULT 0,
    account_id TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_txn_date ON transactions(txn_date DESC);
CREATE INDEX IF NOT EXISTS idx_txn_merchant ON transactions(merchant_canonical);
CREATE INDEX IF NOT EXISTS idx_txn_source_ref ON transactions(source_type, source_ref);

CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL DEFAULT 'simplefin',
    org_name TEXT NOT NULL DEFAULT '',
    org_domain TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL,
    currency TEXT NOT NULL DEFAULT 'USD',
    balance REAL,
    available_balance REAL,
    balance_date TEXT,
    owner_tag TEXT NOT NULL DEFAULT 'Personal',
    last_synced_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL,
    accounts_synced INTEGER NOT NULL DEFAULT 0,
    txns_added INTEGER NOT NULL DEFAULT 0,
    txns_updated INTEGER NOT NULL DEFAULT 0,
    errors_json TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS subscriptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    merchant_canonical TEXT NOT NULL UNIQUE,
    display_name TEXT NOT NULL,
    owner_tag TEXT NOT NULL DEFAULT 'Personal',
    category TEXT NOT NULL DEFAULT 'General',
    cadence TEXT NOT NULL DEFAULT 'monthly',
    expected_amount REAL NOT NULL,
    currency TEXT NOT NULL DEFAULT 'USD',
    last_charge_date TEXT,
    next_expected_date TEXT,
    payment_source TEXT NOT NULL DEFAULT '',
    email_account TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'active',
    notes TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS statement_imports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    file_sha256 TEXT NOT NULL UNIQUE,
    filename TEXT NOT NULL,
    account_label TEXT NOT NULL DEFAULT '',
    row_count INTEGER NOT NULL DEFAULT 0,
    imported_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS alerts_sent (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    alert_key TEXT NOT NULL UNIQUE,
    channel TEXT NOT NULL,
    sent_at TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS payment_reminders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL DEFAULT 'bill',
    due_day INTEGER,
    next_due_date TEXT NOT NULL,
    cadence TEXT NOT NULL DEFAULT 'monthly',
    expected_amount REAL,
    currency TEXT NOT NULL DEFAULT 'USD',
    account_id TEXT NOT NULL DEFAULT '',
    owner_tag TEXT NOT NULL DEFAULT 'Personal',
    status TEXT NOT NULL DEFAULT 'active',
    notes TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    close_day INTEGER,
    statement_balance REAL,
    statement_date TEXT
);

CREATE TABLE IF NOT EXISTS statement_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL,
    card_name TEXT NOT NULL,
    statement_date TEXT NOT NULL,
    statement_balance REAL NOT NULL,
    source TEXT NOT NULL DEFAULT 'auto_close',
    captured_at TEXT NOT NULL,
    UNIQUE(account_id, statement_date)
);
"""


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def canonical_merchant(name: str) -> str:
    cleaned = " ".join(name.strip().lower().split())
    return cleaned or "unknown"


def compute_txn_hash(
    txn_date: str,
    merchant_canonical: str,
    amount: float,
    currency: str,
    source_type: str,
    source_ref: str,
) -> str:
    """Stable SHA-256 idempotency hash for a ledger transaction."""
    payload = f"{txn_date}|{merchant_canonical}|{amount:.2f}|{currency.upper()}|{source_type}|{source_ref}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def ensure_dirs(db_path: Path) -> None:
    root = db_path.parent
    for directory in (root, root / "statements" / "inbox", root / "statements" / "processed"):
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory, 0o700)


def _migrate_schema(conn: sqlite3.Connection) -> None:
    cols = {row["name"] for row in conn.execute("PRAGMA table_info(transactions)").fetchall()}
    if "pending" not in cols:
        conn.execute("ALTER TABLE transactions ADD COLUMN pending INTEGER NOT NULL DEFAULT 0")
    if "account_id" not in cols:
        conn.execute("ALTER TABLE transactions ADD COLUMN account_id TEXT NOT NULL DEFAULT ''")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_txn_source_ref ON transactions(source_type, source_ref)")

    rem_cols = {row["name"] for row in conn.execute("PRAGMA table_info(payment_reminders)").fetchall()}
    if "close_day" not in rem_cols:
        conn.execute("ALTER TABLE payment_reminders ADD COLUMN close_day INTEGER")
    if "statement_balance" not in rem_cols:
        conn.execute("ALTER TABLE payment_reminders ADD COLUMN statement_balance REAL")
    if "statement_date" not in rem_cols:
        conn.execute("ALTER TABLE payment_reminders ADD COLUMN statement_date TEXT")

    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.commit()


def connect(db_path: Path = DEFAULT_DB) -> sqlite3.Connection:
    ensure_dirs(db_path)
    existed = db_path.exists()
    conn = sqlite3.connect(str(db_path), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    _migrate_schema(conn)
    if not existed or (db_path.stat().st_mode & 0o777) != 0o600:
        os.chmod(db_path, 0o600)
    return conn
