#!/usr/bin/env python3
"""Typing indicator tests: sendChatAction instead of thinking message."""
import importlib.util
import json
import os
import pathlib
import shutil
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
TMP = pathlib.Path(tempfile.mkdtemp(prefix="bridge-typing-test-"))
for name in ("daemon.py", "bridge_config.py", "fast_path.py", "delivery_intent.py"):
    shutil.copy(ROOT / name, TMP / name)
(TMP / "config.json").write_text(json.dumps({
    "allowed_user_ids": [111], "allowed_chat_ids": [],
    "bot_token": "123456:TESTTOKEN", "attachment_root": "outbox"}))
os.environ.pop("TELEGRAM_BOT_TOKEN", None)
sys.path.insert(0, str(TMP))
spec = importlib.util.spec_from_file_location("daemon_typing",
                                              TMP / "daemon.py")
d = importlib.util.module_from_spec(spec)
spec.loader.exec_module(d)
import bridge_config as bc


class TypingIndicatorTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self._api = d.api
        d.api = lambda method, payload=None, timeout=30: (
            self.calls.append((method, payload)) or {"ok": True})
        d._typing_active.clear()

    def tearDown(self):
        d.api = self._api
        d._typing_active.clear()
        d.CFG["thinking_indicator"] = "typing"

    def test_default_is_typing(self):
        self.assertEqual(bc.DEFAULTS["thinking_indicator"], "typing")

    def test_typing_sends_chat_action_not_message(self):
        # No immediate action (grace period); once due, the renewal
        # loop sends sendChatAction, never a thinking message.
        d.send_thinking("r1", 42)
        self.assertEqual(self.calls, [])
        self.assertIn("r1", d._typing_active)
        due = d._typing_due_targets(
            now=d._typing_active["r1"]["since"]
            + d._TYPING_GRACE_SECONDS + 0.1)
        self.assertEqual(list(due), [(42, None, None)])
        d._send_typing(42)
        self.assertEqual(self.calls[0][0], "sendChatAction")
        self.assertEqual(self.calls[0][1]["action"], "typing")

    def test_no_typing_when_reply_already_queued(self):
        # Regression: typing must not renew after the reply is queued
        # for delivery, or it stays visible after the answer.
        d.send_thinking("r2", 42)
        replies = d.QUEUE / "replies"
        replies.mkdir(parents=True, exist_ok=True)
        (replies / "r2.json").write_text("{}", encoding="utf-8")
        try:
            due = d._typing_due_targets(
                now=d._typing_active["r2"]["since"] + 60)
            self.assertEqual(due, {})
            self.assertNotIn("r2", d._typing_active)
        finally:
            (replies / "r2.json").unlink(missing_ok=True)

    def test_renewal_spacing(self):
        d.send_thinking("r3", 42)
        entry = d._typing_active["r3"]
        entry["last_sent"] = entry["since"] + d._TYPING_GRACE_SECONDS
        due = d._typing_due_targets(now=entry["last_sent"] + 1)
        self.assertEqual(due, {})
        due = d._typing_due_targets(
            now=entry["last_sent"] + d._TYPING_RENEW_SECONDS + 0.1)
        self.assertEqual(list(due), [(42, None, None)])

    def test_clear_stops_renewal_without_delete(self):
        d.send_thinking("r1", 42)
        d.clear_thinking("r1")
        self.assertNotIn("r1", d._typing_active)
        self.assertFalse(any(m == "deleteMessage" for m, _ in self.calls))

    def test_off_sends_nothing(self):
        d.CFG["thinking_indicator"] = "off"
        d.send_thinking("r1", 42)
        self.assertEqual(self.calls, [])

    def test_invalid_indicator_rejected(self):
        cfg = dict(bc.DEFAULTS)
        cfg.update({"allowed_user_ids": [1],
                    "thinking_indicator": "bogus"})
        self.assertTrue(any("thinking_indicator" in e
                            for e in bc.config_errors(cfg)))


if __name__ == "__main__":
    unittest.main()
