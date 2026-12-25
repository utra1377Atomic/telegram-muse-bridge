#!/usr/bin/env python3
"""Regression tests for the supervisor/OS/update-types/status/CI
audit (F/J/M/N/P/S/T/U).

Offline only: same harness as test_bridge (daemon copied to a temp
dir, api/log mocked, no real bot contact). Hook supervisor tests use
a fake sleeping daemon process in a temp bridge dir.
"""
import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from unittest import mock

try:
    from test_bridge import BridgeTestCase, USER, GROUP, STRANGER, FAKE_TOKEN
except ImportError:  # run as tests.test_supervisor_updates
    from tests.test_bridge import (BridgeTestCase, USER, GROUP,
                                   STRANGER, FAKE_TOKEN)

ROOT = pathlib.Path(__file__).resolve().parent.parent


def load_hook():
    spec = importlib.util.spec_from_file_location(
        "queue_wake_supervisor_test", ROOT / "hooks" / "queue_wake.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ---------------------------------------------------------------- policy
class UpdatePolicyTests(BridgeTestCase):
    def test_policy_table_covers_29_kinds_and_drives_allowed(self):
        policy = self.d.UPDATE_POLICY
        self.assertEqual(len(policy), 29)
        self.assertEqual(
            set(self.d._ALLOWED_UPDATES),
            {k for k, v in policy.items() if v["allowed"]})
        for dead in ("widget_query", "shared_widget_query",
                     "deleted_business_messages",
                     "message_reaction_count", "poll", "chat_boost",
                     "removed_chat_boost", "channel_post",
                     "edited_channel_post", "guest_message",
                     "shipping_query", "pre_checkout_query",
                     "managed_bot"):
            self.assertNotIn(dead, self.d._ALLOWED_UPDATES, dead)
            self.assertEqual(policy[dead]["policy"], "unsupported")

    def _synthetic(self, kind):
        u = {"id": USER}
        chat = {"id": GROUP}
        objs = {
            "message": self.msg("hi"),
            "edited_message": self.msg("edited"),
            "channel_post": self.msg("post", chat_id=-1009),
            "edited_channel_post": self.msg("post", chat_id=-1009),
            "business_connection": {"id": "bc1", "user": u,
                                    "user_chat_id": USER,
                                    "is_enabled": True, "can_reply": True},
            "business_message": dict(self.msg("biz"),
                                     business_connection_id="bc1"),
            "edited_business_message": dict(
                self.msg("biz edit"), business_connection_id="bc1"),
            "deleted_business_messages": {"business_connection_id": "bc1",
                                          "chat": chat,
                                          "message_ids": [1]},
            "message_reaction": {"chat": chat, "message_id": 7,
                                 "user": u, "old_reaction": [],
                                 "new_reaction": [{"type": "emoji",
                                                   "emoji": "👍"}]},
            "message_reaction_count": {"chat": chat, "message_id": 7,
                                       "reactions": []},
            "inline_query": {"id": "iq1", "from": u, "query": "q"},
            "chosen_inline_result": {"result_id": "1", "from": u,
                                     "query": "q",
                                     "inline_message_id": "im1"},
            "callback_query": {"id": "cb1", "from": u, "data": "x",
                               "chat_instance": "ci1",
                               "message": {"message_id": 5, "chat": chat,
                                           "date": 123}},
            "shipping_query": {"id": "s1", "from": u},
            "pre_checkout_query": {"id": "p1", "from": u},
            "purchased_paid_media": {"from": u,
                                     "paid_media_payload": "pp",
                                     "paid_media": [{"type": "photo"}]},
            "poll": {"id": "poll1", "question": "?", "options": []},
            "poll_answer": {"poll_id": "poll1", "user": u,
                            "option_ids": [0]},
            "my_chat_member": {"chat": chat, "from": u,
                               "old_chat_member": {"status": "member",
                                                   "user": {"id": 42}},
                               "new_chat_member": {"status": "kicked",
                                                   "user": {"id": 42}}},
            "chat_member": {"chat": chat, "from": u,
                            "old_chat_member": {"status": "left",
                                                "user": {"id": 43}},
                            "new_chat_member": {"status": "member",
                                                "user": {"id": 43}}},
            "chat_join_request": {"chat": chat, "from": {"id": 44},
                                  "user_chat_id": 44, "query_id": "jq1",
                                  "bio": "hi"},
            "chat_boost": {"chat": chat, "boost": {}},
            "removed_chat_boost": {"chat": chat},
            "managed_bot": {"user": u},
            "guest_message": self.msg("guest"),
            "stopped_message_generation": {"chat": {"id": USER},
                                           "draft_id": 9},
            "widget_query": {"id": "w1", "from": u},
            "shared_widget_query": {"id": "w2", "from": u},
            "subscription": {"user": u, "invoice_payload": "sub",
                             "is_canceled": False},
        }
        return objs[kind]

    def test_every_kind_follows_its_policy(self):
        queued = {"message", "business_message", "message_reaction",
                  "callback_query", "poll_answer", "chat_member",
                  "chat_join_request"}
        for kind, spec in self.d.UPDATE_POLICY.items():
            with self.subTest(kind=kind):
                self.reload(None)
                self.d.log = lambda *a, **k: None
                upd = {"update_id": 500, kind: self._synthetic(kind)}
                self.assertTrue(self.d.handle_update(upd))
                reqs = self.requests()
                if kind in queued:
                    self.assertEqual(len(reqs), 1, kind)
                    self.assertEqual(reqs[0]["kind"], kind)
                else:
                    # config (edited ignored / inline echo), notify,
                    # internal and unsupported never queue a worker.
                    self.assertEqual(reqs, [], kind)
                if spec["policy"] == "notify":
                    self.assertEqual(
                        self.d._STATUS["last_event"]["kind"], kind)

    def test_unknown_kind_logged_and_dropped(self):
        logs = []
        self.d.log = logs.append
        self.assertTrue(self.d.handle_update(
            {"update_id": 1, "some_future_kind": {"x": 1}}))
        self.assertEqual(self.requests(), [])
        self.assertTrue(any("no known kind" in m for m in logs))

    def test_widget_update_never_queued_or_answered(self):
        logs = []
        self.d.log = logs.append
        self.d.handle_update({"update_id": 2,
                              "widget_query": {"id": "w", "from": {"id": USER}}})
        self.assertEqual(self.requests(), [])
        self.assertNotIn("answerWidgetQuery", self.api_methods())
        self.assertTrue(any("widget_query" in m for m in logs))


# --------------------------------------------------------------- callback
class CallbackTests(BridgeTestCase):
    def _cb(self, **kw):
        cq = {"id": "cb-" + uuid.uuid4().hex[:6], "from": {"id": USER},
              "chat_instance": "ci-1", "data": "act"}
        cq.update(kw)
        return {"callback_query": cq}

    def test_inline_callback_queued_and_reply_edits_inline_message(self):
        self.d.handle_update(self._cb(inline_message_id="im-42"))
        (req,) = self.requests()
        self.assertIsNone(req["chat_id"])
        self.assertEqual(req["inline_message_id"], "im-42")
        self.assertEqual(req["chat_instance"], "ci-1")
        # No thinking message can be posted for an inline callback.
        self.assertNotIn("sendMessage", self.api_methods())
        _, path = self.write_queue(
            "replies", {"text": "done",
                        "buttons": [[{"text": "OK",
                                      "callback_data": "ok"}]]},
            req["id"])
        self.assertTrue(self.d.deliver_reply(path))
        (edit,) = self.api_payloads("editMessageText")
        self.assertEqual(edit["inline_message_id"], "im-42")
        self.assertEqual(edit["text"], "done")
        self.assertNotIn("chat_id", edit)
        self.assertIn("reply_markup", edit)
        self.assertEqual(self.requests(), [])

    def test_inline_edit_action(self):
        r = self.d.do_action(None, None, {}, {
            "type": "edit", "inline_message_id": "im-9", "text": "x"})
        self.assertTrue(r["ok"])
        (edit,) = self.api_payloads("editMessageText")
        self.assertEqual(edit, {"inline_message_id": "im-9", "text": "x"})

    def test_inaccessible_message_queues_against_chat(self):
        self.d.handle_update(self._cb(message={
            "message_id": 5, "chat": {"id": GROUP}, "date": 0}))
        (req,) = self.requests()
        self.assertEqual(req["chat_id"], GROUP)
        self.assertTrue(req["inaccessible_message"])
        _, path = self.write_queue("replies", {"text": "hi"}, req["id"])
        self.assertTrue(self.d.deliver_reply(path))
        (sent,) = [p for p in self.api_payloads("sendMessage")
                   if p.get("text") == "hi"]
        self.assertNotIn("reply_parameters", sent)

    def test_game_callback_answered_with_url_not_queued(self):
        self.reload({"game_url": "https://example.com/game"})
        self.d.handle_update(self._cb(game_short_name="g1",
                                      inline_message_id="im-1"))
        self.assertEqual(self.requests(), [])
        (ans,) = self.api_payloads("answerCallbackQuery")
        self.assertEqual(ans["url"], "https://example.com/game")

    def test_game_callback_without_url_alerts_not_queued(self):
        self.d.handle_update(self._cb(game_short_name="g1",
                                      inline_message_id="im-1"))
        self.assertEqual(self.requests(), [])
        (ans,) = self.api_payloads("answerCallbackQuery")
        self.assertTrue(ans["show_alert"])
        self.assertIn("not configured", ans["text"])

    def test_duplicate_tap_suppressed_while_pending(self):
        upd = self._cb(inline_message_id="im-7")
        self.d.handle_update(upd)
        upd2 = self._cb(inline_message_id="im-7")  # same data/user
        self.d.handle_update(upd2)
        self.assertEqual(len(self.requests()), 1)
        answers = self.api_payloads("answerCallbackQuery")
        self.assertEqual(len(answers), 2)
        self.assertIn("Already working", answers[1].get("text", ""))
        # After the worker replies, the same tap queues again.
        (req,) = self.requests()
        _, path = self.write_queue("replies", {"text": "ok"}, req["id"])
        self.assertTrue(self.d.deliver_reply(path))
        self.d.handle_update(self._cb(inline_message_id="im-7"))
        self.assertEqual(len(self.requests()), 1)

    def test_callback_without_reply_path_acked_not_queued(self):
        self.d.handle_update(self._cb())  # no message, no inline id
        self.assertEqual(self.requests(), [])
        (ans,) = self.api_payloads("answerCallbackQuery")
        self.assertIn("Not supported", ans["text"])

    def test_stranger_callback_not_queued(self):
        cq = {"id": "cb-s", "from": {"id": STRANGER}, "data": "x",
              "inline_message_id": "im-1", "chat_instance": "ci"}
        self.d.handle_update({"callback_query": cq})
        self.assertEqual(self.requests(), [])


# ------------------------------------------------------------ generic kinds
class GenericKindTests(BridgeTestCase):
    def test_reaction_actor_chat_and_message_id(self):
        self.d.handle_update({"message_reaction": {
            "chat": {"id": GROUP}, "message_id": 77,
            "actor_chat": {"id": -1005}, "old_reaction": [],
            "new_reaction": [{"type": "emoji", "emoji": "🔥"}]}})
        (req,) = self.requests()
        self.assertEqual(req["message_id"], 77)
        self.assertEqual(req["payload"]["actor_chat_id"], -1005)
        self.assertTrue(req["anonymous_actor"])
        self.assertNotIn("sendMessage", self.api_methods())  # no thinking

    def test_poll_answer_reply_path_is_private_chat(self):
        self.d.handle_update({"poll_answer": {
            "poll_id": "p1", "user": {"id": USER}, "option_ids": [1]}})
        (req,) = self.requests()
        self.assertEqual(req["chat_id"], USER)
        self.assertEqual(req["payload"]["option_ids"], [1])
        self.assertNotIn("sendMessage", self.api_methods())

    def test_chat_member_payload_old_new_no_thinking(self):
        self.d.handle_update({"chat_member": {
            "chat": {"id": GROUP}, "from": {"id": USER},
            "old_chat_member": {"status": "left", "user": {"id": 43}},
            "new_chat_member": {"status": "member", "user": {"id": 43}}}})
        (req,) = self.requests()
        self.assertEqual(req["payload"]["old_chat_member"]["status"],
                         "left")
        self.assertEqual(req["payload"]["new_chat_member"]["user_id"], 43)
        self.assertNotIn("sendMessage", self.api_methods())

    def test_join_request_approve_action(self):
        self.d.handle_update({"chat_join_request": {
            "chat": {"id": GROUP}, "from": {"id": 44},
            "user_chat_id": 44, "query_id": "jq-1", "bio": "please"}})
        (req,) = self.requests()
        self.assertEqual(req["join_query_id"], "jq-1")
        self.assertEqual(req["join_user_id"], 44)
        self.assertNotIn("sendMessage", self.api_methods())
        _, path = self.write_queue(
            "replies", {"actions": [{"type": "approve_join"}]}, req["id"])
        self.assertTrue(self.d.deliver_reply(path))
        (payload,) = self.api_payloads("approveChatJoinRequest")
        self.assertEqual(payload, {"chat_id": GROUP, "user_id": 44})

    def test_business_message_reply_carries_connection_id(self):
        msg = dict(self.msg("biz hi"), business_connection_id="bc-9")
        self.d.handle_update({"business_message": msg})
        (req,) = self.requests()
        self.assertEqual(req["kind"], "business_message")
        self.assertEqual(req["business_connection_id"], "bc-9")
        _, path = self.write_queue("replies", {"text": "answer"},
                                   req["id"])
        self.assertTrue(self.d.deliver_reply(path))
        sent = [p for p in self.api_payloads("sendMessage")
                if p.get("text") == "answer"]
        self.assertEqual(sent[0]["business_connection_id"], "bc-9")

    def test_notify_kinds_never_queue(self):
        for kind, obj in (
                ("business_connection",
                 {"id": "bc", "user": {"id": USER}, "is_enabled": True}),
                ("chosen_inline_result",
                 {"result_id": "1", "from": {"id": USER}, "query": "q"}),
                ("purchased_paid_media",
                 {"from": {"id": USER}, "paid_media_payload": "x",
                  "paid_media": []}),
                ("subscription", {"user": {"id": USER}}),
                ("my_chat_member",
                 {"chat": {"id": GROUP}, "from": {"id": USER},
                  "old_chat_member": {"status": "member",
                                      "user": {"id": 1}},
                  "new_chat_member": {"status": "kicked",
                                      "user": {"id": 1}}})):
            self.d.handle_update({kind: obj})
            self.assertEqual(self.d._STATUS["last_event"]["kind"], kind)
        self.assertEqual(self.requests(), [])


# ------------------------------------------------------------------ status
class StatusFileTests(BridgeTestCase):
    def test_status_json_fields_and_no_secret(self):
        self.d._beat("poller")
        self.d._beat("delivery")
        self.d._beat("sweeper")
        self.write_queue("requests", {"chat_id": USER})
        self.assertTrue(self.d._write_status())
        snap = json.loads((self.tmp / "status.json").read_text())
        for key in ("version", "pid", "started_at", "uptime_s",
                    "heartbeats", "heartbeat_thresholds",
                    "last_poll_ok_at", "last_poll_error", "offset",
                    "counts", "state"):
            self.assertIn(key, snap)
        for key in ("pending", "processing", "failed", "dead_letter",
                    "media_pending", "album_pending", "outbound",
                    "retry", "oldest_request_age_s"):
            self.assertIn(key, snap["counts"])
        self.assertEqual(snap["state"], "healthy")
        self.assertNotIn(FAKE_TOKEN, json.dumps(snap))
        if os.name != "nt":
            mode = (self.tmp / "status.json").stat().st_mode & 0o777
            self.assertEqual(mode, 0o600)

    def test_one_stale_thread_makes_status_stale(self):
        now = time.time()
        with self.d._STATUS_LOCK:
            self.d._STATUS["heartbeats"] = {
                "poller": now, "delivery": now - 10000, "sweeper": now}
        snap = self.d._status_snapshot(now)
        self.assertEqual(snap["state"], "stale")
        self.assertEqual(snap["stale_threads"], ["delivery"])
        self.d._write_status(now)
        text = self.d.status_text()
        self.assertIn("state: stale", text)
        self.assertIn("delivery", text)

    def test_status_text_healthy_from_status_json(self):
        for name in ("poller", "delivery", "sweeper"):
            self.d._beat(name)
        self.d._write_status()
        text = self.d.status_text()
        self.assertIn("state: healthy", text)
        self.assertIn("queued requests: 0", text)


# ------------------------------------------------------------------ poller
class PollerTests(BridgeTestCase):
    def _fail(self, result):
        self.d.api = mock.MagicMock(return_value=result)

    def test_429_retry_after_honoured_in_full(self):
        self._fail({"ok": False, "error_code": 429,
                    "description": "flood",
                    "parameters": {"retry_after": 3600}})
        _, _, sleep_s = self.d.poll_once(0, {})
        self.assertEqual(sleep_s, 3601)  # no 60s cap

    def test_network_backoff_exponential(self):
        self._fail({"ok": False, "transient": True,
                    "description": "dns"})
        sleeps = [self.d.poll_once(0, {})[2] for _ in range(4)]
        # bases 2,4,8,16 plus <=25% jitter
        for got, base in zip(sleeps, (2, 4, 8, 16)):
            self.assertGreaterEqual(got, base)
            self.assertLessEqual(got, base * 1.25 + 0.001)

    def test_revoked_token_exits_after_repeated_auth_failure(self):
        self._fail({"ok": False, "error_code": 401,
                    "description": "unauthorized"})
        for _ in range(self.d._POLL_AUTH_MAX - 1):
            self.d.poll_once(0, {})
        with self.assertRaises(self.d._FatalExit) as ctx:
            self.d.poll_once(0, {})
        self.assertEqual(ctx.exception.exit_code, 78)
        self.assertTrue(self.d._STATUS["fatal_error"])

    def test_success_resets_streaks_and_records_poll_ok(self):
        self._fail({"ok": False, "error_code": 500,
                    "description": "boom"})
        self.d.poll_once(0, {})
        self.assertEqual(self.d._STATUS["poll_error_streak"], 1)
        self.d.api = mock.MagicMock(
            return_value={"ok": True, "result": []})
        self.d.poll_once(0, {})
        self.assertEqual(self.d._STATUS["poll_error_streak"], 0)
        self.assertIsNotNone(self.d._STATUS["last_poll_ok_at"])


# ------------------------------------------------------------- media / idle
class MediaAndIdleTests(BridgeTestCase):
    def test_download_deadline_stops_slow_drip(self):
        self.d.api = mock.MagicMock(return_value={
            "ok": True, "result": {"file_path": "photos/x.jpg"}})
        clock = [1000.0]

        class SlowResp:
            fp = None
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self, n=-1):
                clock[0] += 100  # each chunk takes 100s
                return b"x" * 1024
        self.d._OPENER = mock.MagicMock()
        self.d._OPENER.open.return_value = SlowResp()
        with mock.patch.object(self.d.time, "monotonic",
                               side_effect=lambda: clock[0]):
            result = self.d.download_media(
                {"photo": [{"file_id": "f1", "file_size": 10}]}, "rid-dl")
        self.assertIn("deadline", result["error"])
        self.assertFalse(
            (self.d.QUEUE / "media" / "rid-dl.jpg").exists())

    def test_media_queue_is_bounded(self):
        d = self.d
        # Fill the waiting queue without starting workers consuming:
        # pre-mark workers started and block the pool by filling.
        with d._media_queue_lock:
            d._media_workers_started = True
        try:
            accepted = 0
            for i in range(d._MEDIA_QUEUE_MAX + 5):
                if d.submit_media(f"rid-{i}"):
                    accepted += 1
            self.assertEqual(accepted, d._MEDIA_QUEUE_MAX)
            self.assertFalse(d.submit_media("rid-overflow"))
            # Duplicate submit of a queued rid is a no-op success.
            self.assertTrue(d.submit_media("rid-0"))
        finally:
            with d._media_queue_lock:
                d._media_queued.clear()
            while not d._media_queue.empty():
                d._media_queue.get_nowait()
                d._media_queue.task_done()

    def test_inline_sweep_idle_does_not_parse_requests(self):
        # A pending-looking request exists, but the hint set is known
        # empty: sweep must not scan/parse (returns 0, no fallback).
        rid, _ = self.write_queue("requests", {
            "kind": "inline_query", "inline_state": "pending",
            "inline_deadline_ts": time.time() - 10,
            "inline_query_id": "q1", "text": "x"})
        with self.d._inline_hint_lock:
            self.d._inline_pending_hint = set()
        self.assertEqual(self.d.sweep_inline_deadlines(), 0)
        self.assertNotIn("answerInlineQuery", self.api_methods())
        # Unknown hint (restart): one scan finds and sweeps it.
        with self.d._inline_hint_lock:
            self.d._inline_pending_hint = None
        self.assertEqual(self.d.sweep_inline_deadlines(), 1)
        self.assertIn("answerInlineQuery", self.api_methods())

    def test_delivery_pass_skips_backing_off_without_parsing(self):
        rid, path = self.write_queue("replies", {"text": "later"})
        self.d._note_next_try(path, time.time() + 3600)
        # Corrupt the content without changing size/mtime_ns is hard;
        # instead prove the skip: api must not be called and the file
        # must stay (a parse would deliver or park it).
        self.d._delivery_pass()
        self.assertTrue(path.exists())
        self.assertEqual(self.api_calls, [])

    def test_history_tail_reads_end_of_large_file(self):
        lines = []
        for i in range(20000):
            lines.append(json.dumps(
                {"ts": i, "role": "user", "text": f"old-{i}",
                 "chat_id": 999, "thread": None}))
        for i in range(5):
            lines.append(json.dumps(
                {"ts": 30000 + i, "role": "user", "text": f"new-{i}",
                 "chat_id": USER, "thread": None}))
        self.d.HISTORY.write_text("\n".join(lines) + "\n",
                                  encoding="utf-8")
        tail = self.d.history_tail(3, chat_id=USER)
        self.assertEqual([e["text"] for e in tail],
                         ["new-2", "new-3", "new-4"])

    def test_log_rotation_keeps_backups(self):
        # Fresh module load: the harness mocks d.log, rotation needs
        # the real one. Stdout noise is captured by unittest -v only.
        import contextlib
        import io
        import importlib.util as iu
        spec = iu.spec_from_file_location("daemon_log_test",
                                          self.tmp / "daemon.py")
        mod = iu.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod._LOG_MAX_BYTES = 200
        with contextlib.redirect_stdout(io.StringIO()):
            for i in range(30):
                mod.log(f"line {i} " + "x" * 50)
            mod._log_state["writes"] = 100  # force rotation check
            mod.log("trigger rotation")
        self.assertTrue((self.tmp / "daemon.log.1").exists())
        if mod._log_state["fh"]:
            mod._log_state["fh"].close()

