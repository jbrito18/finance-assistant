"""Command-line interface for ``finance-ledger``."""

from __future__ import annotations

import argparse
import getpass
import json
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from finance import reminders, simplefin, subscriptions, transactions
from finance.config import DEFAULT_DB, load_config
from finance.db import canonical_merchant, compute_txn_hash, connect, now_iso


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="finance-ledger", description="Local finance & email watermark ledger.")
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="Path to SQLite DB (default ~/Finance/finance.db)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="initialize database and statement folders")

    wm = sub.add_parser("watermark", help="read or update email scan watermarks")
    wm_sub = wm.add_subparsers(dest="wm_cmd", required=True)
    wm_get = wm_sub.add_parser("get", help="get Gmail after:<epoch> query for one or all accounts")
    wm_get.add_argument("--account", help="email address")
    wm_get.add_argument("--lookback-hours", type=int, default=14)

    wm_set = wm_sub.add_parser("set", help="update watermark for an account")
    wm_set.add_argument("--account", required=True, help="email address")
    wm_set.add_argument("--alias", required=True, help="account alias (personal, work, school)")
    wm_set.add_argument("--epoch", type=int, help="unix timestamp in seconds (defaults to now)")
    wm_set.add_argument("--message-id", help="most recent Gmail message id seen")

    txn = sub.add_parser("txn", help="log or query transactions")
    txn_sub = txn.add_subparsers(dest="txn_cmd", required=True)
    txn_add = txn_sub.add_parser("add", help="idempotently record a transaction")
    txn_add.add_argument("--date", required=True, help="YYYY-MM-DD")
    txn_add.add_argument("--merchant", required=True)
    txn_add.add_argument("--amount", type=float, required=True)
    txn_add.add_argument("--currency", default="USD")
    txn_add.add_argument("--direction", choices=("debit", "credit"), default="debit")
    txn_add.add_argument("--account-source", default="")
    txn_add.add_argument("--owner", default="Personal")
    txn_add.add_argument("--source-type", choices=("email", "statement", "bank_alert", "simplefin"), default="email")
    txn_add.add_argument("--source-ref", default="")
    txn_add.add_argument("--description", default="")
    txn_add.add_argument("--category", default="Uncategorized")

    txn_list = txn_sub.add_parser("list", help="list recent transactions")
    txn_list.add_argument("--days", type=int, default=30)
    txn_list.add_argument("--owner")
    txn_list.add_argument("--merchant")

    s = sub.add_parser("sub", help="track or list subscriptions")
    s_sub = s.add_subparsers(dest="sub_cmd", required=True)
    s_up = s_sub.add_parser("upsert", help="add or update a subscription")
    s_up.add_argument("--name", required=True)
    s_up.add_argument("--amount", type=float, required=True)
    s_up.add_argument("--cadence", choices=("weekly", "monthly", "quarterly", "annual"), default="monthly")
    s_up.add_argument("--owner", default="Personal")
    s_up.add_argument("--category", default="General")
    s_up.add_argument("--currency", default="USD")
    s_up.add_argument("--last-charge")
    s_up.add_argument("--next-date")
    s_up.add_argument("--payment-source", default="")
    s_up.add_argument("--email-account", default="")
    s_up.add_argument("--status", choices=("active", "trial", "price_increased", "cancelled", "stale"), default="active")
    s_up.add_argument("--notes", default="")

    s_list = s_sub.add_parser("list", help="list subscriptions")
    s_list.add_argument("--status")
    s_list.add_argument("--owner")

    s_det = s_sub.add_parser("detect", help="detect recurring subscriptions from transactions")
    s_det.add_argument("--days", type=int, default=180, help="lookback window in days (default 180)")
    s_det.add_argument("--apply", action="store_true", help="upsert detected recurring charges into subscriptions")

    sf = sub.add_parser("simplefin", help="connect and sync bank accounts via SimpleFIN Bridge")
    sf_sub = sf.add_subparsers(dest="sf_cmd", required=True)

    sf_claim = sf_sub.add_parser("claim", help="claim a one-time SimpleFIN Setup Token and save Access URL in Keychain")
    sf_claim.add_argument("--token-file", type=Path, help="read setup token from a file (keeps it out of shell history)")
    sf_claim.add_argument("--stdin", action="store_true", help="read setup token from stdin")
    sf_claim.add_argument("--no-verify", action="store_true", help="skip initial balances-only verification call")

    sf_sub.add_parser("status", help="check SimpleFIN Keychain connection and sync history")

    sf_sync = sf_sub.add_parser("sync", help="sync accounts, balances, and transactions from SimpleFIN")
    sf_sync.add_argument("--days", type=int, default=45, help="days of transaction history to fetch (default 45)")
    sf_sync.add_argument("--include-pending", action="store_true", help="include pending transactions")
    sf_sync.add_argument("--balances-only", action="store_true", help="fetch account balances without transactions")
    sf_sync.add_argument("--if-configured", action="store_true", help="exit cleanly if SimpleFIN is not connected yet")

    sf_sub.add_parser("disconnect", help="remove stored SimpleFIN Access URL from macOS Keychain")

    acct = sub.add_parser("account", help="list or tag synced financial accounts")
    acct_sub = acct.add_subparsers(dest="acct_cmd", required=True)
    acct_list = acct_sub.add_parser("list", help="list synced accounts and balances")
    acct_list.add_argument("--owner")

    acct_tag = acct_sub.add_parser("tag", help="set owner_tag (Personal/Work/School) for an account")
    acct_tag.add_argument("account", help="account id or name substring")
    acct_tag.add_argument("--owner", required=True, choices=("Personal", "Work", "School"))
    acct_tag.add_argument("--no-backfill", action="store_true", help="do not re-tag existing transactions for this account")

    sub.add_parser("summary", help="JSON summary of subscriptions, accounts, and 30-day spend")

    rem = sub.add_parser("reminder", help="manage payment due-date reminders (7-day advance alerts)")
    rem_sub = rem.add_subparsers(dest="rem_cmd", required=True)

    rem_add = rem_sub.add_parser("add", help="add or update a payment date reminder")
    rem_add.add_argument("--name", required=True, help="bill or card name (e.g. 'Rewards Card', 'Rent')")
    rem_add.add_argument("--due-date", help="exact due date YYYY-MM-DD")
    rem_add.add_argument("--due-day", type=int, help="monthly day of month (1-31)")
    rem_add.add_argument("--cadence", choices=("once", "weekly", "monthly", "quarterly", "annual"), default="monthly")
    rem_add.add_argument("--kind", choices=("credit_card", "bill", "loan", "other"), default="bill")
    rem_add.add_argument("--amount", type=float, help="optional expected amount")
    rem_add.add_argument("--close-day", type=int, help="statement close day of month (1-31) for auto statement-balance snapshotting")
    rem_add.add_argument("--statement-balance", type=float, help="exact statement balance owed for current cycle")
    rem_add.add_argument("--statement-date", help="statement close date YYYY-MM-DD for --statement-balance")
    rem_add.add_argument("--currency", default="USD")
    rem_add.add_argument("--account", default="", help="optional synced account id or name to show live balance")
    rem_add.add_argument("--owner", default="Personal", choices=("Personal", "Work", "School"))
    rem_add.add_argument("--status", choices=("active", "paused", "paid"), default="active")
    rem_add.add_argument("--notes", default="")

    rem_list = rem_sub.add_parser("list", help="list upcoming payments & reminders")
    rem_list.add_argument("--days", type=int, default=30, help="lookahead window in days (default 30)")

    rem_rm = rem_sub.add_parser("remove", help="delete a payment reminder by name or id")
    rem_rm.add_argument("ref", help="reminder name or numeric id")

    rem_chk = rem_sub.add_parser("check", help="check payments due within N days and optionally send Telegram reminders")
    rem_chk.add_argument("--days", type=int, default=7, help="days before due date to remind (default 7)")
    rem_chk.add_argument("--send", action="store_true", help="send unsent reminders to Telegram and mark them sent")

    rem_sub.add_parser("snapshot", help="snapshot statement balances for any credit cards on their close day")

    notif = sub.add_parser("notify", help="send a notification via Telegram (with optional iMessage fallback)")
    notif.add_argument("message", nargs="*", help="message text (reads from stdin if omitted)")
    notif.add_argument(
        "--fallback-imessage",
        action="store_true",
        help="fall back to configured imessage_fallback_script if Telegram is not paired yet",
    )

    return parser


