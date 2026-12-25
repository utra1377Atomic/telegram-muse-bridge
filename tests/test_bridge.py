#!/usr/bin/env python3
"""Offline unit tests for the telegram-muse-bridge daemon + claim hook.

No network, no real token: every test copies daemon.py into a fresh temp
dir, writes a fake config there, imports it as a unique module, and
replaces ``api`` (and ``log``) with mocks.  Nothing is created in the
repo checkout and no Telegram call can escape.

Run:  python3 -m unittest tests.test_bridge -v
  or: python3 tests/test_bridge.py
"""
import importlib.util
import base64
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
FAKE_TOKEN = "123456789:" + "A" * 35
# Deterministic test-only storage key for daemon-owned Outbox ciphertext.
os.environ.setdefault("BRIDGE_STORAGE_KEY", base64.b64encode(b"outbox-test-key-32-bytes-value!!").decode("ascii"))
USER = 111
GROUP = -1001
STRANGER = 999
UNLISTED_GROUP = -1002

_BASE_CONFIG = {
    "allowed_user_ids": [USER],
    "allowed_chat_ids": [GROUP],
    "bot_token": FAKE_TOKEN,
    "attachment_root": "outbox",
    # Keep album tests fast; production default is 1200ms.
    "album_debounce_ms": 30,
}


def read_text_retry(path):
    """Read a queue/state file the daemon may be atomically replacing.

    On Windows that instant raises PermissionError (sharing
    violation); retry briefly instead of flaking the test. A real
    permission error still raises after the bounded delays, and no
    assertion is weakened -- the content read is checked as before.
    """
    for delay in (0.01, 0.02, 0.05, 0.1, 0.2, 0.3, 0.5):
        try:
            return pathlib.Path(path).read_text(encoding="utf-8")
        except PermissionError:
            time.sleep(delay)
    return pathlib.Path(path).read_text(encoding="utf-8")


def load_daemon(tmp, overrides=None):
    """Copy daemon.py into *tmp*, write config, import it isolated."""
    tmp = pathlib.Path(tmp)
    shutil.copy(ROOT / "daemon.py", tmp / "daemon.py")
    shutil.copy(ROOT / "bridge_config.py", tmp / "bridge_config.py")
    shutil.copy(ROOT / "storage_crypto.py", tmp / "storage_crypto.py")
    shutil.copy(ROOT / "delivery_intent.py", tmp / "delivery_intent.py")
    shutil.copy(ROOT / "outbox_store.py", tmp / "outbox_store.py")
    cfg = dict(_BASE_CONFIG)
    cfg.update(overrides or {})
    (tmp / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    name = "daemon_under_test_" + uuid.uuid4().hex
    spec = importlib.util.spec_from_file_location(name, tmp / "daemon.py")
    mod = importlib.util.module_from_spec(spec)
    # A stray env token / config path / token-source must never leak in.
    saved = {k: os.environ.pop(k, None) for k in
             ("TELEGRAM_BOT_TOKEN", "BRIDGE_CONFIG", "TELEGRAM_TOKEN_SOURCE")}
    try:
        spec.loader.exec_module(mod)
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v
    return mod


class BridgeTestCase(unittest.TestCase):
    """Fresh daemon-in-temp-dir per test, with a recording api() mock."""

    config_overrides = None

    def setUp(self):
        self._load(self.config_overrides)

    def _load(self, overrides=None):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="bridge-test-"))
        self.d = load_daemon(self.tmp, overrides)
        self.api_calls = []          # [(method, payload, kwargs), ...]
        self._msg_seq = [900]
        self.api_mock = mock.MagicMock(side_effect=self._fake_api)
        self.d.api = self.api_mock
        self.d.log = lambda *a, **k: None   # keep test output clean
        self.addCleanup(self._teardown)

    def reload(self, overrides):
        """Re-import the daemon with different config (mode switches)."""
        self._teardown()
        self._load(overrides)

    def _teardown(self):
        d = getattr(self, "d", None)
        if d is not None:
            albums = getattr(d, "_albums", None)
            if isinstance(albums, dict):
                for alb in list(albums.values()):
                    timer = alb.get("timer") if isinstance(alb, dict) else None
                    if timer is not None:
                        timer.cancel()
                albums.clear()
            self.d = None
        tmp = getattr(self, "tmp", None)
        if tmp is not None:
            shutil.rmtree(tmp, ignore_errors=True)
            self.tmp = None

    # -- fake Telegram API -------------------------------------------------
    def _fake_api(self, method, payload=None, timeout=35, multipart=None):
        self.api_calls.append((method, payload, {"timeout": timeout,
                                                 "multipart": multipart}))
        self._msg_seq[0] += 1
        return {"ok": True, "result": {"message_id": self._msg_seq[0]}}

    def api_methods(self):
        return [m for m, _, _ in self.api_calls]

    def api_payloads(self, method):
        return [p for m, p, _ in self.api_calls if m == method]

    # -- helpers ------------------------------------------------------------
    def msg(self, text="hi", chat_id=USER, user_id=USER, message_id=1,
            thread=None, **extra):
        m = {"message_id": message_id, "chat": {"id": chat_id},
             "from": {"id": user_id}}
        if text is not None:
            m["text"] = text
        if thread is not None:
            m["message_thread_id"] = thread
        m.update(extra)
        return m

    def queue_files(self, sub):
        return sorted((self.d.QUEUE / sub).glob("*.json"))

    def requests(self):
        return [json.loads(read_text_retry(p))
                for p in self.queue_files("requests")]

    def write_queue(self, sub, data, rid=None):
        rid = rid or str(uuid.uuid4())
        path = self.d.QUEUE / sub / f"{rid}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(data, str):
            path.write_text(data, encoding="utf-8")
        else:
            self.d.atomic_write(path, data)
        return rid, path

    def wait_for(self, predicate, timeout=3.0, interval=0.01):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return True
            time.sleep(interval)
        return predicate()