# ------------------------------------------------------------ instance lock
class InstanceLockTests(BridgeTestCase):
    def test_daemon_writes_pid_and_start_record(self):
        fh = open(self.tmp / "daemon.instance.lock", "a+b")
        try:
            self.assertTrue(self.d.acquire_instance_lock(fh))
            record = self.d._write_instance_info(fh)
            self.assertEqual(record["pid"], os.getpid())
            lines = (self.tmp / "daemon.pid").read_text().splitlines()
            self.assertEqual(int(lines[0]), os.getpid())
            self.assertAlmostEqual(float(lines[1]),
                                   record["started_at"], places=3)
            # Second lock attempt on a separate handle fails.
            fh2 = open(self.tmp / "daemon.instance.lock", "a+b")
            try:
                if os.name != "nt":
                    # flock is per open-file-description: must fail
                    self.assertFalse(
                        self.d.acquire_instance_lock(fh2))
            finally:
                fh2.close()
        finally:
            fh.close()


# ------------------------------------------------------------ hook supervisor
class HookSupervisorTests(unittest.TestCase):
    def setUp(self):
        self.hook = load_hook()
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix="bridge-sup-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / "daemon.py").write_text(
            "import time\ntime.sleep(60)\n", encoding="utf-8")
        (self.tmp / "config.json").write_text(json.dumps({
            "allowed_user_ids": [USER], "allowed_chat_ids": [],
            "bot_token": FAKE_TOKEN}), encoding="utf-8")
        self.procs = []
        self.addCleanup(self._kill_procs)

    def _kill_procs(self):
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

    def _spawn_fake_daemon(self):
        proc = subprocess.Popen(
            [sys.executable, "-u", str(self.tmp / "daemon.py")],
            cwd=str(self.tmp))
        self.procs.append(proc)
        started = time.time()
        (self.tmp / "daemon.instance.lock").write_text(json.dumps(
            {"pid": proc.pid, "started_at": started,
             "version": "test"}) + "\n", encoding="utf-8")
        (self.tmp / "daemon.pid").write_text(
            f"{proc.pid}\n{started}\n", encoding="utf-8")
        return proc, started

    def _write_status(self, pid, stale_thread=None):
        now = time.time()
        beats = {"poller": now, "delivery": now, "sweeper": now}
        if stale_thread:
            beats[stale_thread] = now - 10000
        (self.tmp / "status.json").write_text(json.dumps({
            "pid": pid, "heartbeats": beats,
            "heartbeat_thresholds": self.hook.HEARTBEAT_THRESHOLDS,
            "state": "stale" if stale_thread else "healthy"}),
            encoding="utf-8")

    def test_argv_identity_rejects_editor(self):
        bridge = self.tmp
        self.assertTrue(self.hook._argv_is_daemon(
            ["/usr/bin/python3", "-u", str(bridge / "daemon.py")],
            bridge))
        self.assertFalse(self.hook._argv_is_daemon(
            ["vim", str(bridge / "daemon.py")], bridge))
        self.assertFalse(self.hook._argv_is_daemon(
            ["/usr/bin/python3", "/etc/other/daemon.py"], bridge))
        self.assertFalse(self.hook._argv_is_daemon(
            ["grep", "daemon.py"], bridge))

    def test_lock_probe_never_writes(self):
        lock = self.tmp / "daemon.instance.lock"
        self.assertFalse(self.hook._instance_lock_held(self.tmp))
        self.assertFalse(lock.exists())  # probe created nothing
        lock.write_text('{"pid": 123}\n', encoding="utf-8")
        before = lock.read_bytes()
        mtime = lock.stat().st_mtime_ns
        self.assertFalse(self.hook._instance_lock_held(self.tmp))
        self.assertEqual(lock.read_bytes(), before)
        self.assertEqual(lock.stat().st_mtime_ns, mtime)

    def test_health_stale_if_any_thread_stale(self):
        self._write_status(4242, stale_thread="delivery")
        fresh, stale, _ = self.hook._daemon_health(
            self.tmp, {"pid": 4242})
        self.assertFalse(fresh)
        self.assertEqual(stale, ["delivery"])
        self._write_status(4242)
        fresh, stale, _ = self.hook._daemon_health(
            self.tmp, {"pid": 4242})
        self.assertTrue(fresh)

    @unittest.skipIf(os.name == "nt", "POSIX process identity")
    def test_managed_stale_daemon_is_killed(self):
        proc, _ = self._spawn_fake_daemon()
        self._write_status(proc.pid, stale_thread="poller")
        # Age the process past the startup grace via started_at in
        # the past is wrong for identity; instead shrink grace.
        orig = self.hook.STARTUP_GRACE_SECS
        self.hook.STARTUP_GRACE_SECS = 0
        try:
            info = self.hook.load_bridge(self.tmp)
            status = self.hook.ensure_daemon(info, "managed")
        finally:
            self.hook.STARTUP_GRACE_SECS = orig
        self.assertEqual(status, "killed-stale-managed")
        proc.wait(timeout=5)
        self.assertIsNotNone(proc.poll())

    @unittest.skipIf(os.name == "nt", "POSIX zombie reaping")
    def test_pid_alive_reaps_zombie_child_without_proc(self):
        # macOS CI: a killed daemon that is our child stays a zombie
        # answering kill(pid, 0); without /proc the hook reported
        # "would not die". _pid_alive must reap and report dead.
        proc = subprocess.Popen(
            [sys.executable, "-c", "pass"])
        self.procs.append(proc)
        deadline = time.time() + 5
        while time.time() < deadline and self.hook._pid_alive(proc.pid):
            time.sleep(0.05)
        self.assertFalse(self.hook._pid_alive(proc.pid))

    @unittest.skipIf(os.name == "nt", "POSIX process identity")
    def test_managed_fresh_daemon_left_alone(self):
        proc, _ = self._spawn_fake_daemon()
        self._write_status(proc.pid)
        info = self.hook.load_bridge(self.tmp)
        self.assertEqual(self.hook.ensure_daemon(info, "managed"),
                         "running")
        self.assertIsNone(proc.poll())

    def test_keepalive_managed_not_running_is_error(self):
        code, payload = self.hook.run(
            ["--keepalive-only", "--daemon-managed",
             "--bridge-dir", str(self.tmp)])
        self.assertEqual(code, 1)
        self.assertEqual(payload["daemon"], "not-running-managed")
        self.assertIn("error", payload)
        self.assertFalse(payload["wake"])


