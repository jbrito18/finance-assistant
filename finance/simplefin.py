"""SimpleFIN Bridge client, macOS Keychain storage, SQLite sync, and staleness detection."""

from __future__ import annotations

import base64
import json
import re
import sqlite3
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone
from typing import Any, Callable

from finance.config import DEFAULT_STALE_ACCOUNT_DAYS
from finance.keychain import SingleAccountKeychainStore, SingleSecretStore

KEYCHAIN_SERVICE = "finance-ledger-simplefin"
KEYCHAIN_ACCOUNT = "access-url"

# Maximum days per SimpleFIN /accounts request (SimpleFIN v2 recommends <= 45 days).
MAX_WINDOW_DAYS = 45
MAX_WINDOWS_PER_SYNC = 6  # Protects against exhausting SimpleFIN's 24 req/day quota.

_SAFE_ACCESS_URL = re.compile(r"^https://[A-Za-z0-9._:@+/=~%&?-]+$")

SecretStore = SingleSecretStore
Opener = Callable[[urllib.request.Request, int], Any]


class SimpleFINError(Exception):
    """Raised when SimpleFIN token claiming, Keychain access, or syncing fails."""


def validate_access_url(access_url: str) -> str:
    """Validate a SimpleFIN Access URL and return its stripped value."""
    url = access_url.strip()
    if not _SAFE_ACCESS_URL.match(url):
        raise SimpleFINError(
            "Invalid SimpleFIN Access URL format (must be an https:// URL without spaces or quotes)."
        )
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or not parsed.username or parsed.password is None:
        raise SimpleFINError("SimpleFIN Access URL must include https://, credentials, and a hostname.")
    return url


class KeychainStore(SingleAccountKeychainStore):
    """Stores the SimpleFIN Access URL in the macOS login Keychain."""

    def __init__(self, service: str = KEYCHAIN_SERVICE, account: str = KEYCHAIN_ACCOUNT) -> None:
        super().__init__(
            service,
            account,
            error_cls=SimpleFINError,
            validator=validate_access_url,
        )


def decode_setup_token(setup_token: str) -> str:
    """Decode a Base64 SimpleFIN Setup Token into its one-time HTTPS claim URL."""
    cleaned = "".join(setup_token.split())
    if not cleaned:
        raise SimpleFINError("Setup token is empty.")
    padding = (-len(cleaned)) % 4
    try:
        raw = base64.b64decode(cleaned + ("=" * padding), validate=True)
        claim_url = raw.decode("utf-8").strip()
    except Exception as exc:
        raise SimpleFINError("Setup token is not valid Base64.") from exc

    parsed = urllib.parse.urlsplit(claim_url)
    if parsed.scheme != "https" or not parsed.hostname:
        raise SimpleFINError("Decoded setup token is not a valid https:// claim URL.")
    return claim_url


def parse_access_url(access_url: str) -> tuple[str, str]:
    """Split a SimpleFIN Access URL into (credential-free base_url, Basic Auth header value)."""
    url = validate_access_url(access_url)
    parsed = urllib.parse.urlsplit(url)
    username = urllib.parse.unquote(parsed.username or "")
    password = urllib.parse.unquote(parsed.password or "")
    basic_token = base64.b64encode(f"{username}:{password}".encode("utf-8")).decode("ascii")

    host = parsed.hostname or ""
    if ":" in host:  # IPv6 literal
        host = f"[{host}]"
    netloc = f"{host}:{parsed.port}" if parsed.port else host
    path = parsed.path.rstrip("/")
    base_url = urllib.parse.urlunsplit((parsed.scheme, netloc, path, "", ""))
    return base_url, f"Basic {basic_token}"


def _default_open(req: urllib.request.Request, timeout: int) -> Any:
    return urllib.request.urlopen(req, timeout=timeout)


def claim_setup_token(
    setup_token: str,
    *,
    opener: Opener | None = None,
    timeout: int = 30,
) -> str:
    """Exchange a one-time SimpleFIN Setup Token for a permanent Access URL."""
    claim_url = decode_setup_token(setup_token)
    req = urllib.request.Request(
        claim_url,
        data=b"",
        method="POST",
        headers={
            "Content-Length": "0",
            "User-Agent": "finance-ledger/2.0",
        },
    )
    open_fn = opener or _default_open
    try:
        with open_fn(req, timeout) as resp:
            body = resp.read().decode("utf-8").strip()
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        if code == 403:
            raise SimpleFINError(
                "SimpleFIN rejected the setup token (HTTP 403). Setup tokens are one-time use — "
                "generate a new Setup Token in SimpleFIN Bridge and try again."
            ) from exc
        raise SimpleFINError(f"SimpleFIN claim request failed with HTTP {code}.") from exc
    except urllib.error.URLError as exc:
        raise SimpleFINError(f"Could not reach SimpleFIN Bridge: {exc.reason}") from exc

    return validate_access_url(body)