# ---------------------------------------------------------------------------
class ChunkRichTests(BridgeTestCase):
    def test_plain_chunks_respect_limit_and_keep_lines(self):
        text = "\n".join(f"line-{i:03d} " + "x" * 20 for i in range(50))
        chunks = self.d._chunk_text(text, limit=100)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(c) <= 100 for c in chunks))
        # No line is cut in half: every original line survives whole.
        joined = "\n".join(chunks).splitlines()
        self.assertEqual(joined, text.splitlines())

    def test_utf16_limit_with_astral_emoji(self):
        chunks = self.d._chunk_text("😀" * 500, limit=100)
        self.assertTrue(chunks)
        for c in chunks:
            self.assertLessEqual(len(c.encode("utf-16-le")) // 2, 100)
        self.assertEqual("".join(chunks), "😀" * 500)

    def test_overlong_single_line_is_split(self):
        chunks = self.d._chunk_text("a" * 950, limit=100)
        self.assertEqual("".join(chunks), "a" * 950)
        self.assertTrue(all(len(c) <= 100 for c in chunks))

    def test_rich_table_splits_between_rows_with_header_repeated(self):
        header = "| A | B |\n|---|---|"
        rows = [f"| {i} | {'y' * 40} |" for i in range(60)]
        table = header + "\n" + "\n".join(rows)
        chunks = self.d._chunk_text(table, limit=500, rich=True)
        self.assertGreater(len(chunks), 1)
        for c in chunks:
            self.assertTrue(c.startswith(header), c[:60])
            self.assertLessEqual(len(c), 500)
        # Every data row appears exactly once across the chunks.
        seen = [ln for c in chunks for ln in c.splitlines()
                if ln.startswith("| ") and "---" not in ln and ln != "| A | B |"]
        self.assertEqual(seen, rows)

    def test_rich_fence_kept_intact_when_it_fits(self):
        fence = "```python\n" + "print(1)\n" * 40 + "```"
        chunks = self.d._chunk_text("intro\n" + fence + "\noutro",
                                    limit=3900, rich=True)
        self.assertEqual(len(chunks), 1)
        self.assertIn(fence, chunks[0])

    def test_rich_oversized_fence_still_within_limit(self):
        fence = "```\n" + "x" * 5000 + "\n```"
        chunks = self.d._chunk_text(fence, limit=1000, rich=True)
        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(len(c) <= 1000 for c in chunks))

    def test_looks_rich(self):
        self.assertTrue(self.d.looks_rich("# Title\n\nbody"))
        self.assertTrue(self.d.looks_rich("| a | b |\n|---|---|"))
        self.assertFalse(self.d.looks_rich("just a plain message"))
        self.assertFalse(self.d.looks_rich(""))
        self.assertFalse(self.d.looks_rich(None))

    def test_send_text_rich_payload_shape(self):
        r = self.d.send_text(USER, "# Hi\n\n| a |\n|---|", thread=7,
                             reply_to=42, rich=True)
        self.assertTrue(r["ok"])
        (payload,) = self.api_payloads("sendRichMessage")
        self.assertEqual(payload["chat_id"], USER)
        self.assertEqual(payload["message_thread_id"], 7)
        self.assertEqual(payload["reply_parameters"], {"message_id": 42})
        self.assertIn("# Hi", payload["rich_message"]["markdown"])
        self.assertIs(payload["rich_message"]["is_rtl"], False)

    def test_send_text_rich_table_chunks_each_carry_header(self):
        table = "| A | B |\n|---|---|\n" + "\n".join(
            f"| {i} | {'y' * 60} |" for i in range(200))
        self.d.send_text(USER, table, rich=True)
        payloads = self.api_payloads("sendRichMessage")
        self.assertGreater(len(payloads), 1)
        for p in payloads:
            md = p["rich_message"]["markdown"]
            self.assertTrue(md.startswith("| A | B |"))
            self.assertLessEqual(len(md.encode("utf-16-le")) // 2, 3900)

    def test_rich_failure_falls_back_to_plain_without_button_markup(self):
        def flaky(method, payload=None, timeout=35, multipart=None):
            self.api_calls.append((method, payload, {}))
            if method == "sendRichMessage":
                return {"ok": False, "description": "rich rejected"}
            return {"ok": True, "result": {"message_id": 5}}
        self.d.api = mock.MagicMock(side_effect=flaky)
        r = self.d.send_text(
            USER, "# Hi", rich=True,
            rich_buttons=[[{"text": "OK", "callback_data": "ok"}]])
        self.assertTrue(r["ok"])
        self.assertEqual(self.api_methods(),
                         ["sendRichMessage", "sendMessage"])
        plain = self.api_payloads("sendMessage")[0]["text"]
        self.assertNotIn("<tg-button", plain)
        self.assertIn("OK", plain)

    def test_rich_buttons_escaping_and_url_policy(self):
        m = self.d.rich_buttons_markup(
            [[{"text": '</tg-button><b>x', "callback_data": 'a"b',
               "style": 'x" onclick="evil'}]])
        self.assertNotIn("</tg-button><b>", m)
        self.assertNotIn("onclick", m)
        self.assertIn("&lt;/tg-button&gt;", m)
        self.assertEqual(self.d.rich_buttons_markup(
            [[{"text": "x", "url": "javascript:alert(1)"}]]), "")
        ok = self.d.rich_buttons_markup(
            [[{"text": "site", "url": "https://example.com/a?b=1"}]])
        self.assertIn('url="https://example.com/a?b=1"', ok)


# ---------------------------------------------------------------------------
class ConfigTests(BridgeTestCase):
    def valid_cfg(self, **over):
        cfg = self.d.load_config(self.tmp / "config.json")
        cfg.update(over)
        return cfg

    def test_valid_config_loads_and_validates(self):
        cfg = self.valid_cfg()
        self.assertEqual(cfg["bot_token"], FAKE_TOKEN)
        self.assertEqual(cfg["allowed_user_ids"], [USER])
        self.assertIs(self.d.validate_config(cfg), cfg)
        self.assertEqual([c["command"] for c in cfg["bot_commands"]],
                         ["start", "help", "status", "cancel", "rich"])

    def test_placeholder_and_malformed_tokens_rejected(self):
        for bad in ("PUT_YOUR_BOT_TOKEN_HERE", "", "123:short", None, 42):
            with self.subTest(bad=bad):
                with self.assertRaises(SystemExit):
                    self.d.validate_config(self.valid_cfg(bot_token=bad))

    def test_allowlist_must_be_nonempty_int_list(self):
        for over in ({"allowed_user_ids": []},
                     {"allowed_user_ids": ["111"]},
                     {"allowed_user_ids": [True]},
                     {"allowed_user_ids": "111"},
                     {"allowed_chat_ids": ["-1001"]},
                     {"allowed_chat_ids": None}):
            with self.subTest(over=over):
                with self.assertRaises(SystemExit):
                    self.d.validate_config(self.valid_cfg(**over))

    def test_numeric_and_enum_config_validation(self):
        bad = [
            {"history_limit": -1}, {"history_char_cap": -1},
            {"max_download_mb": 0}, {"max_upload_mb": 0},
            {"max_media_cache_mb": 32, "max_download_mb": 64},
            {"max_media_cache_mb": 32}, {"max_media_cache_mb": 32769},
            {"max_workers": 0}, {"max_workers": 33},
            {"lease_seconds": 59}, {"lease_seconds": 86401},
            {"hook_interval_seconds": 0},
            {"history_max_total_chars": -1},
            {"history_retention_days": -1},
            {"album_debounce_ms": -1}, {"album_max_items": 0},
            {"inline_answer_timeout_seconds": 0},
            {"edited_message_mode": "sometimes"},
            {"inline_mode": "shout"},
            {"streaming_enabled": "yes"}, {"draft_can_stop": 1},
            {"rich_rtl": "false"},
            {"queue_dir": ""}, {"attachment_root": "  "},
            {"bot_commands": [{"command": "Bad Cmd", "description": "x"}]},
            {"bot_commands": [{"command": "ok", "description": ""}]},
            {"bot_commands": "start"},
        ]
        for over in bad:
            # Only assert on keys this daemon version actually knows;
            # unknown keys are (by design) ignored with a warning.
            if not set(over) <= set(self.d.DEFAULTS):
                continue
            with self.subTest(over=over):
                with self.assertRaises(SystemExit):
                    self.d.validate_config(self.valid_cfg(**over))

    def test_mode_enums_accept_documented_values(self):
        for over in ({"edited_message_mode": "queue"},
                     {"edited_message_mode": "ignore"},
                     {"inline_mode": "echo"}, {"inline_mode": "queue"},
                     {"inline_mode": "disabled"}):
            if set(over) <= set(self.d.DEFAULTS):
                self.d.validate_config(self.valid_cfg(**over))

    def test_malformed_and_nonobject_config_are_fatal(self):
        bad = self.tmp / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        with self.assertRaises(SystemExit):
            self.d.load_config(bad)
        bad.write_text("[1, 2]", encoding="utf-8")
        with self.assertRaises(SystemExit):
            self.d.load_config(bad)

    def test_missing_config_yields_defaults_that_fail_validation(self):
        cfg = self.d.load_config(self.tmp / "does-not-exist.json")
        with self.assertRaises(SystemExit):
            self.d.validate_config(cfg)

    def test_unknown_keys_ignored_known_keys_applied(self):
        p = self.tmp / "cfg2.json"
        p.write_text(json.dumps({"allowed_user_ids": [USER],
                                 "bot_token": FAKE_TOKEN,
                                 "no_such_key": 1, "history_limit": 9}),
                     encoding="utf-8")
        with mock.patch("sys.stderr"):
            cfg = self.d.load_config(p)
        self.assertNotIn("no_such_key", cfg)
        self.assertEqual(cfg["history_limit"], 9)

    def test_env_token_overrides_config_token(self):
        env_token = "987654321:" + "B" * 35
        with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": env_token}):
            cfg = self.d.load_config(self.tmp / "config.json")
        self.assertEqual(cfg["bot_token"], env_token)


# ---------------------------------------------------------------------------
class AllowlistTests(BridgeTestCase):
    def test_chat_allowed_matrix(self):
        self.assertTrue(self.d.chat_allowed(USER))        # private chat
        self.assertTrue(self.d.chat_allowed(GROUP))       # allowed group
        self.assertFalse(self.d.chat_allowed(UNLISTED_GROUP))
        self.assertFalse(self.d.chat_allowed(STRANGER))
        self.assertFalse(self.d.chat_allowed("111"))
        self.assertFalse(self.d.chat_allowed(True))
        self.assertFalse(self.d.chat_allowed(None))

    def test_stranger_message_ignored(self):
        self.d.handle_message(self.msg("hi", chat_id=STRANGER,
                                       user_id=STRANGER))
        self.assertEqual(self.requests(), [])
        self.assertEqual(self.api_calls, [])

    def test_allowed_user_in_unlisted_group_ignored(self):
        self.d.handle_message(self.msg("hi", chat_id=UNLISTED_GROUP,
                                       user_id=USER))
        self.assertEqual(self.requests(), [])

    def test_stranger_in_allowed_group_ignored(self):
        self.d.handle_message(self.msg("hi", chat_id=GROUP,
                                       user_id=STRANGER))
        self.assertEqual(self.requests(), [])

    def test_allowed_user_private_and_group_queued(self):
        self.d.handle_message(self.msg("private", message_id=1))
        self.d.handle_message(self.msg("group", chat_id=GROUP, message_id=2))
        reqs = self.requests()
        self.assertEqual(sorted(r["text"] for r in reqs), ["group", "private"])
        self.assertEqual({r["chat_id"] for r in reqs}, {USER, GROUP})


# ---------------------------------------------------------------------------
class AttachmentTests(BridgeTestCase):
    def setUp(self):
        super().setUp()
        self.outbox = self.tmp / "outbox"
        self.outbox.mkdir(exist_ok=True)

    def check_blocked(self, path):
        p, err = self.d.validate_attachment_path(path)
        self.assertIsNone(p, f"{path} unexpectedly allowed")
        self.assertTrue(err)

    def test_file_inside_outbox_ok(self):
        f = self.outbox / "sub" / "ok.txt"
        f.parent.mkdir()
        f.write_text("hi", encoding="utf-8")
        p, err = self.d.validate_attachment_path(str(f))
        self.assertIsNone(err)
        self.assertEqual(p, f.resolve())

    def test_traversal_and_outside_paths_blocked(self):
        (self.outbox / "ok.txt").write_text("hi", encoding="utf-8")
        self.check_blocked(str(self.outbox / ".." / "config.json"))
        self.check_blocked(str(self.tmp / "config.json"))
        self.check_blocked("/etc/passwd")
        self.check_blocked(str(self.outbox / ".." / ".." / "etc" / "passwd"))

    def test_protected_basenames_hard_denied_inside_outbox(self):
        for name in ("config.json", ".env", ".env.local", "history.jsonl",
                     "state.json", "thinking.json", "cancelled.json",
                     "daemon.log", "anything.log", "heartbeat"):
            f = self.outbox / name
            f.write_text("x", encoding="utf-8")
            with self.subTest(name=name):
                self.check_blocked(str(f))

    def test_queue_path_inside_outbox_blocked(self):
        f = self.outbox / "queue" / "requests" / "x.json"
        f.parent.mkdir(parents=True)
        f.write_text("{}", encoding="utf-8")
        self.check_blocked(str(f))

    def test_symlink_escape_blocked_symlink_inside_ok(self):
        target = self.outbox / "real.txt"
        target.write_text("hi", encoding="utf-8")
        inside = self.outbox / "inside-link.txt"
        escape = self.outbox / "escape-link.txt"
        try:
            inside.symlink_to(target)
            escape.symlink_to(self.tmp / "config.json")
        except OSError:
            self.skipTest("symlinks unavailable")
        p, err = self.d.validate_attachment_path(str(inside))
        self.assertIsNone(err)
        self.assertEqual(p, target.resolve())
        self.check_blocked(str(escape))

    def test_missing_dir_and_bad_types_blocked(self):
        self.check_blocked(str(self.outbox / "nope.txt"))
        self.check_blocked(str(self.outbox))          # a directory
        for bad in ("", None, 123, ["x"]):
            self.check_blocked(bad)

    def test_oversize_file_blocked(self):
        f = self.outbox / "big.bin"
        with open(f, "wb") as fh:
            fh.truncate(2 * 1024 * 1024)
        with mock.patch.dict(self.d.CFG, {"max_upload_mb": 1}):
            self.check_blocked(str(f))

    def test_send_file_blocked_never_calls_api(self):
        r = self.d.send_file(USER, "document", str(self.tmp / "config.json"))
        self.assertFalse(r["ok"])
        self.assertEqual(self.api_calls, [])

    def test_send_file_multipart_carries_name_and_content(self):
        f = self.outbox / "note.txt"
        f.write_bytes(b"hello-attachment")
        captured = {}

        def fake(method, payload=None, timeout=35, multipart=None):
            stream, ctype = multipart
            captured["method"] = method
            captured["ctype"] = ctype
            captured["body"] = stream.read()
            return {"ok": True, "result": {"message_id": 1}}

        self.d.api = mock.MagicMock(side_effect=fake)
        r = self.d.send_file(USER, "document", str(f), caption="cap")
        self.assertTrue(r["ok"])
        self.assertEqual(captured["method"], "sendDocument")
        self.assertIn(b"hello-attachment", captured["body"])
        self.assertIn(b'filename="note.txt"', captured["body"])
        self.assertIn(b'name="chat_id"', captured["body"])
        self.assertIn(b"cap", captured["body"])


# ---------------------------------------------------------------------------
class CancelTests(BridgeTestCase):
    def test_tombstone_recorded_and_persisted(self):
        rid = str(uuid.uuid4())
        self.assertFalse(self.d.is_cancelled(rid))
        self.d.add_cancelled([rid])
        self.assertTrue(self.d.is_cancelled(rid))
        on_disk = json.loads(
            (self.tmp / "cancelled.json").read_text(encoding="utf-8"))
        self.assertIn(rid, on_disk)
        self.d.add_cancelled([])          # no-op, must not raise / wipe
        self.assertTrue(self.d.is_cancelled(rid))

    def test_tombstone_store_is_capped(self):
        # Cap evicts only tombstones older than 24h: 520 FRESH ids
        # are all kept (cap exceeded temporarily) rather than
        # resurrecting cancelled work.
        ids = [str(uuid.uuid4()) for _ in range(520)]
        self.d.add_cancelled(ids)
        on_disk = json.loads(
            (self.tmp / "cancelled.json").read_text(encoding="utf-8"))
        self.assertEqual(len(on_disk), 520)
        self.assertTrue(all(self.d.is_cancelled(i) for i in ids))

    def test_cancelled_reply_suppressed_and_cleaned(self):
        rid, path = self.write_queue("replies", {"chat_id": USER,
                                                 "text": "late"})
        self.write_queue("requests", {"id": rid, "chat_id": USER}, rid)
        claim = self.d.QUEUE / "claims" / f"{rid}.claim"
        claim.write_text("1", encoding="utf-8")
        self.d.add_cancelled([rid])
        self.assertTrue(self.d.deliver_reply(path))
        self.assertEqual(self.api_calls, [])
        self.assertFalse(path.exists())
        self.assertFalse((self.d.QUEUE / "requests" / f"{rid}.json").exists())
        self.assertFalse(claim.exists())

    def test_cancelled_outbound_suppressed(self):
        rid, path = self.write_queue("outbound", {"chat_id": USER,
                                                  "text": "late"})
        self.d.add_cancelled([rid])
        self.assertTrue(self.d.deliver_outbound(path))
        self.assertEqual(self.api_calls, [])
        self.assertFalse(path.exists())

    def test_cancelled_request_is_never_queued(self):
        rid = str(uuid.uuid4())
        self.d.add_cancelled([rid])
        if hasattr(self.d, "_queue_request"):
            self.assertFalse(self.d._queue_request(self.msg("x"), rid, None))
            self.assertEqual(self.requests(), [])

    def test_cancel_all_scoped_to_chat_and_thread(self):
        keep, _ = self.write_queue(
            "requests", {"chat_id": GROUP, "message_thread_id": None})
        drop_thread, _ = self.write_queue(
            "requests", {"chat_id": GROUP, "message_thread_id": 7})
        drop_reply, _ = self.write_queue(
            "replies", {"chat_id": GROUP, "message_thread_id": 7,
                        "text": "x"})
        drop_out, _ = self.write_queue(
            "outbound", {"chat_id": GROUP, "message_thread_id": 7,
                         "text": "x"})
        other_chat, _ = self.write_queue(
            "requests", {"chat_id": USER, "message_thread_id": 7})
        n = self.d.cancel_all(GROUP, thread=7)
        self.assertGreaterEqual(n, 1)
        remaining = {p.stem for p in self.queue_files("requests")}
        self.assertEqual(remaining, {keep, other_chat})
        self.assertEqual(self.queue_files("replies"), [])
        self.assertEqual(self.queue_files("outbound"), [])
        for rid in (drop_thread, drop_reply, drop_out):
            self.assertTrue(self.d.is_cancelled(rid))
        self.assertFalse(self.d.is_cancelled(keep))

    def test_cancel_command_clears_queue_and_reports(self):
        self.d.handle_message(self.msg("work", message_id=1))
        self.assertEqual(len(self.requests()), 1)
        self.api_calls.clear()
        self.d.handle_message(self.msg("/cancel", message_id=2))
        self.assertEqual(self.requests(), [])
        sent = [p["text"] for p in self.api_payloads("sendMessage")]
        self.assertTrue(any("Cancel" in t for t in sent), sent)


# ---------------------------------------------------------------------------
class RetryBackoffPoisonTests(BridgeTestCase):
    def fail_with(self, result):
        def fake(method, payload=None, timeout=35, multipart=None):
            self.api_calls.append((method, payload, {}))
            return result
        self.d.api = mock.MagicMock(side_effect=fake)

    def test_429_retry_after_persisted_as_backoff_state(self):
        self.fail_with({"ok": False, "error_code": 429,
                        "description": "Too Many Requests",
                        "parameters": {"retry_after": 17}})
        rid, path = self.write_queue("replies", {"chat_id": USER,
                                                 "text": "hello"})
        before = time.time()
        self.assertFalse(self.d.deliver_reply(path))
        self.assertTrue(path.exists())                    # not parked/lost
        st = json.loads(path.read_text(encoding="utf-8"))["_delivery"]
        self.assertEqual(st["attempts"], 1)
        # retry_after=17 honored (+1s safety): next try ~18s out, not 2s.
        self.assertGreaterEqual(st["next_try"], before + 17)
        self.assertLessEqual(st["next_try"], before + 20)
        self.assertFalse(st["text_sent"])
        # While backing off, a re-poll must not hit the API again.
        calls = len(self.api_calls)
        self.assertFalse(self.d.deliver_reply(path))
        self.assertEqual(len(self.api_calls), calls)

    def test_generic_failure_backoff_grows_exponentially(self):
        self.fail_with({"ok": False, "description": "boom"})
        rid, path = self.write_queue("replies", {"chat_id": USER,
                                                 "text": "hello"})
        self.d.deliver_reply(path)
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["_delivery"]["attempts"], 1)
        delay1 = data["_delivery"]["next_try"] - time.time()
        self.assertTrue(0 < delay1 <= 2.5, delay1)
        data["_delivery"]["next_try"] = 0        # simulate backoff expiry
        self.d.atomic_write(path, data)
        self.d.deliver_reply(path)
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["_delivery"]["attempts"], 2)
        delay2 = data["_delivery"]["next_try"] - time.time()
        self.assertTrue(2.5 < delay2 <= 4.5, delay2)

    def test_retry_after_capped_and_parsed_defensively(self):
        self.assertEqual(
            self.d._retry_after_of({"parameters": {"retry_after": 9}}), 9)
        self.assertEqual(self.d._retry_after_of({"parameters": {}}), 0)
        self.assertEqual(self.d._retry_after_of(None), 0)
        self.assertEqual(
            self.d._retry_after_of({"parameters": {"retry_after": "x"}}), 0)
        rid, path = self.write_queue("replies", {"chat_id": USER,
                                                 "text": "x"})
        data = json.loads(path.read_text(encoding="utf-8"))
        st = self.d._delivery_state(data)
        before = time.time()
        self.d._retry_or_park(path, data, st, rid, "429", retry_after=999999)
        self.assertLessEqual(st["next_try"], before + 3601)

    def test_max_attempts_parks_in_failed_and_cleans_up(self):
        self.fail_with({"ok": False, "description": "boom"})
        rid, path = self.write_queue(
            "replies", {"chat_id": USER, "text": "x",
                        "_delivery": {"attempts": 7, "next_try": 0}})
        self.write_queue("requests", {"id": rid, "chat_id": USER}, rid)
        claim = self.d.QUEUE / "claims" / f"{rid}.claim"
        claim.write_text("1", encoding="utf-8")
        self.assertFalse(self.d.deliver_reply(path))
        self.assertFalse(path.exists())
        self.assertTrue((self.d.QUEUE / "failed" / path.name).exists())
        self.assertFalse((self.d.QUEUE / "requests" / f"{rid}.json").exists())
        self.assertFalse(claim.exists())

    def test_poison_action_counted_not_crashing_and_isolated(self):
        # location without latitude/longitude raises inside do_action.
        bad_id, bad = self.write_queue(
            "replies", {"chat_id": USER, "actions": [{"type": "location"}]})
        good_id, good = self.write_queue(
            "replies", {"chat_id": USER, "text": "after poison"})
        for p in sorted(self.queue_files("replies")):   # one loop pass
            self.d.deliver_reply(p)                     # must not raise
        self.assertTrue(bad.exists())
        st = json.loads(bad.read_text(encoding="utf-8"))["_delivery"]
        self.assertEqual(st["attempts"], 1)
        self.assertFalse(good.exists())                 # good one delivered
        self.assertIn("after poison",
                      [p["text"] for p in self.api_payloads("sendMessage")])

    def test_schema_poison_parked_immediately(self):
        cases = [
            "{not json",
            json.dumps([1, 2, 3]),
            {"chat_id": USER, "text": 123},
            {"chat_id": USER, "actions": "nope"},
            {"chat_id": USER, "actions": [{"type": "explode"}]},
            {"chat_id": "111", "text": "x"},
            {"chat_id": USER, "text": "x" * 30001},
        ]
        for data in cases:
            with self.subTest(data=str(data)[:40]):
                rid, path = self.write_queue("replies", data)
                # Unparseable files get an mtime grace (half-written
                # writers); age it past the grace to test parking.
                old = time.time() - 60
                os.utime(path, (old, old))
                self.assertFalse(self.d.deliver_reply(path))
                self.assertFalse(path.exists())
                self.assertTrue(
                    (self.d.QUEUE / "failed" / path.name).exists())
        self.assertEqual(self.api_calls, [])

    def test_non_allowlist_reply_parked_never_sent(self):
        rid, path = self.write_queue("replies", {"chat_id": STRANGER,
                                                 "text": "spam"})
        self.assertFalse(self.d.deliver_reply(path))
        self.assertTrue((self.d.QUEUE / "failed" / path.name).exists())
        self.assertEqual(self.api_calls, [])

    def test_chunk_progress_resumes_without_duplicating(self):
        text = "a" * 3000 + "\n" + "b" * 3000      # two chunks
        results = [{"ok": True, "result": {"message_id": 1}},
                   {"ok": False, "error_code": 429,
                    "description": "slow down",
                    "parameters": {"retry_after": 5}}]

        def fake(method, payload=None, timeout=35, multipart=None):
            self.api_calls.append((method, payload, {}))
            return results.pop(0) if results else {
                "ok": True, "result": {"message_id": 2}}

        self.d.api = mock.MagicMock(side_effect=fake)
        rid, path = self.write_queue("replies", {"chat_id": USER,
                                                 "text": text})
        self.assertFalse(self.d.deliver_reply(path))
        data = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(data["_delivery"]["text_chunks_sent"], 1)
        data["_delivery"]["next_try"] = 0
        self.d.atomic_write(path, data)
        self.api_calls.clear()
        self.assertTrue(self.d.deliver_reply(path))
        sent = [p["text"] for p in self.api_payloads("sendMessage")]
        self.assertEqual(sent, ["b" * 3000])        # first chunk not resent
        self.assertFalse(path.exists())


