"""Unit tests for the finance SQLite ledger, watermarks, subscriptions, and reminders."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date
from pathlib import Path

import ledger
from finance import config


class LedgerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "finance.db"
        self.conn = ledger.connect(self.db_path)

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def test_permissions_folders_and_pragmas(self) -> None:
        self.assertEqual(oct(self.db_path.stat().st_mode & 0o777), "0o600")
        self.assertTrue((Path(self.tmp.name) / "statements" / "inbox").is_dir())
        self.assertTrue((Path(self.tmp.name) / "statements" / "processed").is_dir())
        user_version = self.conn.execute("PRAGMA user_version").fetchone()[0]
        self.assertEqual(user_version, ledger.SCHEMA_VERSION)
        busy_timeout = self.conn.execute("PRAGMA busy_timeout").fetchone()[0]
        self.assertGreaterEqual(busy_timeout, 5000)

    def test_watermarks_roundtrip(self) -> None:
        initial = ledger.get_watermark(self.conn, "alex@example.com")
        self.assertTrue(initial[0]["gmail_query"].startswith("after:"))

        updated = ledger.set_watermark(self.conn, "alex@example.com", "work", epoch=1796562000, message_id="m123")
        self.assertEqual(updated["alias"], "work")
        self.assertEqual(updated["last_epoch"], 1796562000)
        self.assertEqual(updated["gmail_query"], "after:1796562000 -in:sent -in:drafts")
        self.assertEqual(updated["last_message_id"], "m123")

    def test_transaction_dedupe(self) -> None:
        created1, id1 = ledger.add_transaction(
            self.conn,
            txn_date="2026-12-06",
            merchant="Example AI",
            amount=20.0,
            source_type="email",
            source_ref="msg-1",
            owner_tag="Work",
        )
        created2, id2 = ledger.add_transaction(
            self.conn,
            txn_date="2026-12-06",
            merchant="  example   ai ",
            amount=20.0,
            source_type="email",
            source_ref="msg-1",
            owner_tag="Work",
        )
        self.assertTrue(created1)
        self.assertFalse(created2)
        self.assertEqual(id1, id2)

    def test_subscription_price_hike_detection_and_summary(self) -> None:
        first = ledger.upsert_subscription(
            self.conn,
            display_name="Music Stream",
            expected_amount=11.99,
            cadence="monthly",
            owner_tag="Personal",
        )
        self.assertFalse(first["price_changed"])
        self.assertEqual(first["status"], "active")

        second = ledger.upsert_subscription(
            self.conn,
            display_name="Music Stream",
            expected_amount=13.99,
            cadence="monthly",
            owner_tag="Personal",
        )
        self.assertTrue(second["price_changed"])
        self.assertEqual(second["previous_amount"], 11.99)
        self.assertEqual(second["status"], "price_increased")

        ledger.upsert_subscription(
            self.conn,
            display_name="Domain Renewal",
            expected_amount=120.0,
            cadence="annual",
            owner_tag="Work",
        )
        summary = ledger.build_summary(self.conn)
        self.assertEqual(summary["active_subscription_count"], 2)
        self.assertEqual(summary["estimated_monthly_subs_usd"], 23.99)
        self.assertEqual(summary["monthly_subs_by_owner"], {"Personal": 13.99, "Work": 10.0})

    def test_payment_reminders_7_day_window_dedupe_and_rollover(self) -> None:
        today = date(2026, 12, 6)
        self.conn.execute(
            """
            INSERT INTO accounts (id, source, org_name, org_domain, name, currency, balance, available_balance, balance_date, owner_tag, last_synced_at)
            VALUES ('ACT-CARD1', 'simplefin', 'Example Bank', 'examplebank.com', 'Cashback Card (1111)', 'USD', -1250.40, 0.0, '2026-12-06', 'Personal', '2026-12-06T13:00:00-05:00')
            """
        )
        self.conn.commit()

        ledger.upsert_payment_reminder(
            self.conn,
            name="Cashback Card",
            due_day=13,
            cadence="monthly",
            kind="credit_card",
            account_ref="Cashback Card",
            today=today,
        )
        ledger.upsert_payment_reminder(
            self.conn,
            name="Rent",
            next_due_date="2026-12-16",
            cadence="monthly",
            expected_amount=2000.0,
            today=today,
        )
        ledger.upsert_subscription(
            self.conn,
            display_name="Mobile Carrier",
            expected_amount=64.99,
            cadence="monthly",
            next_expected_date="2026-12-12",
            payment_source="Checking (2222)",
        )

        sent_messages: list[str] = []
        first = ledger.send_due_payment_reminders(
            self.conn,
            within_days=7,
            today=today,
            send=True,
            sender_fn=sent_messages.append,
        )
        self.assertTrue(first["sent"])
        self.assertEqual(first["due_count"], 2)
        self.assertEqual(len(sent_messages), 1)
        self.assertIn("Mobile Carrier — $64.99 — due 2026-12-12 (in 6 days)", sent_messages[0])
        self.assertIn("Cashback Card — current balance $1,250.40 — due 2026-12-13 (in 7 days)", sent_messages[0])
        self.assertNotIn("Rent", sent_messages[0])

        second = ledger.send_due_payment_reminders(
            self.conn,
            within_days=7,
            today=today,
            send=True,
            sender_fn=sent_messages.append,
        )
        self.assertFalse(second["sent"])
        self.assertEqual(second["due_count"], 0)
        self.assertEqual(len(sent_messages), 1)

        third = ledger.send_due_payment_reminders(
            self.conn,
            within_days=7,
            today=date(2027, 1, 6),
            send=True,
            sender_fn=sent_messages.append,
        )
        self.assertTrue(third["sent"])
        self.assertIn("Cashback Card", sent_messages[-1])
        self.assertIn("2027-01-13", sent_messages[-1])

    def test_statement_balance_manual_and_auto_close_snapshot(self) -> None:
        self.conn.execute(
            """
            INSERT INTO accounts (id, source, org_name, org_domain, name, currency, balance, available_balance, balance_date, owner_tag, last_synced_at)
            VALUES ('ACT-REWARDS', 'simplefin', 'Example Card', 'examplecard.com', 'Rewards Card (3333)', 'USD', -2450.23, 0.0, '2026-12-06', 'Personal', '2026-12-06T13:00:00-05:00')
            """
        )
        self.conn.commit()

        ledger.upsert_payment_reminder(
            self.conn,
            name="Rewards Card",
            due_day=9,
            close_day=14,
            kind="credit_card",
            statement_balance=1400.0,
            statement_date="2026-11-14",
            account_ref="Rewards Card",
            today=date(2026, 12, 6),
        )
        upcoming = ledger.list_upcoming_payments(self.conn, within_days=7, today=date(2026, 12, 6))
        msg = ledger.format_payment_reminder_message(upcoming, within_days=7)
        self.assertIn("statement balance $1,400.00 (current $2,450.23)", msg)

        self.assertEqual(ledger.capture_close_date_statements(self.conn, today=date(2026, 12, 6)), [])

        snaps = ledger.capture_close_date_statements(self.conn, today=date(2026, 12, 14))
        self.assertEqual(len(snaps), 1)
        self.assertEqual(snaps[0]["statement_date"], "2026-12-14")
        self.assertEqual(snaps[0]["statement_balance"], 2450.23)

        self.assertEqual(ledger.capture_close_date_statements(self.conn, today=date(2026, 12, 15)), [])

    def test_config_loads_json_file(self) -> None:
        cfg_file = Path(self.tmp.name) / "config.json"
        cfg_file.write_text(
            '{"assistant_owner": "Alex", "stale_account_days": 3, "extra_work_hints": ["acme"], '
            '"notify_projects": [{"label": "Demo Web", "hints": ["demo-web"]}]}',
            encoding="utf-8",
        )
        loaded = config.load_config(cfg_file)
        self.assertEqual(loaded.assistant_owner, "Alex")
        self.assertEqual(loaded.stale_account_days, 3)
        self.assertEqual(loaded.extra_work_hints, ("acme",))
        self.assertEqual(len(loaded.notify_projects), 1)
        self.assertEqual(loaded.notify_projects[0].label, "Demo Web")


if __name__ == "__main__":
    unittest.main()