def _extract_errors(payload: dict[str, Any]) -> list[Any]:
    out: list[Any] = []
    seen: set[str] = set()
    for key in ("errors", "errlist"):
        items = payload.get(key)
        if isinstance(items, list):
            for item in items:
                marker = json.dumps(item, sort_keys=True) if isinstance(item, (dict, list)) else str(item)
                if marker not in seen:
                    seen.add(marker)
                    out.append(item)
    return out


def _fetch_single_window(
    base_url: str,
    auth_header: str,
    *,
    start_date: int | None,
    end_date: int | None,
    pending: bool,
    balances_only: bool,
    account_ids: list[str] | None,
    version: int,
    opener: Opener,
    timeout: int,
) -> dict[str, Any]:
    params: list[tuple[str, str]] = [("version", str(version))]
    if start_date is not None:
        params.append(("start-date", str(int(start_date))))
    if end_date is not None:
        params.append(("end-date", str(int(end_date))))
    if pending:
        params.append(("pending", "1"))
    if balances_only:
        params.append(("balances-only", "1"))
    if account_ids:
        for acct_id in account_ids:
            params.append(("account", acct_id))

    query = urllib.parse.urlencode(params)
    url = f"{base_url}/accounts?{query}"
    req = urllib.request.Request(
        url,
        method="GET",
        headers={
            "Authorization": auth_header,
            "Accept": "application/json",
            "User-Agent": "finance-ledger/2.0",
        },
    )
    try:
        with opener(req, timeout) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        if code == 403:
            raise SimpleFINError(
                "SimpleFIN rejected the stored Access URL (HTTP 403). "
                "The connection may have been revoked or disabled in SimpleFIN Bridge."
            ) from exc
        if code == 402:
            raise SimpleFINError("SimpleFIN Bridge requires an active subscription (HTTP 402).") from exc
        raise SimpleFINError(f"SimpleFIN /accounts request failed with HTTP {code}.") from exc
    except urllib.error.URLError as exc:
        raise SimpleFINError(f"Could not reach SimpleFIN Bridge: {exc.reason}") from exc

    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SimpleFINError("SimpleFIN returned invalid JSON.") from exc

    if not isinstance(data, dict):
        raise SimpleFINError("SimpleFIN returned an unexpected response format.")
    return data