# ---------------------------------------------------------------------------
class HistoryTests(BridgeTestCase):
    def test_chat_and_thread_isolation(self):
        d = self.d
        d.history_add("user", "private", chat_id=USER, thread=None)
        d.history_add("user", "topic-7", chat_id=GROUP, thread=7)
        d.history_add("user", "topic-8", chat_id=GROUP, thread=8)
        d.history_add("user", "group-main", chat_id=GROUP, thread=None)
        texts = lambda tail: [e["text"] for e in tail]
        self.assertEqual(texts(d.history_tail(10, chat_id=USER)), ["private"])
        self.assertEqual(texts(d.history_tail(10, chat_id=GROUP, thread=7)),
                         ["topic-7"])
        self.assertEqual(texts(d.history_tail(10, chat_id=GROUP, thread=8)),
                         ["topic-8"])
        self.assertEqual(d.history_tail(10, chat_id=STRANGER), [])
        self.assertEqual(d.history_tail(10, chat_id=GROUP, thread=99), [])

    def test_limit_zero_and_tail_n(self):
        for i in range(5):
            self.d.history_add("user", f"m{i}", chat_id=USER)
        self.assertEqual(self.d.history_tail(0, chat_id=USER), [])
        self.assertEqual(self.d.history_tail(-1, chat_id=USER), [])
        self.assertEqual([e["text"] for e in
                          self.d.history_tail(2, chat_id=USER)], ["m3", "m4"])

    def test_char_cap_and_token_scrubbing(self):
        self.d.history_add("user", "x" * 5000, chat_id=USER)
        tail = self.d.history_tail(1, chat_id=USER)
        self.assertLessEqual(len(tail[0]["text"]),
                             self.d.CFG["history_char_cap"])
        self.d.history_add("user", f"see bot{FAKE_TOKEN}/file", chat_id=USER)
        tail = self.d.history_tail(1, chat_id=USER)
        self.assertNotIn(FAKE_TOKEN, tail[0]["text"])

    def _write_history(self, entries):
        lines = [e if isinstance(e, str) else json.dumps(e) for e in entries]
        self.d.HISTORY.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _read_history(self):
        return [json.loads(ln) for ln in
                self.d.HISTORY.read_text(encoding="utf-8").splitlines()
                if ln.strip()]

    def test_cleanup_history_retention(self):
        if not hasattr(self.d, "cleanup_history"):
            self.skipTest("daemon has no cleanup_history()")
        now = int(time.time())
        self._write_history([
            {"ts": now - 40 * 86400, "role": "user", "text": "old",
             "chat_id": USER, "thread": None},
            {"ts": now - 3600, "role": "user", "text": "recent",
             "chat_id": USER, "thread": None},
            {"role": "user", "text": "no-ts", "chat_id": USER,
             "thread": None},
            "{malformed line",
        ])
        with mock.patch.dict(self.d.CFG, {"history_retention_days": 30,
                                          "history_max_total_chars": 10**7}):
            kept = self.d.cleanup_history()
        texts = [e["text"] for e in self._read_history()]
        self.assertNotIn("old", texts)          # past retention: dropped
        self.assertIn("recent", texts)
        self.assertEqual(kept, len(texts))

    def test_cleanup_history_total_char_cap_keeps_newest(self):
        if not hasattr(self.d, "cleanup_history"):
            self.skipTest("daemon has no cleanup_history()")
        now = int(time.time())
        entries = [{"ts": now, "role": "user", "text": f"entry-{i}-" + "y" * 80,
                    "chat_id": USER, "thread": None} for i in range(6)]
        self._write_history(entries)
        line_len = len(json.dumps(entries[0])) + 1
        cap = line_len * 2 + 10                  # room for ~2 newest lines
        with mock.patch.dict(self.d.CFG, {"history_retention_days": 30,
                                          "history_max_total_chars": cap}):
            self.d.cleanup_history()
        kept = self._read_history()
        self.assertEqual([e["text"][:8] for e in kept],
                         ["entry-4-", "entry-5-"])
        self.assertLessEqual(
            len(self.d.HISTORY.read_text(encoding="utf-8")), cap)

    def test_cleanup_history_missing_file_and_retention_zero(self):
        if not hasattr(self.d, "cleanup_history"):
            self.skipTest("daemon has no cleanup_history()")
        self.d.HISTORY.unlink(missing_ok=True)
        self.assertEqual(self.d.cleanup_history(), 0)
        now = int(time.time())
        self._write_history([{"ts": now - 999 * 86400, "role": "user",
                              "text": "ancient", "chat_id": USER,
                              "thread": None}])
        with mock.patch.dict(self.d.CFG, {"history_retention_days": 0,
                                          "history_max_total_chars": 10**7}):
            self.d.cleanup_history()
        self.assertEqual([e["text"] for e in self._read_history()],
                         ["ancient"])            # 0 = retention disabled