def _print_json(data: Any, *, err: bool = False) -> None:
    print(json.dumps(data, indent=2), file=sys.stderr if err else sys.stdout)


def _handle_simplefin_cmd(conn: Any, args: argparse.Namespace) -> None:
    store = simplefin.KeychainStore()
    cfg = load_config()
    if args.sf_cmd == "claim":
        if args.token_file:
            token = args.token_file.read_text(encoding="utf-8").strip()
        elif args.stdin:
            token = sys.stdin.read().strip()
        else:
            token = getpass.getpass("Paste SimpleFIN Setup Token (hidden): ").strip()
        try:
            access_url = simplefin.claim_setup_token(token)
            store.set(access_url)
            base_url, _ = simplefin.parse_access_url(access_url)
            result: dict[str, Any] = {
                "ok": True,
                "saved_to_keychain": True,
                "endpoint": base_url,
            }
            if not args.no_verify:
                started = now_iso()
                payload = simplefin.fetch_accounts(access_url, balances_only=True)
                sync_res = simplefin.sync_payload_to_db(
                    conn,
                    payload,
                    started_at=started,
                    now_iso_fn=now_iso,
                    canonical_merchant_fn=canonical_merchant,
                    compute_txn_hash_fn=compute_txn_hash,
                    stale_after_days=cfg.stale_account_days,
                )
                result["accounts_found"] = sync_res["accounts_synced"]
                result["accounts"] = sync_res["accounts"]
                result["stale_accounts"] = sync_res["stale_accounts"]
                result["errors"] = sync_res["errors"]
            _print_json(result)
        except simplefin.SimpleFINError as exc:
            _print_json({"ok": False, "error": str(exc)}, err=True)
            sys.exit(1)
    elif args.sf_cmd == "status":
        try:
            _print_json(transactions.get_simplefin_status(conn, store=store, stale_after_days=cfg.stale_account_days))
        except simplefin.SimpleFINError as exc:
            _print_json({"ok": False, "error": str(exc)}, err=True)
            sys.exit(1)
    elif args.sf_cmd == "sync":
        try:
            access_url = store.get()
            if not access_url:
                if args.if_configured:
                    _print_json({"ok": True, "skipped": True, "reason": "SimpleFIN not configured"})
                    return
                raise simplefin.SimpleFINError(
                    "SimpleFIN is not configured. Run `finance-ledger simplefin claim` with a Setup Token first."
                )
            started = now_iso()
            now_ts = int(time.time())
            start_ts = None if args.balances_only else (now_ts - max(1, args.days) * 86400)
            payload = simplefin.fetch_accounts(
                access_url,
                start_date=start_ts,
                end_date=None if args.balances_only else now_ts,
                pending=args.include_pending,
                balances_only=args.balances_only,
            )
            res = simplefin.sync_payload_to_db(
                conn,
                payload,
                started_at=started,
                now_iso_fn=now_iso,
                canonical_merchant_fn=canonical_merchant,
                compute_txn_hash_fn=compute_txn_hash,
                stale_after_days=cfg.stale_account_days,
            )
            snaps = reminders.capture_close_date_statements(conn)
            if snaps:
                res["statement_snapshots_captured"] = snaps
            _print_json(res)
        except simplefin.SimpleFINError as exc:
            _print_json({"ok": False, "error": str(exc)}, err=True)
            sys.exit(1)
    elif args.sf_cmd == "disconnect":
        store.delete()
        _print_json({"ok": True, "disconnected": True})


