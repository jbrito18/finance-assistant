"""Unit tests for the Telegram bot API client, formatters, email bridge, and command router."""

from __future__ import annotations

import io
import json
import subprocess
import tempfile
import unittest
import urllib.error
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import ledger
import simplefin
import telegram_bot


class FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._buf = io.BytesIO(json.dumps(payload).encode("utf-8"))

    def read(self) -> bytes:
        return self._buf.read()

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *args) -> None:
        return None


class FakeSimpleFINStore:
    def __init__(self, url: str | None) -> None:
        self._url = url

    def get(self) -> str | None:
        return self._url

    def set(self, secret: str) -> None:
        self._url = secret

    def delete(self) -> None:
        self._url = None


class TelegramBotTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "finance.db"
        self.conn = ledger.connect(self.db_path)
        self.token = "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ_123456"

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def test_token_and_chat_id_validation(self) -> None:
        self.assertEqual(telegram_bot.validate_bot_token(f"  {self.token}\n"), self.token)
        with self.assertRaises(telegram_bot.TelegramError):
            telegram_bot.validate_bot_token("bad-token")

        self.assertEqual(telegram_bot.validate_chat_id(987654321), "987654321")
        with self.assertRaises(telegram_bot.TelegramError):
            telegram_bot.validate_chat_id("abc")

    def test_split_message_and_send_chunks(self) -> None:
        long_text = "\n".join(f"Line {i:03d}: " + ("x" * 80) for i in range(60))
        chunks = telegram_bot.split_message(long_text, max_len=1000)
        self.assertGreater(len(chunks), 1)
        for ch in chunks:
            self.assertLessEqual(len(ch), 1000)

        sent_payloads: list[tuple[str, dict]] = []

        def fake_open(req, timeout):
            sent_payloads.append((req.full_url, json.loads(req.data.decode("utf-8"))))
            return FakeResponse({"ok": True, "result": {"message_id": len(sent_payloads)}})

        res = telegram_bot.send_message(self.token, "555123456", long_text, opener=fake_open)
        self.assertEqual(len(res), len(sent_payloads))
        self.assertTrue(all(p["chat_id"] == "555123456" for _, p in sent_payloads))

    def test_api_call_hides_token_on_http_error(self) -> None:
        def raise_401(req, timeout):
            err_body = io.BytesIO(json.dumps({"ok": False, "description": "Unauthorized"}).encode("utf-8"))
            raise urllib.error.HTTPError(req.full_url, 401, "Unauthorized", {}, err_body)

        with self.assertRaises(telegram_bot.TelegramError) as ctx:
            telegram_bot.get_me(self.token, opener=raise_401)
        self.assertNotIn(self.token, str(ctx.exception))
        self.assertIn("HTTP 401", str(ctx.exception))

    def test_send_message_retries_on_connection_reset(self) -> None:
        attempts = {"n": 0}

        def flaky_open(req, timeout):
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise ConnectionResetError(54, "Connection reset by peer")
            return FakeResponse({"ok": True, "result": {"message_id": 42}})

        res = telegram_bot.send_message(self.token, "555123456", "hello", opener=flaky_open)
        self.assertEqual(attempts["n"], 2)
        self.assertEqual(res[0]["message_id"], 42)

    def test_build_email_search_plan_parses_dates_and_school_account(self) -> None:
        plan = telegram_bot.build_email_search_plan(
            "Find my school assignment due dates from Nov 25 onward",
            today=date(2026, 12, 6),
        )
        self.assertEqual(plan["aliases"], ["school"])
        self.assertEqual(plan["date_filter"], "after:2026/11/25")
        self.assertEqual(len(plan["queries"]), 2)
        self.assertIn("assignment", plan["queries"][0])
        self.assertIn("after:2026/11/25", plan["queries"][0])
        self.assertEqual(plan["max_per_query"], 30)

    def test_telegram_send_requires_yes_confirmation_and_draft_runs_immediately(self) -> None:
        calls: list[tuple[list[str], str | None]] = []

        def fake_run(cmd, input=None, capture_output=True, text=True, timeout=30):
            calls.append((cmd, input))
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"ok": True, "from_email": "alex@example.com", "id": "m1"}),
                stderr="",
            )

        draft_reply = telegram_bot.handle_incoming_text(
            self.conn,
            "/draft work alice@example.com | Hello | Draft body text",
            chat_key="test-chat",
            send_runner=fake_run,
        )
        self.assertIn("Draft saved", draft_reply)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0][1], "draft")

        preview = telegram_bot.handle_incoming_text(
            self.conn,
            "/send work alice@example.com | Hello | Real email body",
            chat_key="test-chat",
            send_runner=fake_run,
        )
        self.assertIn("Reply YES to send", preview)
        self.assertEqual(len(calls), 1)

        sent_reply = telegram_bot.handle_incoming_text(
            self.conn,
            "YES",
            chat_key="test-chat",
            send_runner=fake_run,
        )
        self.assertIn("Sent from work", sent_reply)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[1][0][1], "send")
        self.assertEqual(calls[1][1], "Real email body")

    def test_balances_and_summary_surface_stale_accounts(self) -> None:
        stale_ts = int(datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc).timestamp())
        simplefin.sync_payload_to_db(
            self.conn,
            {
                "accounts": [
                    {
                        "id": "ACT-OLD",
                        "name": "Checking (1111)",
                        "currency": "USD",
                        "balance": "1200.00",
                        "balance-date": stale_ts,
                        "transactions": [],
                    }
                ],
                "errors": [],
                "requests_made": 1,
            },
            started_at=ledger.now_iso(),
            now_iso_fn=ledger.now_iso,
            canonical_merchant_fn=ledger.canonical_merchant,
            compute_txn_hash_fn=ledger.compute_txn_hash,
            today=date(2026, 12, 9),
        )
        bal_msg = telegram_bot.format_balances(self.conn, today=date(2026, 12, 9))
        self.assertIn("Stale on SimpleFIN", bal_msg)
        self.assertIn("Checking (1111)", bal_msg)

        sum_msg = telegram_bot.format_summary(self.conn, today=date(2026, 12, 9))
        self.assertIn("Stale on SimpleFIN", sum_msg)

    def test_command_routing_local_and_ai(self) -> None:
        today = datetime.now(timezone.utc).date().isoformat()
        yesterday = (datetime.now(timezone.utc).date() - timedelta(days=1)).isoformat()

        simplefin.sync_payload_to_db(
            self.conn,
            {
                "accounts": [
                    {
                        "id": "ACT-1",
                        "name": "Checking (1234)",
                        "currency": "USD",
                        "balance": "1500.00",
                        "balance-date": int(datetime.now(timezone.utc).timestamp()),
                        "transactions": [
                            {
                                "id": "T1",
                                "amount": "-25.50",
                                "posted": int(datetime.now(timezone.utc).timestamp()),
                                "payee": "Corner Market",
                                "description": "CORNER MARKET",
                            },
                            {
                                "id": "T2",
                                "amount": "-15.99",
                                "posted": int((datetime.now(timezone.utc) - timedelta(days=1)).timestamp()),
                                "payee": "StreamFlix",
                                "description": "STREAMFLIX.COM",
                            },
                        ],
                    }
                ],
                "errors": [],
                "requests_made": 1,
            },
            started_at=ledger.now_iso(),
            now_iso_fn=ledger.now_iso,
            canonical_merchant_fn=ledger.canonical_merchant,
            compute_txn_hash_fn=ledger.compute_txn_hash,
        )
        ledger.upsert_subscription(
            self.conn,
            display_name="StreamFlix",
            expected_amount=15.99,
            cadence="monthly",
            owner_tag="Personal",
            last_charge_date=yesterday,
            next_expected_date=today,
        )

        self.assertIn("Account Balances:", telegram_bot.handle_incoming_text(self.conn, "/balances"))
        self.assertIn("$1,500.00", telegram_bot.handle_incoming_text(self.conn, "/summary"))
        self.assertIn("StreamFlix", telegram_bot.handle_incoming_text(self.conn, "/subs"))
        self.assertIn("Corner Market", telegram_bot.handle_incoming_text(self.conn, "/recent 5"))
        self.assertIn("$41.49", telegram_bot.handle_incoming_text(self.conn, "/spend 30"))
        self.assertIn("Corner Market", telegram_bot.handle_incoming_text(self.conn, "/search corner"))
        self.assertIn("Commands:", telegram_bot.handle_incoming_text(self.conn, "/help@my_bot"))
        remind_reply = telegram_bot.handle_incoming_text(self.conn, "/remind Rewards Card 15 $250")
        self.assertIn("Saved reminder: Rewards Card ($250.00)", remind_reply)
        self.assertIn("7 days before", remind_reply)
        stmt_reply = telegram_bot.handle_incoming_text(self.conn, "/statement Rewards Card $1400")
        self.assertIn("statement balance $1,400.00", stmt_reply)
        self.assertIn("StreamFlix", telegram_bot.handle_incoming_text(self.conn, "/upcoming 30"))

        dispatched: list[tuple[str, str]] = []

        def fake_dispatch(txt: str, mode: str) -> str:
            dispatched.append((txt, mode))
            return "Dispatched!"

        self.assertEqual(
            telegram_bot.handle_incoming_text(self.conn, "/emails unread work", agent_dispatcher=fake_dispatch),
            "Dispatched!",
        )
        self.assertEqual(dispatched[-1], ("unread work", "question"))

        self.assertEqual(
            telegram_bot.handle_incoming_text(self.conn, "/digest", agent_dispatcher=fake_dispatch),
            "Dispatched!",
        )
        self.assertEqual(dispatched[-1][1], "digest")

        self.assertEqual(
            telegram_bot.handle_incoming_text(self.conn, "what did I spend on coffee?", agent_dispatcher=fake_dispatch),
            "Dispatched!",
        )
        self.assertEqual(dispatched[-1], ("what did I spend on coffee?", "question"))

    def test_pair_chat_extracts_chat_id(self) -> None:
        now_ts = int(datetime.now(timezone.utc).timestamp())

        def fake_open(req, timeout):
            return FakeResponse(
                {
                    "ok": True,
                    "result": [
                        {
                            "update_id": 1001,
                            "message": {
                                "date": now_ts,
                                "text": "/start",
                                "chat": {"id": 444555666, "username": "alex", "first_name": "Alex"},
                            },
                        }
                    ],
                }
            )

        paired = telegram_bot.pair_chat(self.token, timeout_seconds=5, opener=fake_open)
        self.assertEqual(paired["chat_id"], "444555666")
        self.assertEqual(paired["username"], "alex")


if __name__ == "__main__":
    unittest.main()