def fetch_accounts(
    access_url: str,
    *,
    start_date: int | None = None,
    end_date: int | None = None,
    pending: bool = False,
    balances_only: bool = False,
    account_ids: list[str] | None = None,
    version: int = 2,
    opener: Opener | None = None,
    timeout: int = 60,
) -> dict[str, Any]:
    """Fetch accounts and transactions from SimpleFIN, chunking ranges over 45 days."""
    base_url, auth_header = parse_access_url(access_url)
    open_fn = opener or _default_open

    if balances_only or start_date is None:
        payload = _fetch_single_window(
            base_url,
            auth_header,
            start_date=start_date,
            end_date=end_date,
            pending=pending,
            balances_only=balances_only,
            account_ids=account_ids,
            version=version,
            opener=open_fn,
            timeout=timeout,
        )
        return {
            "accounts": payload.get("accounts", []),
            "connections": payload.get("connections", []),
            "errors": _extract_errors(payload),
            "requests_made": 1,
        }

    effective_end = int(end_date if end_date is not None else datetime.now(timezone.utc).timestamp())
    effective_start = int(start_date)
    if effective_start >= effective_end:
        raise SimpleFINError("start_date must be earlier than end_date.")

    window_secs = MAX_WINDOW_DAYS * 86400
    windows: list[tuple[int, int]] = []
    cursor = effective_start
    while cursor < effective_end:
        nxt = min(cursor + window_secs, effective_end)
        windows.append((cursor, nxt))
        cursor = nxt

    if len(windows) > MAX_WINDOWS_PER_SYNC:
        raise SimpleFINError(
            f"Requested window requires {len(windows)} API calls (max {MAX_WINDOWS_PER_SYNC} per sync "
            f"to respect SimpleFIN's 24 requests/day limit). Use --days {MAX_WINDOW_DAYS * MAX_WINDOWS_PER_SYNC} or less."
        )

    merged_accounts: dict[str, dict[str, Any]] = {}
    merged_connections: dict[str, dict[str, Any]] = {}
    txn_seen_by_account: dict[str, dict[str, dict[str, Any]]] = {}
    merged_errors: list[Any] = []
    seen_errors: set[str] = set()

    for win_start, win_end in windows:
        payload = _fetch_single_window(
            base_url,
            auth_header,
            start_date=win_start,
            end_date=win_end,
            pending=pending,
            balances_only=False,
            account_ids=account_ids,
            version=version,
            opener=open_fn,
            timeout=timeout,
        )
        for err in _extract_errors(payload):
            marker = json.dumps(err, sort_keys=True) if isinstance(err, (dict, list)) else str(err)
            if marker not in seen_errors:
                seen_errors.add(marker)
                merged_errors.append(err)

        for conn_item in payload.get("connections") or []:
            if isinstance(conn_item, dict):
                cid = str(conn_item.get("conn_id") or conn_item.get("id") or "").strip()
                if cid:
                    merged_connections[cid] = conn_item

        for acct in payload.get("accounts", []):
            acct_id = str(acct.get("id", ""))
            if not acct_id:
                continue
            txns = acct.get("transactions") or []
            acct_copy = {k: v for k, v in acct.items() if k != "transactions"}
            merged_accounts[acct_id] = acct_copy
            bucket = txn_seen_by_account.setdefault(acct_id, {})
            for txn in txns:
                tid = str(txn.get("id", ""))
                if tid:
                    bucket[tid] = txn

    accounts_out: list[dict[str, Any]] = []
    for acct_id, acct_data in merged_accounts.items():
        acct_data["transactions"] = list(txn_seen_by_account.get(acct_id, {}).values())
        accounts_out.append(acct_data)

    return {
        "accounts": accounts_out,
        "connections": list(merged_connections.values()),
        "errors": merged_errors,
        "requests_made": len(windows),
    }


def epoch_to_local_date(epoch: int | float | None) -> str:
    """Convert a Unix timestamp (seconds) to local YYYY-MM-DD."""
    if epoch is None or int(epoch) == 0:
        return datetime.now(timezone.utc).astimezone().date().isoformat()
    return datetime.fromtimestamp(int(epoch), tz=timezone.utc).astimezone().date().isoformat()


def extract_merchant_and_description(txn: dict[str, Any]) -> tuple[str, str]:
    """Choose a clean merchant label and raw description from a SimpleFIN transaction."""
    payee = str(txn.get("payee") or "").strip()
    desc = str(txn.get("description") or "").strip()
    memo = str(txn.get("memo") or "").strip()

    merchant = payee or desc or memo or "Unknown"
    raw_parts: list[str] = []
    for part in (desc, memo):
        if part and part not in raw_parts:
            raw_parts.append(part)
    raw_description = " | ".join(raw_parts) if raw_parts else merchant
    return merchant, raw_description


def parse_optional_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return round(float(value), 2)
    except (TypeError, ValueError):
        return None


def _domain_from_url(raw_url: str) -> str:
    if not raw_url:
        return ""
    parsed = urllib.parse.urlsplit(raw_url)
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return host


def _resolve_account_org(
    acct: dict[str, Any],
    connections_by_id: dict[str, dict[str, Any]],
) -> tuple[str, str]:
    """Resolve (org_name, org_domain) across SimpleFIN v1 (``org``) and v2 (``connections`` + ``conn_id``)."""
    org = acct.get("org") if isinstance(acct.get("org"), dict) else {}
    org_name = str(org.get("name") or org.get("sfin-url") or "").strip()
    org_domain = str(org.get("domain") or "").strip()
    if not org_domain and org.get("url"):
        org_domain = _domain_from_url(str(org.get("url")))

    if not org_name or not org_domain:
        conn_id = str(acct.get("conn_id") or "").strip()
        conn_info = connections_by_id.get(conn_id, {}) if conn_id else {}
        if not org_name:
            org_name = str(conn_info.get("org_name") or conn_info.get("name") or "").strip()
        if not org_domain:
            org_domain = str(conn_info.get("org_domain") or conn_info.get("domain") or "").strip()
            if not org_domain and conn_info.get("org_url"):
                org_domain = _domain_from_url(str(conn_info.get("org_url")))

    return org_name, org_domain