def _handle_notify_cmd(args: argparse.Namespace) -> None:
    from finance.telegram import client as tg_client

    text = " ".join(args.message).strip() if args.message else sys.stdin.read().strip()
    if not text:
        _print_json({"ok": False, "error": "Message text is empty."}, err=True)
        sys.exit(1)

    tg_store = tg_client.KeychainStore()
    tok = tg_store.get(tg_client.KEYCHAIN_BOT_TOKEN_ACCOUNT)
    cid = tg_store.get(tg_client.KEYCHAIN_CHAT_ID_ACCOUNT)
    if tok and cid:
        try:
            sent = tg_client.send_message(tok, cid, text)
            _print_json(
                {
                    "ok": True,
                    "channel": "telegram",
                    "chunks_sent": len(sent),
                    "message_ids": [m.get("message_id") for m in sent],
                }
            )
        except tg_client.TelegramError as exc:
            _print_json({"ok": False, "error": str(exc)}, err=True)
            sys.exit(1)
    elif args.fallback_imessage:
        script = load_config().imessage_fallback_script
        if not script or not script.exists():
            _print_json(
                {
                    "ok": False,
                    "channel": "imessage",
                    "error": "No imessage_fallback_script configured (set FINANCE_IMESSAGE_SCRIPT or config.json).",
                },
                err=True,
            )
            sys.exit(1)
        proc = subprocess.run([str(script), text], capture_output=True, text=True)
        if proc.returncode != 0:
            _print_json({"ok": False, "channel": "imessage", "error": proc.stderr.strip()}, err=True)
            sys.exit(1)
        _print_json({"ok": True, "channel": "imessage"})
    else:
        _print_json(
            {"ok": False, "error": "Telegram is not configured/paired yet. Run `finance-telegram setup` and `pair`."},
            err=True,
        )
        sys.exit(1)


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    conn = connect(args.db)
    try:
        if args.cmd == "init":
            _print_json({"ok": True, "db": str(args.db)})
        elif args.cmd == "watermark":
            if args.wm_cmd == "get":
                _print_json(transactions.get_watermark(conn, args.account, args.lookback_hours))
            elif args.wm_cmd == "set":
                _print_json(transactions.set_watermark(conn, args.account, args.alias, args.epoch, args.message_id))
        elif args.cmd == "txn":
            if args.txn_cmd == "add":
                created, row_id = transactions.add_transaction(
                    conn,
                    txn_date=args.date,
                    merchant=args.merchant,
                    amount=args.amount,
                    currency=args.currency,
                    direction=args.direction,
                    account_source=args.account_source,
                    owner_tag=args.owner,
                    source_type=args.source_type,
                    source_ref=args.source_ref,
                    raw_description=args.description,
                    category=args.category,
                )
                _print_json({"created": created, "id": row_id})
            elif args.txn_cmd == "list":
                cutoff = (datetime.now(timezone.utc) - timedelta(days=args.days)).date().isoformat()
                clauses = ["txn_date >= ?"]
                params: list[Any] = [cutoff]
                if args.owner:
                    clauses.append("lower(owner_tag) = lower(?)")
                    params.append(args.owner)
                if args.merchant:
                    clauses.append("merchant_canonical LIKE ?")
                    params.append(f"%{canonical_merchant(args.merchant)}%")
                rows = conn.execute(
                    f"SELECT * FROM transactions WHERE {' AND '.join(clauses)} ORDER BY txn_date DESC, id DESC",
                    params,
                ).fetchall()
                _print_json([dict(r) for r in rows])
        elif args.cmd == "sub":
            if args.sub_cmd == "upsert":
                row = subscriptions.upsert_subscription(
                    conn,
                    display_name=args.name,
                    expected_amount=args.amount,
                    cadence=args.cadence,
                    owner_tag=args.owner,
                    category=args.category,
                    currency=args.currency,
                    last_charge_date=args.last_charge,
                    next_expected_date=args.next_date,
                    payment_source=args.payment_source,
                    email_account=args.email_account,
                    status=args.status,
                    notes=args.notes,
                )
                _print_json(row)
            elif args.sub_cmd == "list":
                clauses = ["1=1"]
                params = []
                if args.status:
                    clauses.append("status = ?")
                    params.append(args.status)
                if args.owner:
                    clauses.append("lower(owner_tag) = lower(?)")
                    params.append(args.owner)
                rows = conn.execute(
                    f"SELECT * FROM subscriptions WHERE {' AND '.join(clauses)} ORDER BY owner_tag, display_name",
                    params,
                ).fetchall()
                _print_json([dict(r) for r in rows])
            elif args.sub_cmd == "detect":
                detected = subscriptions.detect_recurring_charges(conn, lookback_days=args.days, apply=args.apply)
                _print_json({"detected_count": len(detected), "applied": args.apply, "candidates": detected})
        elif args.cmd == "simplefin":
            _handle_simplefin_cmd(conn, args)
        elif args.cmd == "account":
            if args.acct_cmd == "list":
                _print_json(transactions.list_accounts(conn, args.owner))
            elif args.acct_cmd == "tag":
                try:
                    updated = transactions.tag_account(
                        conn,
                        args.account,
                        args.owner,
                        backfill_transactions=not args.no_backfill,
                    )
                    _print_json(updated)
                except ValueError as exc:
                    _print_json({"ok": False, "error": str(exc)}, err=True)
                    sys.exit(1)
        elif args.cmd == "summary":
            _print_json(transactions.build_summary(conn))
        elif args.cmd == "reminder":
            if args.rem_cmd == "add":
                try:
                    row = reminders.upsert_payment_reminder(
                        conn,
                        name=args.name,
                        next_due_date=args.due_date,
                        due_day=args.due_day,
                        cadence=args.cadence,
                        kind=args.kind,
                        expected_amount=args.amount,
                        currency=args.currency,
                        account_ref=args.account,
                        owner_tag=args.owner,
                        status=args.status,
                        notes=args.notes,
                        close_day=args.close_day,
                        statement_balance=args.statement_balance,
                        statement_date=args.statement_date,
                    )
                    _print_json(row)
                except ValueError as exc:
                    _print_json({"ok": False, "error": str(exc)}, err=True)
                    sys.exit(1)
            elif args.rem_cmd == "list":
                _print_json(reminders.list_upcoming_payments(conn, within_days=args.days, include_already_alerted=True))
            elif args.rem_cmd == "remove":
                _print_json({"ok": True, "deleted": reminders.remove_payment_reminder(conn, args.ref)})
            elif args.rem_cmd == "check":
                try:
                    reminders.capture_close_date_statements(conn)
                    _print_json(reminders.send_due_payment_reminders(conn, within_days=args.days, send=args.send))
                except Exception as exc:
                    _print_json({"ok": False, "error": str(exc)}, err=True)
                    sys.exit(1)
            elif args.rem_cmd == "snapshot":
                _print_json({"ok": True, "captured": reminders.capture_close_date_statements(conn)})
        elif args.cmd == "notify":
            _handle_notify_cmd(args)
    finally:
        conn.close()