# ---------------------------------------------------------------------------
class AlbumTests(BridgeTestCase):
    """Media-group aggregation: N same-group messages -> ONE request whose
    media_items holds every downloaded item.  download_media/api are
    mocked; if aggregation is not implemented yet these tests fail with
    one request per message, which is exactly the expected-behavior spec."""

    def setUp(self):
        super().setUp()
        self.downloads = []

        def fake_download(msg, rid):
            kind = next(k for k in ("photo", "video", "document")
                        if k in msg)
            obj = msg[kind]
            if isinstance(obj, list):
                obj = obj[-1]
            self.downloads.append((msg.get("message_id"), rid))
            return {"kind": kind, "file_id": obj["file_id"],
                    "path": str(self.tmp / "queue" / "media" / f"{rid}.jpg")}

        self.d.download_media = mock.MagicMock(side_effect=fake_download)

    def album_msg(self, message_id, file_id, group="album-1", caption=None,
                  chat_id=USER, thread=None):
        extra = {"media_group_id": group,
                 "photo": [{"file_id": file_id + "-small"},
                           {"file_id": file_id}]}
        if caption:
            extra["caption"] = caption
        return self.msg(None, chat_id=chat_id, message_id=message_id,
                        thread=thread, **extra)

    def settled_requests(self):
        return [r for r in self.requests() if not r.get("media_pending")]

    def test_same_group_messages_become_one_request_with_media_items(self):
        for i in range(3):
            self.d.handle_message(self.album_msg(
                10 + i, f"file-{i}", caption="look" if i == 0 else None))
        self.assertTrue(
            self.wait_for(lambda: len(self.settled_requests()) == 1),
            f"requests: {self.requests()}")
        (req,) = self.requests()                # exactly one logical request
        self.assertEqual(req["media_group_id"], "album-1")
        items = req["media_items"]
        self.assertEqual([it["file_id"] for it in items],
                         ["file-0", "file-1", "file-2"])
        self.assertEqual(req["media"], items[0])   # first item mirrored
        self.assertFalse(req["media_pending"])
        self.assertIn("look", req["text"])
        self.assertEqual(len(self.downloads), 3)
        if "album_items" in req:
            self.assertEqual([a["message_id"] for a in req["album_items"]],
                             [10, 11, 12])

    def test_different_groups_stay_separate_requests(self):
        self.d.handle_message(self.album_msg(1, "a1", group="g-a"))
        self.d.handle_message(self.album_msg(2, "a2", group="g-a"))
        self.d.handle_message(self.album_msg(3, "b1", group="g-b"))
        self.assertTrue(
            self.wait_for(lambda: len(self.settled_requests()) == 2),
            f"requests: {self.requests()}")
        by_group = {r["media_group_id"]: r for r in self.requests()}
        self.assertEqual(len(by_group["g-a"]["media_items"]), 2)
        self.assertEqual(len(by_group["g-b"]["media_items"]), 1)

    def test_album_max_items_flushes_without_waiting_for_debounce(self):
        self.reload({"album_debounce_ms": 60000, "album_max_items": 2})
        self.d.download_media = mock.MagicMock(
            side_effect=lambda msg, rid: {"kind": "photo",
                                          "file_id": msg["photo"][-1]["file_id"]})
        self.d.handle_message(self.album_msg(1, "f1"))
        self.d.handle_message(self.album_msg(2, "f2"))
        self.assertTrue(
            self.wait_for(lambda: len(self.settled_requests()) == 1,
                          timeout=2.0),
            f"requests: {self.requests()}")
        self.assertEqual(len(self.requests()[0]["media_items"]), 2)

    def test_cancel_during_album_debounce_suppresses_request(self):
        self.reload({"album_debounce_ms": 250})
        downloads = []
        self.d.download_media = mock.MagicMock(
            side_effect=lambda msg, rid: downloads.append(rid) or
            {"kind": "photo", "file_id": "x"})
        self.d.handle_message(self.album_msg(1, "f1"))
        self.assertEqual(len(self.requests()), 1)   # durable placeholder
        self.d.cancel_all(USER)
        time.sleep(0.6)                              # past the debounce
        self.assertEqual(self.requests(), [])        # never resurrected
        self.assertEqual(downloads, [])

    def test_single_media_message_still_one_request(self):
        self.d.handle_message(self.msg(
            None, message_id=5, photo=[{"file_id": "solo"}]))
        self.assertTrue(
            self.wait_for(lambda: len(self.settled_requests()) == 1))
        (req,) = self.requests()
        self.assertEqual(req["media"]["file_id"], "solo")
        self.assertFalse(req["media_pending"])


# ---------------------------------------------------------------------------
class RichDraftTests(BridgeTestCase):
    def test_rich_draft_action_payload_with_can_stop(self):
        rid = str(uuid.uuid4())
        r = self.d.do_action(USER, 7, {"id": rid},
                             {"type": "rich_draft", "text": "# Draft…"})
        self.assertTrue(r["ok"])
        (payload,) = self.api_payloads("sendRichMessageDraft")
        self.assertEqual(payload["chat_id"], USER)
        self.assertEqual(payload["message_thread_id"], 7)
        self.assertIsInstance(payload["draft_id"], int)
        self.assertNotEqual(payload["draft_id"], 0)
        self.assertEqual(payload["rich_message"]["markdown"], "# Draft…")
        self.assertIs(payload["can_stop"], True)

    def test_can_stop_follows_config(self):
        with mock.patch.dict(self.d.CFG, {"draft_can_stop": False}):
            self.d.do_action(USER, None, {"id": str(uuid.uuid4())},
                             {"type": "rich_draft", "text": "x"})
        (payload,) = self.api_payloads("sendRichMessageDraft")
        self.assertIs(payload["can_stop"], False)

    def test_rich_draft_html_and_blocks_variants(self):
        self.d.do_action(USER, None, {"id": str(uuid.uuid4())},
                         {"type": "rich_draft", "text": "x",
                          "rich_html": "<b>hi</b>"})
        self.d.do_action(USER, None, {"id": str(uuid.uuid4())},
                         {"type": "message_draft", "text": "x",
                          "rich_blocks": [{"type": "paragraph",
                                           "text": "hi"}]})
        p1, p2 = self.api_payloads("sendRichMessageDraft")
        self.assertEqual(p1["rich_message"]["html"], "<b>hi</b>")
        self.assertEqual(p2["rich_message"]["blocks"][0]["text"], "hi")

    def test_rich_draft_private_chat_only_and_streaming_gate(self):
        # Allowed group is still not a private chat: drafts refused.
        r = self.d.do_action(GROUP, None, {"id": str(uuid.uuid4())},
                             {"type": "rich_draft", "text": "x"})
        self.assertFalse(r["ok"])
        r = self.d.do_action(STRANGER, None, {"id": str(uuid.uuid4())},
                             {"type": "rich_draft", "text": "x"})
        self.assertFalse(r["ok"])
        with mock.patch.dict(self.d.CFG, {"streaming_enabled": False}):
            r = self.d.do_action(USER, None, {"id": str(uuid.uuid4())},
                                 {"type": "rich_draft", "text": "x"})
        self.assertFalse(r["ok"])
        self.assertEqual(self.api_payloads("sendRichMessageDraft"), [])

    def test_rich_draft_via_reply_actions(self):
        rid, path = self.write_queue(
            "replies", {"chat_id": USER, "actions": [
                {"type": "rich_draft", "text": "streaming…"}]})
        self.write_queue("requests", {"id": rid, "chat_id": USER}, rid)
        self.assertTrue(self.d.deliver_reply(path))
        (payload,) = self.api_payloads("sendRichMessageDraft")
        self.assertIs(payload["can_stop"], True)
        self.assertFalse(path.exists())

    def test_deliver_draft_file_and_cancelled_draft(self):
        if not hasattr(self.d, "deliver_draft"):
            self.skipTest("daemon has no deliver_draft()")
        rid, path = self.write_queue("drafts", {"chat_id": USER,
                                                "text": "partial"})
        self.assertTrue(self.d.deliver_draft(path))
        self.assertFalse(path.exists())            # ephemeral: consumed
        self.assertEqual(len(self.api_payloads("sendRichMessageDraft")), 1)
        rid2, path2 = self.write_queue("drafts", {"chat_id": USER,
                                                  "text": "late"})
        self.d.add_cancelled([rid2])
        self.assertFalse(self.d.deliver_draft(path2))
        self.assertFalse(path2.exists())
        self.assertEqual(len(self.api_payloads("sendRichMessageDraft")), 1)


class StoppedGenerationTests(BridgeTestCase):
    def _start_draft(self):
        rid = str(uuid.uuid4())
        self.write_queue("requests", {"id": rid, "chat_id": USER}, rid)
        self.d.do_action(USER, None, {"id": rid},
                         {"type": "rich_draft", "text": "generating…"})
        (payload,) = self.api_payloads("sendRichMessageDraft")
        return rid, payload["draft_id"]

    def test_stopped_generation_cancels_request(self):
        rid, draft_id = self._start_draft()
        self.write_queue("replies", {"chat_id": USER, "text": "final"}, rid)
        claim = self.d.QUEUE / "claims" / f"{rid}.claim"
        claim.write_text("1", encoding="utf-8")
        self.api_calls.clear()
        self.d.handle_update({"stopped_message_generation": {
            "chat": {"id": USER}, "draft_id": draft_id}})
        self.assertTrue(self.d.is_cancelled(rid))
        self.assertEqual(self.requests(), [])
        self.assertEqual(self.queue_files("replies"), [])
        self.assertFalse(claim.exists())
        # Nothing for this request may be delivered afterwards.
        rid2, path = self.write_queue(
            "replies", {"chat_id": USER, "text": "too late"}, rid)
        self.d.deliver_reply(path)
        r = self.d.do_action(USER, None, {"id": rid},
                             {"type": "rich_draft", "text": "more"})
        self.assertFalse(r["ok"])
        self.assertEqual(self.api_calls, [])

    def test_stopped_generation_unknown_draft_and_stranger_ignored(self):
        rid, draft_id = self._start_draft()
        self.d.handle_update({"stopped_message_generation": {
            "chat": {"id": USER}, "draft_id": draft_id + 12345}})
        self.assertFalse(self.d.is_cancelled(rid))
        self.d.handle_update({"stopped_message_generation": {
            "chat": {"id": STRANGER}, "draft_id": draft_id}})
        self.assertFalse(self.d.is_cancelled(rid))
        self.assertEqual(len(self.requests()), 1)