# ------------------------------------------------------------------ scripts
class ScriptStaticTests(unittest.TestCase):
    def read(self, rel):
        return (ROOT / rel).read_text(encoding="utf-8")

    def test_systemd_units_have_watchdog_and_limits(self):
        unit = self.read("scripts/linux/telegram-muse-bridge.service")
        for needle in ("Type=notify", "WatchdogSec=", "StartLimitBurst=",
                       "RestartPreventExitStatus=78", "TimeoutStartSec=",
                       "__EXTRA_READWRITE_PATHS__"):
            self.assertIn(needle, unit)

    def test_windows_scripts_hardening_and_limits(self):
        install = self.read("scripts/windows/install-task.ps1")
        for needle in ("icacls", "SkipAclHardening", "WindowsApps",
                       "Interactive", "19045", "keepalive.log",
                       "DPAPI"):
            self.assertIn(needle, install)
        uninstall = self.read("scripts/windows/uninstall-task.ps1")
        self.assertIn("CreationDate", uninstall)
        self.assertIn("daemon.instance.lock", uninstall)
        run = self.read("scripts/windows/run-daemon.ps1")
        self.assertIn("78", run)

    def test_ci_matrix_and_pinning(self):
        ci = self.read(".github/workflows/ci.yml")
        for needle in ("ubuntu-latest", "windows-latest", "macos-latest",
                       '"3.11"', '"3.12"', '"3.13"',
                       "systemd-analyze verify", "bash -n",
                       "scriptblock"):
            self.assertIn(needle, ci)
        for line in ci.splitlines():
            if "uses:" in line:
                self.assertRegex(line, r"@[0-9a-f]{40}\b", line)
        # Web uploads drop the exec bit: shell scripts must be run
        # via bash explicitly, never executed bare.
        self.assertIn("bash scripts/linux/install.sh", ci)
        for line in ci.splitlines():
            stripped = line.strip()
            self.assertFalse(
                stripped.startswith(("scripts/", "hooks/"))
                and stripped.endswith(".sh")
                or stripped.startswith("scripts/linux/install.sh "),
                f"bare shell-script execution in CI: {line}")

    def test_python_minimum_consistent(self):
        for rel in ("README.md", "INSTALL.md", "ARCHITECTURE.md",
                    "scripts/linux/install.sh"):
            text = self.read(rel)
            self.assertNotIn("3.10", text, rel)
            self.assertIn("3.11", text, rel)

    @unittest.skipIf(os.name == "nt", "bash installer")
    def test_install_sh_renders_escaped_units(self):
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="bridge-render-"))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        bridge = tmp / "bridge %dir$x"
        (bridge / "hooks").mkdir(parents=True)
        shutil.copy(ROOT / "daemon.py", bridge / "daemon.py")
        shutil.copy(ROOT / "bridge_config.py", bridge / "bridge_config.py")
        shutil.copy(ROOT / "storage_crypto.py", bridge / "storage_crypto.py")
        shutil.copy(ROOT / "delivery_intent.py", bridge / "delivery_intent.py")
        shutil.copy(ROOT / "hooks" / "keepalive.py",
                    bridge / "hooks" / "keepalive.py")
        cfg = {"allowed_user_ids": [USER], "allowed_chat_ids": [],
               "bot_token": FAKE_TOKEN,
               "queue_dir": str(tmp / "external queue")}
        (bridge / "config.json").write_text(json.dumps(cfg),
                                            encoding="utf-8")
        out = tmp / "units"
        proc = subprocess.run(
            ["bash", str(ROOT / "scripts/linux/install.sh"),
             "--bridge-dir", str(bridge), "--render-units", str(out)],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        unit = (out / "telegram-muse-bridge.service").read_text()
        self.assertIn("%%dir$$x", unit)          # % and $ escaped
        self.assertIn("external queue", unit)    # ReadWritePaths
        self.assertNotIn("__BRIDGE", unit)
        self.assertTrue((tmp / "external queue").is_dir())


if __name__ == "__main__":
    unittest.main(verbosity=2)
