import base64
import os
import tempfile
import unittest
from unittest import mock

import storage_crypto
from pathlib import Path

import delivery_intent


class SimulatedCrash(BaseException):
    pass


class DeliveryIntentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.journal = Path(self.tmp.name) / "queue" / "delivery-intents.jsonl"
        delivery_intent.configure(self.journal)

    def tearDown(self):
        delivery_intent.set_crash_hook(None)
        self.tmp.cleanup()

    def test_crash_after_prepared_before_send_is_safe_to_resume(self):
        sent = []
        def crash(point):
            if point == "after_prepared":
                raise SimulatedCrash()
        delivery_intent.set_crash_hook(crash)
        with self.assertRaises(SimulatedCrash):
            with delivery_intent.scope("reply:req-1"):
                delivery_intent.call("sendMessage", {"chat_id": 7, "text": "x"},
                                     None, lambda: sent.append("sent") or {"ok": True})
        self.assertEqual(sent, [])
        delivery_intent.set_crash_hook(None)
        delivery_intent.configure(self.journal)
        with delivery_intent.scope("reply:req-1"):
            result = delivery_intent.call("sendMessage", {"chat_id": 7, "text": "x"},
                                          None, lambda: sent.append("sent") or {"ok": True})
        self.assertTrue(result["ok"])
        self.assertEqual(sent, ["sent"])

    def test_crash_after_possible_acceptance_is_ambiguous_and_never_replayed(self):
        sent = []
        def crash(point):
            if point == "after_sender_before_confirm":
                raise SimulatedCrash()
        delivery_intent.set_crash_hook(crash)
        with self.assertRaises(SimulatedCrash):
            with delivery_intent.scope("outbound:job-2"):
                delivery_intent.call("sendDocument", {"chat_id": 8}, (b"file", "multipart"),
                                     lambda: sent.append("accepted") or {"ok": True})
        self.assertEqual(sent, ["accepted"])
        delivery_intent.set_crash_hook(None)
        delivery_intent.configure(self.journal)
        with delivery_intent.scope("outbound:job-2"):
            result = delivery_intent.call("sendDocument", {"chat_id": 8}, (b"file", "multipart"),
                                          lambda: sent.append("duplicate") or {"ok": True})
        self.assertFalse(result["ok"])
        self.assertTrue(result["ambiguous"])
        self.assertEqual(sent, ["accepted"])

    def test_restart_converts_inflight_to_ambiguous(self):
        sent = []
        def crash(point):
            if point == "before_send":
                raise SimulatedCrash()
        delivery_intent.set_crash_hook(crash)
        with self.assertRaises(SimulatedCrash):
            with delivery_intent.scope("reply:req-3"):
                delivery_intent.call("sendRichMessage", {"chat_id": 9}, None,
                                     lambda: sent.append("must-not-run") or {"ok": True})
        self.assertEqual(sent, [])
        delivery_intent.set_crash_hook(None)
        delivery_intent.configure(self.journal)
        with delivery_intent.scope("reply:req-3"):
            result = delivery_intent.call("sendRichMessage", {"chat_id": 9}, None,
                                          lambda: sent.append("retry") or {"ok": True})
        self.assertTrue(result["ambiguous"])
        self.assertEqual(sent, [])

    def test_confirmed_call_is_not_sent_twice(self):
        sent = []
        for _ in range(2):
            with delivery_intent.scope("reply:req-4"):
                result = delivery_intent.call("sendMessage", {"chat_id": 10, "text": "ok"},
                                              None, lambda: sent.append(1) or {"ok": True})
                self.assertTrue(result["ok"])
        self.assertEqual(len(sent), 1)

    def test_pre_send_transient_remains_retryable(self):
        sent = []
        with delivery_intent.scope("outbound:job-5"):
            result = delivery_intent.call("sendMessage", {"chat_id": 11}, None,
                                          lambda: {"ok": False, "transient": True})
        self.assertTrue(result["transient"])
        with delivery_intent.scope("outbound:job-5"):
            result = delivery_intent.call("sendMessage", {"chat_id": 11}, None,
                                          lambda: sent.append(1) or {"ok": True})
        self.assertTrue(result["ok"])
        self.assertEqual(sent, [1])

    def test_changed_fingerprint_fails_closed(self):
        sent = []
        with delivery_intent.scope("reply:req-6"):
            delivery_intent.call("sendMessage", {"chat_id": 12, "text": "old"},
                                 None, lambda: {"ok": True})
        with delivery_intent.scope("reply:req-6"):
            result = delivery_intent.call("sendMessage", {"chat_id": 12, "text": "new"},
                                          None, lambda: sent.append(1) or {"ok": True})
        self.assertTrue(result["ambiguous"])
        self.assertEqual(sent, [])


    def test_logical_chunk_slot_survives_progress_skipping_earlier_chunks(self):
        sent = []
        with delivery_intent.scope("reply:req-7"):
            with delivery_intent.operation("text:chunk:0:plain"):
                delivery_intent.call("sendMessage", {"text": "first"}, None,
                                     lambda: sent.append("first") or {"ok": True})
            with delivery_intent.operation("text:chunk:1:plain"):
                delivery_intent.call("sendMessage", {"text": "second"}, None,
                                     lambda: sent.append("second") or {"ok": True})
        with delivery_intent.scope("reply:req-7"):
            with delivery_intent.operation("text:chunk:1:plain"):
                result = delivery_intent.call("sendMessage", {"text": "second"}, None,
                                              lambda: sent.append("duplicate") or {"ok": True})
        self.assertTrue(result["ok"])
        self.assertEqual(sent, ["first", "second"])

    def test_encrypted_journal_round_trip_hides_operation_metadata(self):
        key = base64.b64encode(bytes(range(32))).decode("ascii")
        sent = []
        with mock.patch.dict(os.environ, {storage_crypto.KEY_ENV: key}):
            delivery_intent.configure(self.journal, encrypt=True)
            with delivery_intent.scope("reply:secret-id"):
                delivery_intent.call("sendMessage", {"text": "not stored"},
                                     None, lambda: sent.append(1) or {"ok": True})
            raw = self.journal.read_bytes()
            self.assertTrue(raw.startswith(b"TBJENC1:"))
            self.assertNotIn(b"sendMessage", raw)
            delivery_intent.configure(self.journal, encrypt=True)
            with delivery_intent.scope("reply:secret-id"):
                result = delivery_intent.call(
                    "sendMessage", {"text": "not stored"}, None,
                    lambda: sent.append(2) or {"ok": True})
            self.assertTrue(result["ok"])
        self.assertEqual(sent, [1])

    def test_encrypted_journal_wrong_key_and_tampering_fail_closed(self):
        key1 = base64.b64encode(bytes(range(32))).decode("ascii")
        key2 = base64.b64encode(bytes(reversed(range(32)))).decode("ascii")
        with mock.patch.dict(os.environ, {storage_crypto.KEY_ENV: key1}):
            delivery_intent.configure(self.journal, encrypt=True)
            with delivery_intent.scope("outbound:protected"):
                delivery_intent.call("sendMessage", {"text": "x"}, None,
                                     lambda: {"ok": True})
        with mock.patch.dict(os.environ, {storage_crypto.KEY_ENV: key2}):
            delivery_intent.configure(self.journal, encrypt=True)
            with self.assertRaises(storage_crypto.StorageKeyMismatch):
                with delivery_intent.scope("outbound:protected"):
                    pass
        damaged = bytearray(self.journal.read_bytes())
        damaged[25] = ord("A") if damaged[25] != ord("A") else ord("B")
        self.journal.write_bytes(damaged)
        with mock.patch.dict(os.environ, {storage_crypto.KEY_ENV: key1}):
            delivery_intent.configure(self.journal, encrypt=True)
            with self.assertRaises(storage_crypto.StorageIntegrityError):
                with delivery_intent.scope("outbound:protected"):
                    pass

    def test_legacy_plaintext_journal_migrates_when_encryption_is_enabled(self):
        key = base64.b64encode(bytes(range(32))).decode("ascii")
        sent = []
        with delivery_intent.scope("reply:legacy"):
            delivery_intent.call("sendMessage", {"text": "x"}, None,
                                 lambda: sent.append(1) or {"ok": True})
        self.assertIn(b"sendMessage", self.journal.read_bytes())
        with mock.patch.dict(os.environ, {storage_crypto.KEY_ENV: key}):
            delivery_intent.configure(self.journal, encrypt=True)
            with delivery_intent.scope("reply:legacy"):
                result = delivery_intent.call(
                    "sendMessage", {"text": "x"}, None,
                    lambda: sent.append(2) or {"ok": True})
            self.assertTrue(result["ok"])
            self.assertTrue(self.journal.read_bytes().startswith(b"TBJENC1:"))
            self.assertNotIn(b"sendMessage", self.journal.read_bytes())
        self.assertEqual(sent, [1])

    def test_transport_exception_is_ambiguous_and_never_retried(self):
        sent = []

        def fail_after_possible_write():
            sent.append("possibly-accepted")
            raise OSError("connection reset after write")

        with delivery_intent.scope("outbound:transport-error"):
            first = delivery_intent.call(
                "sendDocument", {"chat_id": 3}, (b"payload", "multipart"),
                fail_after_possible_write)
        self.assertTrue(first["ambiguous"])
        with delivery_intent.scope("outbound:transport-error"):
            second = delivery_intent.call(
                "sendDocument", {"chat_id": 3}, (b"payload", "multipart"),
                lambda: sent.append("duplicate") or {"ok": True})
        self.assertTrue(second["ambiguous"])
        self.assertEqual(sent, ["possibly-accepted"])

    def test_retention_expires_only_old_confirmed_without_source(self):
        with delivery_intent.scope("reply:expired"):
            delivery_intent.call("sendMessage", {"text": "old"}, None,
                                 lambda: {"ok": True})
        with delivery_intent.scope("outbound:ambiguous-retained"):
            delivery_intent.call("sendMessage", {"text": "maybe"}, None,
                                 lambda: {"ok": False, "ambiguous": True})
        # Age the confirmed event and ensure its source queue file is absent.
        confirmed_op = next(op for op, event in delivery_intent._latest.items()
                            if event.get("delivery_id") == "reply:expired")
        delivery_intent._latest[confirmed_op]["at"] = 1
        result = delivery_intent.compact(retention_seconds=1)
        self.assertEqual(result["expired"], 1)
        self.assertEqual(result["kept"], 1)
        self.assertNotIn(confirmed_op, delivery_intent._latest)
        self.assertTrue(any(event.get("state") == "AMBIGUOUS"
                            for event in delivery_intent._latest.values()))

    def test_retention_keeps_old_confirmed_while_source_queue_item_exists(self):
        source_dir = self.journal.parent / "requests"
        source_dir.mkdir(parents=True, exist_ok=True)
        (source_dir / "active.json").write_text("{}", encoding="utf-8")
        with delivery_intent.scope("reply:active"):
            delivery_intent.call("sendMessage", {"text": "active"}, None,
                                 lambda: {"ok": True})
        op = next(op for op, event in delivery_intent._latest.items()
                  if event.get("delivery_id") == "reply:active")
        delivery_intent._latest[op]["at"] = 1
        result = delivery_intent.compact(retention_seconds=1)
        self.assertEqual(result["expired"], 0)
        self.assertIn(op, delivery_intent._latest)

    def test_journal_key_rotation_requires_old_key_and_reads_with_new_key(self):
        key1 = bytes(range(32))
        key2 = bytes(reversed(range(32)))
        with mock.patch.dict(os.environ, {
                storage_crypto.KEY_ENV: base64.b64encode(key1).decode()}):
            delivery_intent.configure(self.journal, encrypt=True)
            with delivery_intent.scope("reply:rotate"):
                delivery_intent.call("sendMessage", {"text": "rotate"}, None,
                                     lambda: {"ok": True})
            count = delivery_intent.rotate_key(key1, key2)
            self.assertGreaterEqual(count, 1)
        with mock.patch.dict(os.environ, {
                storage_crypto.KEY_ENV: base64.b64encode(key2).decode()}):
            delivery_intent.configure(self.journal, encrypt=True)
            with delivery_intent.scope("reply:rotate"):
                result = delivery_intent.call(
                    "sendMessage", {"text": "rotate"}, None,
                    lambda: self.fail("rotated confirmed operation resent"))
            self.assertTrue(result["ok"])
        with self.assertRaises(storage_crypto.StorageKeyMismatch):
            delivery_intent.rotate_key(key1, bytes([9]) * 32)

    def test_journal_key_rotation_interruption_preserves_old_file(self):
        key1 = bytes(range(32))
        key2 = bytes(reversed(range(32)))
        with mock.patch.dict(os.environ, {
                storage_crypto.KEY_ENV: base64.b64encode(key1).decode()}):
            delivery_intent.configure(self.journal, encrypt=True)
            with delivery_intent.scope("reply:rotate-crash"):
                delivery_intent.call("sendMessage", {"text": "x"}, None,
                                     lambda: {"ok": True})
        original = self.journal.read_bytes()
        with mock.patch.object(delivery_intent.os, "replace",
                               side_effect=OSError("simulated replace failure")):
            with self.assertRaises(OSError):
                delivery_intent.rotate_key(key1, key2)
        self.assertEqual(self.journal.read_bytes(), original)
        self.assertEqual(list(self.journal.parent.glob(
            ".delivery-intents.rotate.*.tmp")), [])

    def test_encrypted_journal_accepts_legacy_windows_crlf(self):
        key = base64.b64encode(bytes(range(32))).decode("ascii")
        with mock.patch.dict(os.environ, {storage_crypto.KEY_ENV: key}):
            delivery_intent.configure(self.journal, encrypt=True)
            with delivery_intent.scope("reply:windows-crlf"):
                delivery_intent.call("sendMessage", {"text": "x"}, None,
                                     lambda: {"ok": True})
            raw = self.journal.read_bytes()
            self.journal.write_bytes(raw.replace(b"\n", b"\r\n"))
            delivery_intent.configure(self.journal, encrypt=True)
            with delivery_intent.scope("reply:windows-crlf"):
                result = delivery_intent.call(
                    "sendMessage", {"text": "x"}, None,
                    lambda: self.fail("CRLF journal replayed confirmed send"))
            self.assertTrue(result["ok"])

    def test_draft_prepared_intent_resumes_after_restart_with_stable_key(self):
        sent = []

        @delivery_intent.decorate("draft")
        def deliver(path):
            return delivery_intent.call(
                "sendMessage", {"chat_id": 5, "text": "draft"}, None,
                lambda: sent.append("sent") or {"ok": True})

        draft = Path("drafts") / "draft-456.json"
        def crash(point):
            if point == "after_prepared":
                raise SimulatedCrash()
        delivery_intent.set_crash_hook(crash)
        with self.assertRaises(SimulatedCrash):
            deliver(draft)
        delivery_intent.set_crash_hook(None)
        delivery_intent.configure(self.journal)
        self.assertTrue(deliver(draft)["ok"])
        self.assertEqual(sent, ["sent"])

    def test_compaction_keeps_latest_confirmed_and_ambiguous_tombstones(self):
        sent = []
        with delivery_intent.scope("reply:confirmed"):
            delivery_intent.call("sendMessage", {"text": "ok"}, None,
                                 lambda: sent.append("confirmed") or {"ok": True})
        def crash(point):
            if point == "after_sender_before_confirm":
                raise SimulatedCrash()
        delivery_intent.set_crash_hook(crash)
        with self.assertRaises(SimulatedCrash):
            with delivery_intent.scope("outbound:ambiguous"):
                delivery_intent.call("sendDocument", {"chat_id": 2},
                                     (b"payload", "multipart"),
                                     lambda: sent.append("accepted") or {"ok": True})
        delivery_intent.set_crash_hook(None)
        before = self.journal.read_text(encoding="utf-8").count("\n")
        kept = delivery_intent.compact()
        after = self.journal.read_text(encoding="utf-8").count("\n")
        self.assertEqual(kept["kept"], 2)
        self.assertEqual(kept["expired"], 0)
        self.assertEqual(after, 2)
        self.assertLess(after, before)
        delivery_intent.configure(self.journal)
        with delivery_intent.scope("reply:confirmed"):
            confirmed = delivery_intent.call(
                "sendMessage", {"text": "ok"}, None,
                lambda: sent.append("duplicate-confirmed") or {"ok": True})
        with delivery_intent.scope("outbound:ambiguous"):
            ambiguous = delivery_intent.call(
                "sendDocument", {"chat_id": 2}, (b"payload", "multipart"),
                lambda: sent.append("duplicate-ambiguous") or {"ok": True})
        self.assertTrue(confirmed["ok"])
        self.assertTrue(ambiguous["ambiguous"])
        self.assertEqual(sent, ["confirmed", "accepted"])

    def test_compaction_replace_failure_preserves_original_journal(self):
        with delivery_intent.scope("reply:stable"):
            delivery_intent.call("sendMessage", {"text": "x"}, None,
                                 lambda: {"ok": True})
        original = self.journal.read_bytes()
        with mock.patch.object(delivery_intent.os, "replace",
                               side_effect=OSError("simulated power loss")):
            with self.assertRaises(OSError):
                delivery_intent.compact()
        self.assertEqual(self.journal.read_bytes(), original)
        self.assertEqual(list(self.journal.parent.glob(".delivery-intents.*.tmp")), [])

    def test_draft_scope_identity_is_stable_for_same_queue_file(self):
        @delivery_intent.decorate("draft")
        def capture(path):
            return delivery_intent._local.scope["id"]

        draft = Path("drafts") / "draft-123.json"
        first = capture(draft)
        second = capture(draft)
        self.assertEqual(first, "draft:draft-123")
        self.assertEqual(second, first)

    def test_immediate_inline_update_has_stable_update_identity(self):
        sent = []
        @delivery_intent.decorate_update("update")
        def handle(update):
            return delivery_intent.call(
                "answerInlineQuery", {"inline_query_id": update["inline_query_id"]},
                None, lambda: sent.append(update["inline_query_id"]) or {"ok": True})
        self.assertTrue(handle({"update_id": 88, "inline_query_id": "iq-88"})["ok"])
        self.assertTrue(handle({"update_id": 88, "inline_query_id": "iq-88"})["ok"])
        self.assertEqual(sent, ["iq-88"])


if __name__ == "__main__":
    unittest.main()
