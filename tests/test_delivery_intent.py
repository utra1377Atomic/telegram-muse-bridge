import tempfile
import unittest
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