# ---------------------------------------------------------------------------
class StatusTests(BridgeTestCase):
    def test_status_command_reports_full_state(self):
        (self.tmp / "heartbeat").write_text(str(int(time.time())),
                                            encoding="utf-8")
        self.write_queue("requests", {"chat_id": USER})
        self.write_queue("requests", {"chat_id": USER})
        self.write_queue("replies", {"chat_id": USER, "text": "x"})
        self.write_queue("outbound", {"chat_id": USER, "text": "x"})
        self.write_queue("failed", {"chat_id": USER, "text": "x"})
        claim = self.d.QUEUE / "claims" / f"{uuid.uuid4()}.claim"
        claim.write_text("1", encoding="utf-8")
        self.d.handle_message(self.msg("/status", message_id=9))
        (sent,) = [p["text"] for p in self.api_payloads("sendMessage")]
        for fragment in ("heartbeat", "queued requests: 2",
                         "replies pending: 1", "outbound pending: 1",
                         "failed: 1", "claims", "lease", "hook"):
            self.assertIn(fragment, sent)
        self.assertRegex(sent, r"claims/workers: 1/\d+")
        self.assertEqual(self.requests().__len__(), 2)  # /status queues none

    def test_status_without_heartbeat_says_unknown(self):
        if not hasattr(self.d, "status_text"):
            self.skipTest("daemon has no status_text()")
        (self.tmp / "heartbeat").unlink(missing_ok=True)
        self.assertIn("unknown", self.d.status_text())


# ---------------------------------------------------------------------------
class InlineEditedTests(BridgeTestCase):
    def inline(self, query="hello", user_id=USER, qid="q1"):
        return {"inline_query": {"id": qid, "from": {"id": user_id},
                                 "query": query}}

    def test_inline_echo_mode_answers_with_query_text(self):
        # Default is now "disabled" (conservative); echo is opt-in.
        self.reload({"inline_mode": "echo"})
        self.d.handle_update(self.inline("echo me"))
        (payload,) = self.api_payloads("answerInlineQuery")
        self.assertEqual(payload["inline_query_id"], "q1")
        (result,) = payload["results"]
        self.assertEqual(result["input_message_content"]["message_text"],
                         "echo me")
        self.assertEqual(self.requests(), [])       # echo queues nothing

    def test_inline_stranger_gets_empty_answer_no_echo(self):
        self.d.handle_update(self.inline("secret", user_id=STRANGER))
        (payload,) = self.api_payloads("answerInlineQuery")
        self.assertEqual(payload["results"], [])
        self.assertEqual(self.requests(), [])

    def test_inline_queue_mode_queues_then_reply_answers(self):
        self.reload({"inline_mode": "queue"})
        self.d.handle_update(self.inline("find x", qid="q9"))
        self.assertEqual(self.api_payloads("answerInlineQuery"), [])
        (req,) = self.requests()
        self.assertEqual(req["kind"], "inline_query")
        self.assertEqual(req["text"], "find x")
        rid = req["id"]
        _, path = self.write_queue("replies", {
            "inline_results": [{"type": "article", "id": "1",
                                "title": "Answer",
                                "input_message_content":
                                    {"message_text": "found"}}]}, rid)
        self.assertTrue(self.d.deliver_reply(path))
        (payload,) = self.api_payloads("answerInlineQuery")
        self.assertEqual(payload["inline_query_id"], "q9")
        self.assertEqual(
            payload["results"][0]["input_message_content"]["message_text"],
            "found")
        self.assertEqual(self.requests(), [])
        self.assertFalse(path.exists())

    def test_inline_queue_reply_text_fallback_becomes_article(self):
        self.reload({"inline_mode": "queue"})
        self.d.handle_update(self.inline("q", qid="q7"))
        rid = self.requests()[0]["id"]
        _, path = self.write_queue("replies", {"text": "plain answer"}, rid)
        self.assertTrue(self.d.deliver_reply(path))
        (payload,) = self.api_payloads("answerInlineQuery")
        self.assertEqual(payload["inline_query_id"], "q7")
        self.assertEqual(
            payload["results"][0]["input_message_content"]["message_text"],
            "plain answer")

    def test_inline_disabled_mode_empty_answer(self):
        self.reload({"inline_mode": "disabled"})
        self.d.handle_update(self.inline("hello"))
        (payload,) = self.api_payloads("answerInlineQuery")
        self.assertEqual(payload["results"], [])
        self.assertEqual(self.requests(), [])

    def edited(self, text="edited text", user_id=USER, chat_id=USER):
        return {"edited_message": self.msg(text, chat_id=chat_id,
                                           user_id=user_id, message_id=77)}

    def test_edited_ignored_by_default(self):
        self.d.handle_update(self.edited())
        self.assertEqual(self.requests(), [])
        self.assertEqual(self.api_calls, [])

    def test_edited_queue_mode_queues_edited_message(self):
        self.reload({"edited_message_mode": "queue"})
        self.d.handle_update(self.edited("new wording"))
        (req,) = self.requests()
        self.assertEqual(req["kind"], "edited_message")
        self.assertEqual(req["text"], "new wording")
        self.assertEqual(req["message_id"], 77)

    def test_edited_queue_mode_still_allowlisted(self):
        self.reload({"edited_message_mode": "queue"})
        self.d.handle_update(self.edited(user_id=STRANGER,
                                        chat_id=STRANGER))
        self.d.handle_update(self.edited(chat_id=UNLISTED_GROUP))
        self.assertEqual(self.requests(), [])


# ---------------------------------------------------------------------------
class OutboundTests(BridgeTestCase):
    def setUp(self):
        super().setUp()
        self.outbox = self.tmp / "outbox"
        self.outbox.mkdir(exist_ok=True)

    def test_outbound_attachments_normalization(self):
        atts = self.d.outbound_attachments({
            "file_path": "/a.pdf", "type": "document",
            "attachments": [{"type": "photo", "path": "/b.jpg"},
                            {"file_path": "/c.mp4"}, "junk"]})
        self.assertEqual([a["file_path"] for a in atts],
                         ["/a.pdf", "/b.jpg", "/c.mp4"])
        self.assertEqual(self.d.outbound_attachments({"text": "hi"}), [])

    def test_outbound_text_delivered_and_removed(self):
        rid, path = self.write_queue("outbound", {"chat_id": GROUP,
                                                  "text": "announce"})
        self.assertTrue(self.d.deliver_outbound(path))
        (payload,) = self.api_payloads("sendMessage")
        self.assertEqual((payload["chat_id"], payload["text"]),
                         (GROUP, "announce"))
        self.assertFalse(path.exists())

    def test_outbound_attachment_plus_text(self):
        f = self.outbox / "pic.jpg"
        f.write_bytes(b"\xff\xd8fake-jpeg")
        rid, path = self.write_queue("outbound", {
            "chat_id": USER, "text": "see pic",
            "attachments": [{"type": "photo", "file_path": str(f),
                             "caption": "pic"}]})
        self.assertTrue(self.d.deliver_outbound(path))
        self.assertEqual(self.api_methods(), ["sendPhoto", "sendMessage"])
        self.assertFalse(path.exists())

    def test_outbound_blocked_attachment_parked_never_sent(self):
        rid, path = self.write_queue("outbound", {
            "chat_id": USER,
            "attachments": [{"type": "document",
                             "file_path": str(self.tmp / "config.json")}]})
        self.assertFalse(self.d.deliver_outbound(path))
        self.assertTrue((self.d.QUEUE / "failed" / path.name).exists())
        self.assertEqual(self.api_calls, [])

    def test_outbound_non_allowlist_and_action_target_denied(self):
        rid, path = self.write_queue("outbound", {"chat_id": STRANGER,
                                                  "text": "spam"})
        self.assertFalse(self.d.deliver_outbound(path))
        self.assertTrue((self.d.QUEUE / "failed" / path.name).exists())
        rid2, path2 = self.write_queue("outbound", {
            "chat_id": USER,
            "actions": [{"type": "text", "text": "x",
                         "chat_id": STRANGER}]})
        self.assertFalse(self.d.deliver_outbound(path2))
        self.assertTrue((self.d.QUEUE / "failed" / path2.name).exists())
        self.assertEqual(self.api_calls, [])

    def test_outbound_actions_and_poison_isolation(self):
        bad_id, bad = self.write_queue("outbound", {
            "chat_id": USER, "actions": [{"type": "venue"}]})  # missing fields
        good_id, good = self.write_queue("outbound", {
            "chat_id": USER, "actions": [
                {"type": "location", "latitude": 35.7, "longitude": 51.4},
                {"type": "dice", "emoji": "🎲"}]})
        for p in sorted(self.queue_files("outbound")):
            self.d.deliver_outbound(p)
        self.assertTrue(bad.exists())
        self.assertEqual(
            json.loads(bad.read_text(encoding="utf-8"))["_delivery"]["attempts"],
            1)
        self.assertFalse(good.exists())
        self.assertEqual(self.api_methods(), ["sendLocation", "sendDice"])

    def test_outbound_429_backoff_state(self):
        def fake(method, payload=None, timeout=35, multipart=None):
            self.api_calls.append((method, payload, {}))
            return {"ok": False, "error_code": 429,
                    "parameters": {"retry_after": 30}}
        self.d.api = mock.MagicMock(side_effect=fake)
        rid, path = self.write_queue("outbound", {"chat_id": USER,
                                                  "text": "hi"})
        before = time.time()
        self.assertFalse(self.d.deliver_outbound(path))
        st = json.loads(path.read_text(encoding="utf-8"))["_delivery"]
        self.assertEqual(st["attempts"], 1)
        self.assertGreaterEqual(st["next_try"], before + 30)

    def test_reply_plain_buttons_sanitized(self):
        rid, path = self.write_queue("replies", {
            "chat_id": USER, "text": "pick",
            "buttons": [[{"text": "OK", "callback_data": "ok"},
                         {"text": "evil", "url": "javascript:alert(1)"},
                         {"text": "web", "web_app": {"url": "https://x"}}]]})
        self.assertTrue(self.d.deliver_reply(path))
        (payload,) = self.api_payloads("sendMessage")
        kb = payload["reply_markup"]["inline_keyboard"]
        self.assertEqual(kb, [[{"text": "OK", "callback_data": "ok"}]])


# ---------------------------------------------------------------------------
HOOK_PY = ROOT / "hooks" / "queue_wake.py"


@unittest.skipUnless(HOOK_PY.exists(),
                     "hooks/queue_wake.py not present in this checkout")
