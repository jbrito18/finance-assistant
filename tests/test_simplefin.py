"""Unit tests for SimpleFIN Bridge v2 sync, org mapping, staleness detection, and recurring charges."""

from __future__ import annotations

import base64
import io
import json
import tempfile
import unittest
import urllib.error
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import ledger
import simplefin


class FakeResponse:
    def __init__(self, body: str) -> None:
        self._buf = io.BytesIO(body.encode("utf-8"))

    def read(self) -> bytes:
        return self._buf.read()

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *args) -> None:
        return None


class SimpleFINTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "finance.db"
        self.conn = ledger.connect(self.db_path)

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def test_decode_and_claim_setup_token(self) -> None:
        claim_url = "https://beta-bridge.simplefin.org/simplefin/claim/TESTTOKEN123"
        token = base64.b64encode(claim_url.encode("utf-8")).decode("ascii").rstrip("=")
        access_url = "https://user123:pass456@beta-bridge.simplefin.org/simplefin"

        captured: dict[str, str] = {}

        def fake_open(req, timeout):
            captured["url"] = req.full_url
            captured["method"] = req.get_method()
            return FakeResponse(access_url)

        result = simplefin.claim_setup_token(f"  {token}\n", opener=fake_open)
        self.assertEqual(result, access_url)
        self.assertEqual(captured["url"], claim_url)
        self.assertEqual(captured["method"], "POST")

    def test_claim_rejects_403_and_invalid_tokens(self) -> None:
        with self.assertRaises(simplefin.SimpleFINError):
            simplefin.decode_setup_token("not-valid-base64!!!")

        http_url_token = base64.b64encode(b"http://insecure.example/claim").decode("ascii")
        with self.assertRaises(simplefin.SimpleFINError):
            simplefin.decode_setup_token(http_url_token)

        good_token = base64.b64encode(b"https://beta-bridge.simplefin.org/simplefin/claim/USED").decode("ascii")

        def raise_403(req, timeout):
            raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, None)

        with self.assertRaises(simplefin.SimpleFINError) as ctx:
            simplefin.claim_setup_token(good_token, opener=raise_403)
        self.assertIn("one-time use", str(ctx.exception))

    def test_parse_access_url_strips_creds_into_basic_auth(self) -> None:
        url = "https://myuser:my%3Apass@beta-bridge.simplefin.org/simplefin/"
        base_url, auth = simplefin.parse_access_url(url)
        self.assertEqual(base_url, "https://beta-bridge.simplefin.org/simplefin")
        expected = base64.b64encode(b"myuser:my:pass").decode("ascii")
        self.assertEqual(auth, f"Basic {expected}")

    def test_fetch_accounts_chunks_windows_and_merges_connections(self) -> None:
        access_url = "https://u:p@beta-bridge.simplefin.org/simplefin"
        calls: list[tuple[str, str]] = []

        def fake_open(req, timeout):
            calls.append((req.full_url, req.get_header("Authorization")))
            idx = len(calls)
            payload = {
                "errors": [f"warn-{idx}"],
                "connections": [
                    {
                        "conn_id": "CONN-1",
                        "name": "Example Bank",
                        "org_name": "Example Bank",
                        "org_url": "https://www.examplebank.com",
                    }
                ],
                "accounts": [
                    {
                        "id": "ACT-1",
                        "conn_id": "CONN-1",
                        "name": "Checking",
                        "currency": "USD",
                        "balance": f"{1000 + idx}.00",
                        "transactions": [
                            {"id": "T-SHARED", "amount": "-5.00", "posted": 1790000000, "description": "Coffee"},
                            {"id": f"T-{idx}", "amount": "-10.00", "posted": 1790000000 + idx * 100, "description": f"Shop {idx}"},
                        ],
                    }
                ],
            }
            return FakeResponse(json.dumps(payload))

        start_ts = 1780000000
        end_ts = start_ts + 75 * 86400
        res = simplefin.fetch_accounts(access_url, start_date=start_ts, end_date=end_ts, pending=True, opener=fake_open)
        self.assertEqual(res["requests_made"], 2)
        self.assertEqual(len(calls), 2)
        self.assertNotIn("u:p@", calls[0][0])
        self.assertTrue(calls[0][1].startswith("Basic "))
        self.assertIn("pending=1", calls[0][0])
        self.assertEqual(len(res["accounts"]), 1)
        self.assertEqual(len(res["connections"]), 1)
        txn_ids = {t["id"] for t in res["accounts"][0]["transactions"]}
        self.assertEqual(txn_ids, {"T-SHARED", "T-1", "T-2"})
        self.assertEqual(res["errors"], ["warn-1", "warn-2"])

    def test_v2_connections_org_mapping_and_stale_detection(self) -> None:
        stale_ts = int(datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc).timestamp())
        fresh_ts = int(datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc).timestamp())
        payload = {
            "connections": [
                {
                    "conn_id": "CONN-BANK",
                    "name": "First Example Bank",
                    "org_name": "First Example Bank",
                    "org_url": "https://www.firstexamplebank.com",
                }
            ],
            "accounts": [
                {
                    "id": "ACT-STALE",
                    "conn_id": "CONN-BANK",
                    "name": "Checking (1111)",
                    "currency": "USD",
                    "balance": "2500.00",
                    "balance-date": stale_ts,
                    "transactions": [],
                },
                {
                    "id": "ACT-FRESH",
                    "conn_id": "CONN-BANK",
                    "name": "Savings (2222)",
                    "currency": "USD",
                    "balance": "8000.00",
                    "balance-date": fresh_ts,
                    "transactions": [],
                },
            ],
            "errors": [],
            "requests_made": 1,
        }
        res = simplefin.sync_payload_to_db(
            self.conn,
            payload,
            started_at=ledger.now_iso(),
            now_iso_fn=ledger.now_iso,
            canonical_merchant_fn=ledger.canonical_merchant,
            compute_txn_hash_fn=ledger.compute_txn_hash,
            stale_after_days=2,
            today=date(2026, 12, 9),
        )
        self.assertEqual(res["accounts"][0]["org_name"], "First Example Bank")
        self.assertEqual(res["accounts"][0]["org_domain"], "firstexamplebank.com")
        self.assertEqual(len(res["stale_accounts"]), 1)
        self.assertEqual(res["stale_accounts"][0]["id"], "ACT-STALE")
        self.assertEqual(res["stale_accounts"][0]["days_stale"], 4)

    def test_sync_pending_to_posted_dedupe_and_account_tagging(self) -> None:
        pending_payload = {
            "accounts": [
                {
                    "id": "ACT-CC",
                    "org": {"name": "Example Bank", "domain": "examplebank.com"},
                    "name": "Travel Card",
                    "currency": "USD",
                    "balance": "-450.25",
                    "available-balance": "9549.75",
                    "balance-date": 1796562000,
                    "transactions": [
                        {
                            "id": "TXN-1",
                            "amount": "-15.99",
                            "posted": 0,
                            "transacted_at": 1796475600,
                            "pending": True,
                            "payee": "StreamFlix",
                            "description": "STREAMFLIX.COM",
                        },
                        {
                            "id": "TXN-2",
                            "amount": "250.00",
                            "posted": 1796475600,
                            "pending": False,
                            "description": "AUTOPAY PAYMENT",
                        },
                    ],
                }
            ],
            "errors": [],
            "requests_made": 1,
        }
        first = simplefin.sync_payload_to_db(
            self.conn,
            pending_payload,
            started_at=ledger.now_iso(),
            now_iso_fn=ledger.now_iso,
            canonical_merchant_fn=ledger.canonical_merchant,
            compute_txn_hash_fn=ledger.compute_txn_hash,
        )
        self.assertEqual(first["accounts_synced"], 1)
        self.assertEqual(first["txns_added"], 2)
        self.assertEqual(first["txns_updated"], 0)

        tagged = ledger.tag_account(self.conn, "Travel Card", "Work")
        self.assertEqual(tagged["owner_tag"], "Work")
        self.assertEqual(tagged["transactions_retagged"], 2)

        posted_payload = {
            "accounts": [
                {
                    "id": "ACT-CC",
                    "org": {"name": "Example Bank", "domain": "examplebank.com"},
                    "name": "Travel Card",
                    "currency": "USD",
                    "balance": "-450.25",
                    "available-balance": "9549.75",
                    "balance-date": 1796648400,
                    "transactions": [
                        {
                            "id": "TXN-1",
                            "amount": "-15.99",
                            "posted": 1796562000,
                            "transacted_at": 1796475600,
                            "pending": False,
                            "payee": "StreamFlix",
                            "description": "STREAMFLIX.COM BILLING",
                        },
                        {
                            "id": "TXN-2",
                            "amount": "250.00",
                            "posted": 1796475600,
                            "pending": False,
                            "description": "AUTOPAY PAYMENT",
                        },
                    ],
                }
            ],
            "errors": [],
            "requests_made": 1,
        }
        second = simplefin.sync_payload_to_db(
            self.conn,
            posted_payload,
            started_at=ledger.now_iso(),
            now_iso_fn=ledger.now_iso,
            canonical_merchant_fn=ledger.canonical_merchant,
            compute_txn_hash_fn=ledger.compute_txn_hash,
        )
        self.assertEqual(second["txns_added"], 0)
        self.assertEqual(second["txns_updated"], 1)
        self.assertEqual(second["txns_unchanged"], 1)

        rows = self.conn.execute("SELECT * FROM transactions ORDER BY source_ref").fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["pending"], 0)
        self.assertEqual(rows[0]["owner_tag"], "Work")
        self.assertEqual(rows[0]["direction"], "debit")
        self.assertEqual(rows[1]["direction"], "credit")

        summary = ledger.build_summary(self.conn)
        self.assertEqual(summary["account_count"], 1)
        self.assertEqual(summary["balances_by_currency"], {"USD": -450.25})
        self.assertIsNotNone(summary["last_simplefin_sync"])

    def test_detect_recurring_charges_and_apply(self) -> None:
        today = datetime.now(timezone.utc).date()
        dates = [today - timedelta(days=62), today - timedelta(days=31), today - timedelta(days=1)]
        amounts = [15.49, 15.49, 17.99]
        for idx, (d, amt) in enumerate(zip(dates, amounts)):
            ledger.add_transaction(
                self.conn,
                txn_date=d.isoformat(),
                merchant="StreamFlix",
                amount=amt,
                direction="debit",
                account_source="Example Bank - Travel Card",
                owner_tag="Personal",
                source_type="simplefin",
                source_ref=f"ACT-CC:SF-{idx}",
            )

        ledger.add_transaction(
            self.conn,
            txn_date=(today - timedelta(days=5)).isoformat(),
            merchant="Random Store",
            amount=42.00,
            direction="debit",
            source_type="simplefin",
            source_ref="ACT-CC:ONE-1",
        )

        candidates = ledger.detect_recurring_charges(self.conn, lookback_days=180, apply=True)
        self.assertEqual(len(candidates), 1)
        sf = candidates[0]
        self.assertEqual(sf["display_name"], "StreamFlix")
        self.assertEqual(sf["cadence"], "monthly")
        self.assertEqual(sf["latest_amount"], 17.99)
        self.assertTrue(sf["price_changed"])
        self.assertEqual(sf["occurrences"], 3)

        subs = self.conn.execute("SELECT * FROM subscriptions").fetchall()
        self.assertEqual(len(subs), 1)
        self.assertEqual(subs[0]["expected_amount"], 17.99)


if __name__ == "__main__":
    unittest.main()