def find_stale_accounts(
    conn: sqlite3.Connection,
    *,
    stale_after_days: int = DEFAULT_STALE_ACCOUNT_DAYS,
    today: date | None = None,
) -> list[dict[str, Any]]:
    """Return SimpleFIN accounts whose upstream ``balance_date`` is older than ``stale_after_days``."""
    ref_today = today or datetime.now(timezone.utc).astimezone().date()
    threshold = max(1, int(stale_after_days))
    rows = conn.execute(
        "SELECT id, org_name, name, balance_date, last_synced_at FROM accounts WHERE source = 'simplefin' ORDER BY org_name, name"
    ).fetchall()

    stale: list[dict[str, Any]] = []
    for row in rows:
        bd = row["balance_date"]
        if not bd:
            continue
        try:
            bd_date = date.fromisoformat(str(bd))
        except ValueError:
            continue
        age_days = (ref_today - bd_date).days
        if age_days >= threshold:
            stale.append(
                {
                    "id": row["id"],
                    "org_name": row["org_name"],
                    "name": row["name"],
                    "balance_date": bd,
                    "days_stale": age_days,
                    "last_synced_at": row["last_synced_at"],
                }
            )
    return stale


def sync_payload_to_db(
    conn: sqlite3.Connection,
    payload: dict[str, Any],
    *,
    started_at: str,
    now_iso_fn: Callable[[], str],
    canonical_merchant_fn: Callable[[str], str],
    compute_txn_hash_fn: Callable[[str, str, float, str, str, str], str],
    stale_after_days: int = DEFAULT_STALE_ACCOUNT_DAYS,
    today: date | None = None,
) -> dict[str, Any]:
    """Upsert SimpleFIN accounts and transactions into finance.db idempotently."""
    synced_at = now_iso_fn()
    accounts = payload.get("accounts") or []
    errors = payload.get("errors") or []

    connections_by_id: dict[str, dict[str, Any]] = {}
    for conn_item in payload.get("connections") or []:
        if isinstance(conn_item, dict):
            cid = str(conn_item.get("conn_id") or conn_item.get("id") or "").strip()
            if cid:
                connections_by_id[cid] = conn_item

    txns_added = 0
    txns_updated = 0
    txns_unchanged = 0
    accounts_summary: list[dict[str, Any]] = []

    for acct in accounts:
        acct_id = str(acct.get("id") or "").strip()
        if not acct_id:
            continue
        org_name, org_domain = _resolve_account_org(acct, connections_by_id)
        acct_name = str(acct.get("name") or acct_id).strip()
        currency = str(acct.get("currency") or "USD").strip().upper() or "USD"
        balance = parse_optional_float(acct.get("balance"))
        avail_balance = parse_optional_float(acct.get("available-balance"))
        balance_date_raw = acct.get("balance-date")
        balance_date = epoch_to_local_date(balance_date_raw) if balance_date_raw else None

        existing_acct = conn.execute("SELECT owner_tag FROM accounts WHERE id = ?", (acct_id,)).fetchone()
        owner_tag = existing_acct["owner_tag"] if existing_acct else "Personal"

        conn.execute(
            """
            INSERT INTO accounts (
                id, source, org_name, org_domain, name, currency,
                balance, available_balance, balance_date, owner_tag, last_synced_at
            ) VALUES (?, 'simplefin', ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                org_name = excluded.org_name,
                org_domain = excluded.org_domain,
                name = excluded.name,
                currency = excluded.currency,
                balance = excluded.balance,
                available_balance = excluded.available_balance,
                balance_date = excluded.balance_date,
                last_synced_at = excluded.last_synced_at
            """,
            (
                acct_id,
                org_name,
                org_domain,
                acct_name,
                currency,
                balance,
                avail_balance,
                balance_date,
                owner_tag,
                synced_at,
            ),
        )

        account_label = f"{org_name} - {acct_name}" if org_name else acct_name
        acct_added = 0
        acct_updated = 0

        for txn in acct.get("transactions") or []:
            txn_id = str(txn.get("id") or "").strip()
            if not txn_id:
                continue
            raw_amount = parse_optional_float(txn.get("amount"))
            if raw_amount is None:
                continue

            if raw_amount < 0:
                direction = "debit"
                abs_amount = round(abs(raw_amount), 2)
            else:
                direction = "credit"
                abs_amount = round(raw_amount, 2)

            posted_ts = int(txn.get("posted") or 0)
            transacted_ts = int(txn.get("transacted_at") or 0)
            is_pending = 1 if (bool(txn.get("pending")) or posted_ts == 0) else 0
            txn_date = epoch_to_local_date(posted_ts if posted_ts != 0 else transacted_ts)

            merchant, raw_description = extract_merchant_and_description(txn)
            canon = canonical_merchant_fn(merchant)
            source_ref = f"{acct_id}:{txn_id}"
            txn_hash = compute_txn_hash_fn(txn_date, canon, abs_amount, currency, "simplefin", source_ref)

            existing = conn.execute(
                """
                SELECT id, txn_hash, txn_date, merchant, amount, direction, pending, raw_description, account_source, owner_tag
                FROM transactions
                WHERE source_type = 'simplefin' AND source_ref = ?
                """,
                (source_ref,),
            ).fetchone()

            if existing is None:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO transactions (
                        txn_hash, txn_date, merchant, merchant_canonical, amount, currency,
                        direction, account_source, owner_tag, source_type, source_ref,
                        raw_description, category, created_at, pending, account_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'simplefin', ?, ?, 'Uncategorized', ?, ?, ?)
                    """,
                    (
                        txn_hash,
                        txn_date,
                        merchant,
                        canon,
                        abs_amount,
                        currency,
                        direction,
                        account_label,
                        owner_tag,
                        source_ref,
                        raw_description,
                        synced_at,
                        is_pending,
                        acct_id,
                    ),
                )
                if cur.rowcount > 0:
                    txns_added += 1
                    acct_added += 1
                else:
                    txns_unchanged += 1
            else:
                changed = (
                    existing["txn_date"] != txn_date
                    or existing["merchant"] != merchant
                    or abs(float(existing["amount"]) - abs_amount) >= 0.005
                    or existing["direction"] != direction
                    or int(existing["pending"]) != is_pending
                    or existing["raw_description"] != raw_description
                    or existing["account_source"] != account_label
                    or existing["owner_tag"] != owner_tag
                )
                if changed:
                    conn.execute(
                        """
                        UPDATE transactions
                        SET txn_hash = ?,
                            txn_date = ?,
                            merchant = ?,
                            merchant_canonical = ?,
                            amount = ?,
                            currency = ?,
                            direction = ?,
                            account_source = ?,
                            owner_tag = ?,
                            raw_description = ?,
                            pending = ?,
                            account_id = ?
                        WHERE id = ?
                        """,
                        (
                            txn_hash,
                            txn_date,
                            merchant,
                            canon,
                            abs_amount,
                            currency,
                            direction,
                            account_label,
                            owner_tag,
                            raw_description,
                            is_pending,
                            acct_id,
                            existing["id"],
                        ),
                    )
                    txns_updated += 1
                    acct_updated += 1
                else:
                    txns_unchanged += 1

        accounts_summary.append(
            {
                "id": acct_id,
                "org_name": org_name,
                "org_domain": org_domain,
                "name": acct_name,
                "owner_tag": owner_tag,
                "currency": currency,
                "balance": balance,
                "available_balance": avail_balance,
                "balance_date": balance_date,
                "txns_added": acct_added,
                "txns_updated": acct_updated,
            }
        )

    finished_at = now_iso_fn()
    conn.execute(
        """
        INSERT INTO sync_runs (
            source, started_at, finished_at, accounts_synced,
            txns_added, txns_updated, errors_json
        ) VALUES ('simplefin', ?, ?, ?, ?, ?, ?)
        """,
        (
            started_at,
            finished_at,
            len(accounts_summary),
            txns_added,
            txns_updated,
            json.dumps(errors),
        ),
    )
    conn.commit()

    stale_accounts = find_stale_accounts(conn, stale_after_days=stale_after_days, today=today)
    return {
        "ok": True,
        "synced_at": finished_at,
        "requests_made": payload.get("requests_made", 1),
        "accounts_synced": len(accounts_summary),
        "txns_added": txns_added,
        "txns_updated": txns_updated,
        "txns_unchanged": txns_unchanged,
        "accounts": accounts_summary,
        "stale_accounts": stale_accounts,
        "errors": errors,
    }