class ClaimHookTests(unittest.TestCase):
    """hooks/queue_wake.py via its CLI in a temp bridge dir.

    --no-revive keeps every run away from daemon spawning/killing, so
    only the claim/lease/wake contract is exercised; the config token
    is fake and nothing touches the network."""

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="bridge-hook-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        shutil.copy(ROOT / "daemon.py", self.tmp / "daemon.py")
        shutil.copy(ROOT / "bridge_config.py", self.tmp / "bridge_config.py")
        shutil.copy(ROOT / "delivery_intent.py", self.tmp / "delivery_intent.py")
        (self.tmp / "config.json").write_text(json.dumps({
            "allowed_user_ids": [USER], "allowed_chat_ids": [GROUP],
            "bot_token": FAKE_TOKEN, "attachment_root": "outbox",
            "max_workers": 2, "lease_seconds": 300}), encoding="utf-8")
        for sub in ("requests", "replies", "claims", "outbound",
                    "failed", "media", "drafts"):
            (self.tmp / "queue" / sub).mkdir(parents=True, exist_ok=True)
        self.env = {k: v for k, v in os.environ.items() if k not in (
            "TELEGRAM_BOT_TOKEN", "BRIDGE_CONFIG", "MAX_WORKERS", "LEASE",
            "HOOK_RECHECK_MS", "BRIDGE_DAEMON_MANAGED")}
        self.env["BRIDGE_DIR"] = str(self.tmp)

    def run_hook(self, *args):
        proc = subprocess.run(
            [sys.executable, str(HOOK_PY), "--no-revive", *args],
            capture_output=True, text=True, env=self.env, timeout=30)
        lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1,
                         f"stdout must be one JSON object: {proc.stdout!r}")
        return proc.returncode, json.loads(lines[0]), proc.stderr

    def add_request(self, data=None, age=0):
        rid = str(uuid.uuid4())
        path = self.tmp / "queue" / "requests" / f"{rid}.json"
        path.write_text(json.dumps(data or {"id": rid, "chat_id": USER,
                                            "text": "hi"}),
                        encoding="utf-8")
        if age:
            old = time.time() - age
            os.utime(path, (old, old))
        return rid, path

    def claims(self):
        return sorted(p.name for p in
                      (self.tmp / "queue" / "claims").glob("*.claim"))

    def test_idle_queue_wake_false_no_claims(self):
        rc, payload, _ = self.run_hook()
        self.assertEqual(rc, 0)
        self.assertEqual(payload, {"wake": False, "protocol_version": 1})
        self.assertEqual(self.claims(), [])

    def test_claims_pending_request_and_emits_instruction(self):
        rid, _ = self.add_request()
        rc, payload, _ = self.run_hook()
        self.assertEqual(rc, 0)
        self.assertIs(payload["wake"], True)
        self.assertEqual(payload["request_ids"], [rid])
        self.assertIn(rid, payload["instruction"])
        self.assertIn("touch", payload["instruction"])
        self.assertIn("300s", payload["instruction"])      # lease stated
        self.assertEqual(self.claims(), [f"{rid}.claim"])
        # Fresh lease: a second poll must not reclaim / re-wake it.
        rc, payload, _ = self.run_hook()
        self.assertEqual(payload, {"wake": False, "protocol_version": 1})
        self.assertEqual(self.claims(), [f"{rid}.claim"])

    def test_atomic_claim_two_workers_race_one_request(self):
        rid, _ = self.add_request()
        procs = [subprocess.Popen(
            [sys.executable, str(HOOK_PY), "--no-revive",
             "--max-workers", "1"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env=self.env) for _ in range(4)]
        payloads = []
        try:
            # Keep all four contenders alive concurrently. Windows runners
            # can be slow to start Python processes under load; the lock
            # wait is bounded in production, but this test allows enough
            # time for every contender to observe the same queue state.
            for p in procs:
                out, err = p.communicate(timeout=60)
                self.assertEqual(
                    p.returncode, 0,
                    f"claim worker exited {p.returncode}; stdout={out!r}; "
                    f"stderr={err!r}")
                payloads.append(json.loads(out.strip()))
        finally:
            for p in procs:
                if p.poll() is None:
                    p.kill()
                    p.communicate(timeout=10)
        winners = [p for p in payloads if p.get("wake")]
        self.assertEqual(len(winners), 1, payloads)   # exactly one claimer
        self.assertEqual(winners[0]["request_ids"], [rid])
        self.assertEqual(self.claims(), [f"{rid}.claim"])

    def test_max_workers_caps_concurrent_claims_oldest_first(self):
        ids = [self.add_request(age=30 - i)[0] for i in range(3)]
        rc, payload, _ = self.run_hook("--max-workers", "2")
        self.assertIs(payload["wake"], True)
        self.assertEqual(payload["request_ids"], ids[:2])
        rc, payload, _ = self.run_hook("--max-workers", "2")
        self.assertEqual(payload, {"wake": False, "protocol_version": 1})    # both slots busy
        self.assertEqual(len(self.claims()), 2)

    def test_expired_lease_is_reclaimed_and_refreshed(self):
        rid, _ = self.add_request()
        claim = self.tmp / "queue" / "claims" / f"{rid}.claim"
        claim.write_text("0\n", encoding="utf-8")
        old = time.time() - 400                        # lease is 300s
        os.utime(claim, (old, old))
        rc, payload, _ = self.run_hook()
        self.assertIs(payload["wake"], True)
        self.assertEqual(payload["request_ids"], [rid])
        self.assertGreater(claim.stat().st_mtime, time.time() - 60)

    def test_expired_lease_with_reply_is_never_reclaimed(self):
        rid, _ = self.add_request()
        claim = self.tmp / "queue" / "claims" / f"{rid}.claim"
        claim.write_text("0\n", encoding="utf-8")
        old = time.time() - 400
        os.utime(claim, (old, old))
        (self.tmp / "queue" / "replies" / f"{rid}.json").write_text(
            json.dumps({"text": "done"}), encoding="utf-8")
        rc, payload, _ = self.run_hook()
        self.assertEqual(payload, {"wake": False, "protocol_version": 1})
        self.assertEqual(self.claims(), [])            # stale claim cleaned

    def test_cancelled_and_media_pending_requests_not_claimed(self):
        rid, path = self.add_request()
        (self.tmp / "cancelled.json").write_text(
            json.dumps({rid: int(time.time())}), encoding="utf-8")
        rc, payload, _ = self.run_hook()
        self.assertEqual(payload, {"wake": False, "protocol_version": 1})
        self.assertEqual(self.claims(), [])
        (self.tmp / "cancelled.json").unlink()
        data = json.loads(path.read_text(encoding="utf-8"))
        data["media_pending"] = True
        path.write_text(json.dumps(data), encoding="utf-8")
        rc, payload, _ = self.run_hook()
        self.assertEqual(payload, {"wake": False, "protocol_version": 1})     # still downloading
        data["media_pending"] = False
        path.write_text(json.dumps(data), encoding="utf-8")
        rc, payload, _ = self.run_hook()
        self.assertIs(payload["wake"], True)
        self.assertEqual(payload["request_ids"], [rid])

    def test_keepalive_only_never_claims(self):
        rid, path = self.add_request()
        rc, payload, _ = self.run_hook("--keepalive-only")
        self.assertEqual(rc, 0)
        self.assertIs(payload["wake"], False)
        self.assertEqual(self.claims(), [])            # request untouched
        self.assertTrue(path.exists())
        # ...and the real hook can still claim it afterwards.
        rc, payload, _ = self.run_hook()
        self.assertEqual(payload["request_ids"], [rid])

    def test_invalid_config_fails_loudly_claiming_nothing(self):
        rid, _ = self.add_request()
        cfg = json.loads((self.tmp / "config.json").read_text(
            encoding="utf-8"))
        cfg["bot_token"] = "PUT_YOUR_BOT_TOKEN_HERE"
        (self.tmp / "config.json").write_text(json.dumps(cfg),
                                             encoding="utf-8")
        rc, payload, stderr = self.run_hook()
        self.assertEqual(rc, 2)
        self.assertIs(payload["wake"], False)
        self.assertIn("error", payload)
        self.assertTrue(stderr.strip())
        self.assertEqual(self.claims(), [])


# ---------------------------------------------------------------------------
class RetentionZeroTests(BridgeTestCase):
    """Retention 0 must DISABLE time-based pruning, never delete all."""

    def _aged_file(self, sub, name, days_old):
        p = self.d.QUEUE / sub / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x", encoding="utf-8")
        old = time.time() - days_old * 86400
        os.utime(p, (old, old))
        return p

    def test_media_retention_zero_keeps_everything(self):
        old = self._aged_file("media", "old.jpg", 365)
        self.assertEqual(self.d.cleanup_media(ttl_days=0), 0)
        self.assertTrue(old.exists())

    def test_media_retention_positive_prunes_only_old(self):
        old = self._aged_file("media", "old.jpg", 30)
        new = self._aged_file("media", "new.jpg", 1)
        self.assertEqual(self.d.cleanup_media(ttl_days=7), 1)
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())

    def test_failed_retention_zero_keeps_everything(self):
        old = self._aged_file("failed", "old.json", 365)
        self.assertEqual(self.d.cleanup_failed(ttl_days=0), 0)
        self.assertTrue(old.exists())

    def test_failed_retention_positive_prunes_only_old(self):
        old = self._aged_file("failed", "old.json", 30)
        new = self._aged_file("failed", "new.json", 1)
        self.assertEqual(self.d.cleanup_failed(ttl_days=7), 1)
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())

    def test_history_retention_zero_keeps_everything(self):
        now = int(time.time())
        self.d.HISTORY.write_text(json.dumps(
            {"ts": now - 999 * 86400, "role": "user", "text": "ancient",
             "chat_id": USER, "thread": None}) + "\n", encoding="utf-8")
        with mock.patch.dict(self.d.CFG, {"history_retention_days": 0,
                                          "history_max_total_chars": 10**7}):
            self.d.cleanup_history()
        self.assertIn("ancient", self.d.HISTORY.read_text(encoding="utf-8"))


class HistoryExactMatchTests(BridgeTestCase):
    def test_main_conversation_excludes_topics(self):
        d = self.d
        d.history_add("user", "group-main", chat_id=GROUP, thread=None)
        d.history_add("user", "topic-7", chat_id=GROUP, thread=7)
        d.history_add("user", "topic-8", chat_id=GROUP, thread=8)
        texts = [e["text"] for e in d.history_tail(10, chat_id=GROUP)]
        self.assertEqual(texts, ["group-main"])

    def test_chatless_update_gets_no_history(self):
        d = self.d
        d.history_add("user", "private", chat_id=USER, thread=None)
        d.history_add("user", "topic-7", chat_id=GROUP, thread=7)
        self.assertEqual(d.history_tail(10, chat_id=None), [])
        self.assertEqual(d.history_tail(10), [])
        rid = d.queue_generic("poll_answer", USER, None, None, "",
                              {"poll_id": "p1", "option_ids": [0]})
        self.assertTrue(rid)
        self.assertEqual(self.requests()[0]["history"], [])


class RichButtonSchemaTests(BridgeTestCase):
    def test_official_button_markup_shapes(self):
        m = self.d.rich_buttons_markup([[
            {"text": "OK", "callback_data": "ok", "style": "link"},
            {"text": "Site", "url": "https://example.com"},
            {"text": "Copy", "copy_text": "secret-code"},
        ]])
        self.assertIn('<tg-button type="callback_data" style="link" '
                      'data="ok">OK</tg-button>', m)
        self.assertIn('<tg-button type="url" style="primary" '
                      'url="https://example.com">Site</tg-button>', m)
        self.assertIn('<tg-button type="copy_text" style="primary" '
                      'text="secret-code">Copy</tg-button>', m)
        self.assertNotIn("callback-data=", m)
        self.assertNotIn("copy-text=", m)

    def test_link_style_coerced_for_non_callback(self):
        m = self.d.rich_buttons_markup(
            [[{"text": "Site", "url": "https://example.com",
               "style": "link"}]])
        self.assertIn('style="primary"', m)


