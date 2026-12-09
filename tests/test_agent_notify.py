"""Unit tests for the generic agent task-completion Telegram notifier."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path

import agent_notify
import telegram_bot
from finance.config import ProjectRule


class FakeResponse:
    def __init__(self, payload: dict) -> None:
        self._buf = io.BytesIO(json.dumps(payload).encode("utf-8"))

    def read(self) -> bytes:
        return self._buf.read()

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *args) -> None:
        return None


class FakeTelegramStore:
    def __init__(self) -> None:
        self.data = {
            telegram_bot.KEYCHAIN_BOT_TOKEN_ACCOUNT: "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZ_123456",
            telegram_bot.KEYCHAIN_CHAT_ID_ACCOUNT: "100200300",
        }

    def get(self, account: str) -> str | None:
        return self.data.get(account)

    def set(self, account: str, secret: str) -> None:
        self.data[account] = secret

    def delete(self, account: str) -> None:
        self.data.pop(account, None)


DEMO_RULES = (
    ProjectRule(label="Demo Web App", hints=("demo-web-app",)),
    ProjectRule(label="Demo Mobile App", hints=("demo-mobile-app",)),
)


class AgentNotifyTest(unittest.TestCase):
    def test_detect_watched_project(self) -> None:
        self.assertEqual(
            agent_notify.detect_watched_project(["/tmp/demo-web-app"], rules=DEMO_RULES)[0],
            "Demo Web App",
        )
        self.assertEqual(
            agent_notify.detect_watched_project(["/tmp/demo-mobile-app"], rules=DEMO_RULES)[0],
            "Demo Mobile App",
        )
        self.assertIsNone(agent_notify.detect_watched_project(["/tmp/unrelated-repo"], rules=DEMO_RULES))

    def test_clean_for_phone_strips_markdown_and_code(self) -> None:
        raw = (
            "## Summary\n\n"
            "Updated [CardView.swift](/tmp/demo-mobile-app/CardView.swift) to **center** layout cards.\n\n"
            "```swift\nlet x = 1\n```\n\n"
            "- Verified `UITests` passed.\n"
        )
        cleaned = agent_notify.clean_for_phone(raw)
        self.assertNotIn("```", cleaned)
        self.assertNotIn("**", cleaned)
        self.assertNotIn("##", cleaned)
        self.assertIn("Updated CardView.swift to center layout cards.", cleaned)
        self.assertIn("Verified UITests passed.", cleaned)

    def test_claude_stop_hook_sends_for_watched_and_skips_other_repos(self) -> None:
        sent: list[dict] = []

        def fake_open(req, timeout):
            sent.append(json.loads(req.data.decode("utf-8")))
            return FakeResponse({"ok": True, "result": {"message_id": 1}})

        store = FakeTelegramStore()

        ok_other = agent_notify.handle_hook_payload(
            "claude",
            {"cwd": "/tmp/unrelated-repo", "last_assistant_message": "Done!"},
            store=store,
            opener=fake_open,
            rules=DEMO_RULES,
        )
        self.assertFalse(ok_other)
        self.assertEqual(len(sent), 0)

        with tempfile.TemporaryDirectory() as tmp:
            transcript = Path(tmp) / "transcript.jsonl"
            transcript.write_text(
                json.dumps({"type": "user", "message": {"role": "user", "content": "Fix card alignment"}})
                + "\n"
                + json.dumps(
                    {
                        "type": "assistant",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "**Done!** Centered the card layout and verified smoke tests."}],
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            ok_watched = agent_notify.handle_hook_payload(
                "claude",
                {"cwd": "/tmp/demo-web-app", "transcript_path": str(transcript)},
                store=store,
                opener=fake_open,
                rules=DEMO_RULES,
            )
        self.assertTrue(ok_watched)
        self.assertEqual(len(sent), 1)
        body = sent[0]["text"]
        self.assertIn("Demo Web App", body)
        self.assertIn("Task: Fix card alignment", body)
        self.assertIn("Centered the card layout", body)

    def test_codex_and_antigravity_payloads(self) -> None:
        sent: list[dict] = []

        def fake_open(req, timeout):
            sent.append(json.loads(req.data.decode("utf-8")))
            return FakeResponse({"ok": True, "result": {"message_id": len(sent)}})

        store = FakeTelegramStore()

        ok_codex = agent_notify.handle_hook_payload(
            "codex",
            {
                "type": "agent-turn-complete",
                "cwd": "/tmp/demo-mobile-app",
                "input-messages": ["Check build settings"],
                "last-assistant-message": "Build settings look good and tests passed.",
            },
            store=store,
            opener=fake_open,
            rules=DEMO_RULES,
        )
        self.assertTrue(ok_codex)
        self.assertIn("Demo Mobile App", sent[-1]["text"])
        self.assertIn("Codex", sent[-1]["text"])

        ok_cancel = agent_notify.handle_hook_payload(
            "antigravity",
            {
                "cwd": "/tmp/demo-web-app",
                "terminationReason": "USER_CANCELED",
                "fullyIdle": True,
                "lastUserInput": "Cancelled task",
            },
            store=store,
            opener=fake_open,
            rules=DEMO_RULES,
        )
        self.assertFalse(ok_cancel)
        self.assertEqual(len(sent), 1)


if __name__ == "__main__":
    unittest.main()
