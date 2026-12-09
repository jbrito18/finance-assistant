#!/usr/bin/env python3
"""Backwards-compatible entrypoint and public API facade for ``finance-ledger``."""

from __future__ import annotations

from finance.cli import build_parser, main
from finance.config import DEFAULT_DB, DEFAULT_ROOT
from finance.db import (
    SCHEMA,
    SCHEMA_VERSION,
    canonical_merchant,
    compute_txn_hash,
    connect,
    ensure_dirs,
    now_iso,
)
from finance.reminders import (
    capture_close_date_statements,
    format_payment_reminder_message,
    list_upcoming_payments,
    remove_payment_reminder,
    send_due_payment_reminders,
    upsert_payment_reminder,
)
from finance.subscriptions import (
    detect_recurring_charges,
    monthly_equivalent,
    upsert_subscription,
)
from finance.transactions import (
    add_transaction,
    build_summary,
    get_simplefin_status,
    get_watermark,
    list_accounts,
    set_watermark,
    tag_account,
)

__all__ = [
    "DEFAULT_DB",
    "DEFAULT_ROOT",
    "SCHEMA",
    "SCHEMA_VERSION",
    "add_transaction",
    "build_parser",
    "build_summary",
    "canonical_merchant",
    "capture_close_date_statements",
    "compute_txn_hash",
    "connect",
    "detect_recurring_charges",
    "ensure_dirs",
    "format_payment_reminder_message",
    "get_simplefin_status",
    "get_watermark",
    "list_accounts",
    "list_upcoming_payments",
    "main",
    "monthly_equivalent",
    "now_iso",
    "remove_payment_reminder",
    "send_due_payment_reminders",
    "set_watermark",
    "tag_account",
    "upsert_payment_reminder",
    "upsert_subscription",
]

if __name__ == "__main__":
    main()