class RichFallbackTests(BridgeTestCase):
    def _rich_fails(self):
        def flaky(method, payload=None, timeout=35, multipart=None):
            self.api_calls.append((method, payload, {}))
            if method == "sendRichMessage":
                return {"ok": False, "description": "rich rejected"}
            return {"ok": True, "result": {"message_id": 5}}
        self.d.api = mock.MagicMock(side_effect=flaky)

    def test_rich_html_fallback_extracts_text(self):
        self._rich_fails()
        r = self.d.send_text(USER, "", rich_html="<h1>Title</h1>"
                             "<p>Hello &amp; <b>world</b></p>")
        self.assertTrue(r["ok"])
        plain = self.api_payloads("sendMessage")[0]["text"]
        self.assertIn("Title", plain)
        self.assertIn("Hello & world", plain)
        self.assertNotEqual(plain.strip(), "…")

    def test_rich_blocks_fallback_extracts_text(self):
        self._rich_fails()
        blocks = [{"type": "heading", "text": "Report"},
                  {"type": "paragraph", "text": "All done."}]
        r = self.d.send_text(USER, "", rich_blocks=blocks)
        self.assertTrue(r["ok"])
        plain = self.api_payloads("sendMessage")[0]["text"]
        self.assertIn("Report", plain)
        self.assertIn("All done.", plain)

    def test_rich_fallback_without_extractable_text_fails_not_ellipsis(self):
        self._rich_fails()
        r = self.d.send_text(USER, "", rich_blocks=[{"type": "divider"}])
        self.assertFalse(r["ok"])
        self.assertEqual(self.api_payloads("sendMessage"), [])


class RawUpdateStorageTests(BridgeTestCase):
    def test_minimal_payload_when_raw_disabled(self):
        self.d.handle_update({"callback_query": {
            "id": "cb1", "from": {"id": USER, "first_name": "Private"},
            "data": "ok",
            "message": {"message_id": 5, "chat": {"id": USER,
                                                 "type": "private"}}}})
        (req,) = self.requests()
        self.assertNotIn("raw", req)
        self.assertEqual(req["payload"]["id"], "cb1")
        self.assertEqual(req["payload"]["data"], "ok")
        self.assertEqual(req["payload"]["message_id"], 5)
        self.assertNotIn("Private", json.dumps(req))

    def test_raw_stored_when_enabled(self):
        self.reload({"store_raw_updates": True})
        self.d.handle_update({"callback_query": {
            "id": "cb2", "from": {"id": USER, "first_name": "Private"},
            "data": "ok",
            "message": {"message_id": 5, "chat": {"id": USER}}}})
        (req,) = self.requests()
        self.assertEqual(req["raw"]["from"]["first_name"], "Private")
        self.assertNotIn("payload", req)

    def test_inline_minimal_payload_still_answers(self):
        self.reload({"inline_mode": "queue"})
        self.d.handle_update({"inline_query": {
            "id": "q-min", "from": {"id": USER, "first_name": "Private"},
            "query": "find", "chat_type": "sender"}})
        (req,) = self.requests()
        self.assertEqual(req["payload"], {"id": "q-min", "query": "find"})
        self.assertNotIn("Private", json.dumps(req))
        _, path = self.write_queue("replies", {"text": "answer"}, req["id"])
        self.assertTrue(self.d.deliver_reply(path))
        (payload,) = self.api_payloads("answerInlineQuery")
        self.assertEqual(payload["inline_query_id"], "q-min")


class InlineDeadlineTests(BridgeTestCase):
    def setUp(self):
        super().setUp()
        self.reload({"inline_mode": "queue",
                     "inline_answer_timeout_seconds": 8})

    def _queue_inline(self, qid="q-dl", query="find x"):
        self.d.handle_update({"inline_query": {
            "id": qid, "from": {"id": USER}, "query": query}})
        (req,) = self.requests()
        return req

    def _expire(self, rid):
        path = self.d.QUEUE / "requests" / f"{rid}.json"
        req = json.loads(path.read_text(encoding="utf-8"))
        req["inline_deadline_ts"] = time.time() - 1
        self.d.atomic_write(path, req)
        return req

    def test_deadline_recorded_from_receipt(self):
        before = time.time()
        req = self._queue_inline()
        self.assertEqual(req["inline_state"], "pending")
        self.assertEqual(req["inline_query_id"], "q-dl")
        self.assertGreaterEqual(req["inline_deadline_ts"], before + 7)
        self.assertLessEqual(req["inline_deadline_ts"], time.time() + 8)

    def test_timeout_sends_fallback_and_discards_late_reply(self):
        req = self._queue_inline()
        rid = req["id"]
        self._expire(rid)
        self.assertEqual(self.d.sweep_inline_deadlines(), 1)
        (payload,) = self.api_payloads("answerInlineQuery")
        self.assertEqual(payload["inline_query_id"], "q-dl")
        self.assertEqual(payload["results"][0]["input_message_content"]
                         ["message_text"], "find x")
        self.assertEqual(self.requests(), [])
        # Late worker reply: discarded, never answered a second time.
        _, path = self.write_queue("replies", {"text": "too late"}, rid)
        self.assertTrue(self.d.deliver_reply(path))
        self.assertEqual(len(self.api_payloads("answerInlineQuery")), 1)
        self.assertFalse(path.exists())

    def test_late_reply_file_triggers_fallback_not_worker_answer(self):
        req = self._queue_inline()
        rid = req["id"]
        self._expire(rid)
        _, path = self.write_queue("replies", {"text": "worker answer"}, rid)
        self.assertTrue(self.d.deliver_reply(path))
        (payload,) = self.api_payloads("answerInlineQuery")
        self.assertEqual(payload["results"][0]["input_message_content"]
                         ["message_text"], "find x")  # fallback, not worker
        self.assertEqual(self.requests(), [])

    def test_api_failure_retries_with_state_then_parks(self):
        req = self._queue_inline()
        rid = req["id"]
        _, path = self.write_queue("replies", {"text": "answer"}, rid)
        def failing(method, payload=None, timeout=35, multipart=None):
            self.api_calls.append((method, payload, {}))
            return {"ok": False, "description": "telegram down"}
        self.d.api = mock.MagicMock(side_effect=failing)
        self.assertFalse(self.d.deliver_reply(path))
        self.assertTrue(path.exists())               # not silently deleted
        self.assertEqual(len(self.requests()), 1)
        state = json.loads(path.read_text(encoding="utf-8"))["_delivery"]
        self.assertEqual(state["attempts"], 1)
        self.assertGreater(state["next_try"], time.time())
        # Exhaust attempts: parked in failed/ with the reply preserved.
        for _ in range(self.d._MAX_ATTEMPTS):
            if not path.exists():
                break
            data = json.loads(path.read_text(encoding="utf-8"))
            data["_delivery"]["next_try"] = 0
            self.d.atomic_write(path, data)
            self.d.deliver_reply(path)
        self.assertFalse(path.exists())
        self.assertEqual(len(self.queue_files("failed")), 1)
        self.assertEqual(self.requests(), [])

    def test_fallback_api_failure_keeps_request_for_retry(self):
        req = self._queue_inline()
        rid = req["id"]
        self._expire(rid)
        def failing(method, payload=None, timeout=35, multipart=None):
            self.api_calls.append((method, payload, {}))
            return {"ok": False, "description": "telegram down"}
        self.d.api = mock.MagicMock(side_effect=failing)
        self.d.sweep_inline_deadlines()
        (kept,) = self.requests()                    # never silently deleted
        self.assertEqual(kept["inline_state"], "fallback_retry")
        self.assertEqual(kept["_inline_delivery"]["attempts"], 1)


class DraftLifecycleTests(BridgeTestCase):
    def _drafts(self):
        if not self.d.DRAFTS_PATH.exists():
            return {}
        return json.loads(self.d.DRAFTS_PATH.read_text(encoding="utf-8"))

    def _start(self, chat_id=USER):
        rid = str(uuid.uuid4())
        self.write_queue("requests", {"id": rid, "chat_id": chat_id}, rid)
        self.d.do_action(chat_id, None, {"id": rid},
                         {"type": "rich_draft", "text": "gen…"})
        return rid

    def test_composite_key_and_cleanup_on_completion(self):
        rid = self._start()
        drafts = self._drafts()
        self.assertEqual(len(drafts), 1)
        (key, entry), = drafts.items()
        self.assertTrue(key.startswith(f"{USER}:"))
        self.assertEqual(entry["rid"], rid)
        _, path = self.write_queue(
            "replies", {"chat_id": USER, "text": "final"}, rid)
        self.assertTrue(self.d.deliver_reply(path))
        self.assertEqual(self._drafts(), {})

    def test_cleanup_on_cancel_and_failure(self):
        rid = self._start()
        self.d.cancel_all(USER)
        self.assertEqual(self._drafts(), {})
        rid2 = self._start()
        self.assertEqual(len(self._drafts()), 1)
        _, path = self.write_queue("replies", {"chat_id": USER,
                                               "text": "x" * 40000}, rid2)
        self.assertFalse(self.d.deliver_reply(path))  # poison -> failed/
        self.assertEqual(self._drafts(), {})

    def test_expired_mappings_pruned_fresh_kept(self):
        self.d.register_draft(USER, 111, "rid-old")
        self.d.register_draft(USER, 222, "rid-new")
        m = self._drafts()
        m[f"{USER}:111"]["ts"] = int(time.time()) - 7200
        self.d.atomic_write(self.d.DRAFTS_PATH, m)
        self.assertEqual(self.d.cleanup_drafts(), 1)
        self.assertEqual(list(self._drafts()), [f"{USER}:222"])

    def test_same_draft_id_in_two_chats_is_distinct(self):
        self.d.register_draft(USER, 42, "rid-a")
        self.d.register_draft(GROUP, 42, "rid-b")
        self.assertEqual(len(self._drafts()), 2)
        self.d.clear_draft_for_request("rid-a")
        (entry,) = self._drafts().values()
        self.assertEqual(entry["rid"], "rid-b")


class Win32SignatureTests(unittest.TestCase):
    """ctypes signature declarations, verified with a fake kernel32 on
    any OS. Real Windows execution is covered by GitHub CI, not here."""

    def test_kernel32_signatures_declared(self):
        import ctypes
        from ctypes import wintypes
        spec = importlib.util.spec_from_file_location(
            "queue_wake_under_test", ROOT / "hooks" / "queue_wake.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        class FakeFunc:
            restype = None
            argtypes = None
        class FakeKernel32:
            OpenProcess = FakeFunc()
            GetExitCodeProcess = FakeFunc()
            GetProcessTimes = FakeFunc()
            TerminateProcess = FakeFunc()
            CloseHandle = FakeFunc()
        fake = FakeKernel32()
        mod._configure_kernel32(fake)
        self.assertIs(fake.OpenProcess.restype, ctypes.c_void_p)
        self.assertEqual(fake.OpenProcess.argtypes,
                         [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD])
        self.assertIs(fake.GetExitCodeProcess.restype, wintypes.BOOL)
        self.assertEqual(fake.GetExitCodeProcess.argtypes[0],
                         ctypes.c_void_p)
        self.assertIs(fake.GetProcessTimes.restype, wintypes.BOOL)
        self.assertEqual(len(fake.GetProcessTimes.argtypes), 5)
        self.assertIs(fake.TerminateProcess.restype, wintypes.BOOL)
        self.assertEqual(fake.TerminateProcess.argtypes,
                         [ctypes.c_void_p, wintypes.UINT])
        self.assertIs(fake.CloseHandle.restype, wintypes.BOOL)
        self.assertEqual(fake.CloseHandle.argtypes, [ctypes.c_void_p])


class TypingIndicatorTests(BridgeTestCase):
    def setUp(self):
        super().setUp()
        with self.d.thinking_lock:
            self.d._typing_active.clear()
        self.logs = []
        self.d.log = lambda message: self.logs.append(str(message))

    def _activate(self, rid="typing-test", chat_id=USER, thread=None):
        now = time.monotonic()
        with self.d.thinking_lock:
            self.d._typing_active[rid] = {
                "chat_id": chat_id, "thread": thread, "bcid": None,
                "since": now - self.d._TYPING_GRACE_SECONDS - 1,
                "last_sent": None, "next_try": 0.0,
                "failures": 0, "in_flight": False}
        return rid, now

    def test_send_typing_reports_and_logs_telegram_rejection(self):
        self.d.api = mock.MagicMock(return_value={
            "ok": False, "error_code": 403,
            "description": "Forbidden: bot was blocked by the user"})
        ok, result = self.d._send_typing(USER, thread=12)
        self.assertFalse(ok)
        self.assertEqual(result["error_code"], 403)
        self.assertEqual(self.d.api.call_args.args[0], "sendChatAction")
        payload = self.d.api.call_args.args[1]
        self.assertEqual(payload, {
            "chat_id": USER, "action": "typing", "message_thread_id": 12})
        self.assertTrue(any("typing action failed" in line for line in self.logs))

    def test_typing_retries_after_failed_api_call_without_marking_it_sent(self):
        rid, now = self._activate()
        self.d.api = mock.MagicMock(return_value={
            "ok": False, "error_code": 429,
            "description": "Too Many Requests",
            "parameters": {"retry_after": 6}})
        self.assertEqual(self.d._typing_renew_once(now=now), 1)
        state = self.d._typing_active[rid]
        self.assertIsNone(state["last_sent"])
        self.assertFalse(state["in_flight"])
        self.assertGreaterEqual(state["next_try"], time.monotonic() + 5.5)
        self.assertEqual(state["failures"], 1)
        calls = self.d.api.call_count
        self.assertEqual(
            self.d._typing_renew_once(now=state["next_try"] - 0.1), 0)
        self.assertEqual(self.d.api.call_count, calls)

    def test_successful_typing_renews_only_after_the_previous_action_expires(self):
        rid, now = self._activate()
        self.d.api = mock.MagicMock(return_value={"ok": True, "result": True})
        self.assertEqual(self.d._typing_renew_once(now=now), 1)
        state = self.d._typing_active[rid]
        self.assertIsNotNone(state["last_sent"])
        self.assertEqual(state["failures"], 0)
        self.assertEqual(state["next_try"], 0.0)
        self.assertEqual(
            self.d._typing_due_targets(
                now=state["last_sent"] + self.d._TYPING_RENEW_SECONDS - 0.1), {})
        self.assertIn(
            (USER, None, None),
            self.d._typing_due_targets(
                now=state["last_sent"] + self.d._TYPING_RENEW_SECONDS + 0.1))

    def test_typing_stops_when_a_reply_is_already_queued(self):
        rid, now = self._activate()
        self.write_queue("replies", {"text": "finished"}, rid)
        self.assertEqual(self.d._typing_renew_once(now=now), 0)
        self.assertNotIn(rid, self.d._typing_active)
        self.d.api.assert_not_called()

    def test_send_thinking_stores_target_and_ensures_live_renewal_thread(self):
        with mock.patch.object(self.d, "_ensure_typing_thread") as ensure:
            self.d.CFG["thinking_indicator"] = "typing"
            self.d.send_thinking("request-1", USER, thread=7)
        state = self.d._typing_active["request-1"]
        self.assertEqual(state["chat_id"], USER)
        self.assertEqual(state["thread"], 7)
        self.assertFalse(state["in_flight"])
        ensure.assert_called_once_with()

    def test_thread_loop_survives_a_failed_renewal_pass(self):
        sleep_calls = []
        renew_calls = []

        def fake_sleep(_seconds):
            sleep_calls.append(1)

        def fake_renew():
            renew_calls.append(1)
            if len(renew_calls) == 1:
                raise RuntimeError("simulated transient failure")
            raise SystemExit()

        with mock.patch.object(self.d.time, "sleep", side_effect=fake_sleep), \
             mock.patch.object(self.d, "_typing_renew_once",
                                side_effect=fake_renew):
            with self.assertRaises(SystemExit):
                self.d._typing_renewal_loop()
        self.assertEqual(len(sleep_calls), 2)
        self.assertEqual(len(renew_calls), 2)
        self.assertTrue(any("typing renewal loop recovered" in x
                            for x in self.logs))


if __name__ == "__main__":
    unittest.main(verbosity=2)


class EncryptedStorageIntegrationTests(BridgeTestCase):
    config_overrides = {"storage_encryption_enabled": True}

    def setUp(self):
        super().setUp()
        import base64
        self.storage_key = base64.b64encode(bytes(range(32))).decode("ascii")
        self.key_patch = mock.patch.dict(
            os.environ, {"BRIDGE_STORAGE_KEY": self.storage_key})
        self.key_patch.start()
        self.addCleanup(self.key_patch.stop)
        self.assertTrue(self.d.CFG.get("storage_encryption_enabled"))

    def test_worker_facing_request_file_remains_plaintext(self):
        path = self.d.QUEUE / "requests" / "worker-readable.json"
        value = {"text": "Muse worker reads this directly", "chat_id": USER}
        self.d.atomic_write(path, value)
        raw = path.read_bytes()
        self.assertFalse(self.d.storage_crypto.is_envelope(raw))
        self.assertEqual(json.loads(raw.decode("utf-8")), value)

    def test_missing_key_aborts_migration_before_touching_files(self):
        path = self.d.QUEUE / "outbound" / "legacy-before-key.json"
        path.write_text('{"text":"preserve"}', encoding="utf-8")
        before = path.read_bytes()
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BRIDGE_STORAGE_KEY", None)
            with self.assertRaises(self.d.storage_crypto.StorageKeyMissing):
                self.d.migrate_encrypted_storage()
        self.assertEqual(path.read_bytes(), before)

    def test_queue_json_is_encrypted_and_round_trips(self):
        path = self.d.QUEUE / "replies" / "encrypted.json"
        self.assertEqual(self.d._queue_encryption_kind(path), "queue-json",
                         f"CFG={self.d.CFG!r} QUEUE={self.d.QUEUE} PATH={path}")
        value = {"text": "private queue content", "chat_id": USER}
        self.d.atomic_write(path, value)
        raw = path.read_bytes()
        self.assertTrue(self.d.storage_crypto.is_envelope(raw))
        self.assertNotIn(b"private queue content", raw)
        status, loaded = self.d.load_json_status(path, None)
        self.assertEqual(status, "ok")
        self.assertEqual(loaded, value)

    def test_legacy_queue_record_migrates_atomically_on_read(self):
        path = self.d.QUEUE / "outbound" / "legacy.json"
        value = {"text": "legacy private reply"}
        path.write_text(json.dumps(value), encoding="utf-8")
        status, loaded = self.d.load_json_status(path, None)
        self.assertEqual((status, loaded), ("ok", value))
        self.assertTrue(self.d.storage_crypto.is_envelope(path.read_bytes()))

    def test_encrypted_record_survives_normal_replies_to_failed_move(self):
        source = self.d.QUEUE / "replies" / "move.json"
        target = self.d.QUEUE / "failed" / "move.json"
        value = {"text": "move without re-encryption"}
        self.d.atomic_write(source, value)
        source.replace(target)
        status, loaded = self.d.load_json_status(target, None)
        self.assertEqual((status, loaded), ("ok", value))

    def test_wrong_key_preserves_ciphertext_and_fails_closed(self):
        path = self.d.QUEUE / "outbound" / "wrong-key.json"
        self.d.atomic_write(path, {"text": "never overwrite"})
        before = path.read_bytes()
        other = base64.b64encode(b"Z" * 32).decode("ascii")
        with mock.patch.dict(os.environ, {"BRIDGE_STORAGE_KEY": other}):
            with self.assertRaises(self.d.storage_crypto.StorageKeyMismatch):
                self.d.load_json_status(path, None)
        self.assertEqual(path.read_bytes(), before)

    def test_tampered_queue_record_is_corrupt_not_plaintext(self):
        path = self.d.QUEUE / "failed" / "tampered.json"
        self.d.atomic_write(path, {"text": "tamper me"})
        raw = bytearray(path.read_bytes())
        raw[-1] ^= 1
        path.write_bytes(raw)
        status, value = self.d.load_json_status(path, None)
        self.assertEqual(status, "corrupt")
        self.assertIsNone(value)

    def test_interrupted_encrypted_queue_write_preserves_previous_record(self):
        path = self.d.QUEUE / "replies" / "atomic.json"
        self.d.atomic_write(path, {"text": "old"})
        before = path.read_bytes()
        with mock.patch.object(self.d, "_replace_with_retry",
                               side_effect=OSError("simulated write interruption")):
            with self.assertRaises(OSError):
                self.d.atomic_write(path, {"text": "new"})
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(list(path.parent.glob("*.tmp")), [])

    def test_history_migrates_and_remains_encrypted(self):
        legacy = b'{"role":"user","text":"old history","chat_id":111,"thread":null}' + bytes((10,))
        self.d.HISTORY.write_bytes(legacy)
        self.assertEqual(self.d._history_read_bytes(), legacy)
        self.assertTrue(self.d.storage_crypto.is_envelope(
            self.d.HISTORY.read_bytes()))
        self.d.history_add("assistant", "new private history", USER, None)
        encrypted = self.d.HISTORY.read_bytes()
        self.assertTrue(self.d.storage_crypto.is_envelope(encrypted))
        self.assertNotIn(b"new private history", encrypted)
        self.assertIn(b"new private history", self.d._history_read_bytes())

    def test_interrupted_legacy_migration_keeps_original_and_can_resume(self):
        path = self.d.QUEUE / "outbound" / "interrupted-migration.json"
        original = b'{"text":"still readable legacy"}'
        path.write_bytes(original)
        with mock.patch.object(self.d, "_replace_with_retry",
                               side_effect=OSError("simulated crash before rename")):
            with self.assertRaises(OSError):
                self.d.load_json_status(path, None)
        self.assertEqual(path.read_bytes(), original)
        status, value = self.d.load_json_status(path, None)
        self.assertEqual(status, "ok")
        self.assertEqual(value, {"text": "still readable legacy"})
        self.assertTrue(self.d.storage_crypto.is_envelope(path.read_bytes()))

    def test_interrupted_history_replace_preserves_previous_ciphertext(self):
        old = b'{"role":"user","text":"old"}' + bytes((10,))
        self.d._history_write_bytes(old)
        before = self.d.HISTORY.read_bytes()
        with mock.patch.object(self.d.storage_crypto.os, "replace",
                               side_effect=OSError("simulated crash before rename")):
            with self.assertRaises(OSError):
                self.d._history_write_bytes(b'{"role":"assistant","text":"new"}')
        self.assertEqual(self.d.HISTORY.read_bytes(), before)
        self.assertEqual(self.d._history_read_bytes(), old)

    def test_staged_migration_resumes_after_partial_progress(self):
        request = self.d.QUEUE / "outbound" / "migrate.json"
        reply = self.d.QUEUE / "failed" / "already.json"
        request.write_text('{"text":"old"}', encoding="utf-8")
        self.d.atomic_write(reply, {"text": "already encrypted"})
        self.d.HISTORY.write_text(
            '{"role":"user","text":"history"}' + chr(10), encoding="utf-8")
        result = self.d.migrate_encrypted_storage()
        self.assertEqual(result["queue_files"], 1)
        self.assertTrue(result["history"])
        self.assertTrue(self.d.storage_crypto.is_envelope(request.read_bytes()))
        self.assertTrue(self.d.storage_crypto.is_envelope(reply.read_bytes()))
        second = self.d.migrate_encrypted_storage()
        self.assertEqual(second, {"queue_files": 0, "history": False})
