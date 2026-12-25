#!/usr/bin/env python3
"""Regression tests for the inbound-path audit fixes (A/B/C/D/E/K/L):

A media placeholder recovery, B album manifest/generation/dedup,
C deterministic-rid update dedup, D state missing/ok/corrupt,
E poison-update dead letters, K history locking/rotation,
L atomic_write/load_json_status/quarantine.

Offline only: same harness as test_bridge (daemon copied to a temp
dir, api/log mocked, no real bot contact).
"""
import inspect
import json
import os
import pathlib
import threading
import time
import unittest
import uuid
from unittest import mock

try:
    from test_bridge import (BridgeTestCase, USER, GROUP, FAKE_TOKEN,
                           load_daemon, read_text_retry)
except ImportError:  # run as tests.test_input_recovery
    from tests.test_bridge import (BridgeTestCase, USER, GROUP,
                                   FAKE_TOKEN, load_daemon,
                                   read_text_retry)


class RecoveryTestCase(BridgeTestCase):
    def restart(self, overrides=None):
        """Simulate a daemon restart in the SAME directory (crash
        recovery): cancel in-memory album timers, re-import daemon."""
        albums = getattr(self.d, "_albums", {})
        for alb in list(albums.values()):
            if alb.get("timer"):
                alb["timer"].cancel()
        albums.clear()
        self.d = load_daemon(self.tmp, overrides)
        self.api_calls = []
        self.api_mock = mock.MagicMock(side_effect=self._fake_api)
        self.d.api = self.api_mock
        self.logs = []
        self.d.log = lambda msg: self.logs.append(str(msg))

    def setUp(self):
        super().setUp()
        self.logs = []
        self.d.log = lambda msg: self.logs.append(str(msg))

    def write_request(self, data, rid=None):
        rid = rid or str(uuid.uuid4())
        data = dict(data, id=rid)
        self.d.atomic_write(self.d.QUEUE / "requests" / f"{rid}.json", data)
        return rid

    def read_request(self, rid):
        return json.loads(read_text_retry(
            self.d.QUEUE / "requests" / f"{rid}.json"))

    def fake_download_ok(self, calls=None):
        def fake(msg, rid):
            kind = next(k for k in ("photo", "video", "document",
                                    "voice", "audio") if k in msg)
            obj = msg[kind]
            if isinstance(obj, list):
                obj = obj[-1]
            if calls is not None:
                calls.append((obj.get("file_id"), rid))
            dest = self.d.QUEUE / "media" / f"{rid}.jpg"
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"fake-media")
            return {"kind": kind, "file_id": obj.get("file_id"),
                    "path": str(dest)}
        return fake


# ---------------------------------------------------------------- A
class MediaRecoveryTests(RecoveryTestCase):
    def test_placeholder_stores_media_source_before_download(self):
        started, release = threading.Event(), threading.Event()

        def blocking(msg, rid):
            started.set()
            release.wait(5)
            return {"kind": "photo", "file_id": "f1", "path": "/x.jpg"}
        self.d.download_media = mock.MagicMock(side_effect=blocking)
        self.d.handle_message(self.msg(
            None, message_id=5,
            photo=[{"file_id": "small"}, {"file_id": "f1",
                                          "file_size": 123}]))
        self.assertTrue(started.wait(2))
        (req,) = self.requests()          # placeholder already durable
        self.assertTrue(req["media_pending"])
        self.assertEqual(req["media_source"],
                         {"kind": "photo", "file_id": "f1",
                          "file_size": 123})
        self.assertIn("media_attempts", req)
        self.assertIn("media_next_try", req)
        release.set()
        self.assertTrue(self.wait_for(
            lambda: not self.requests()[0]["media_pending"]))

    def test_crash_during_download_recovers_after_restart(self):
        # Placeholder as left by a crash mid-download.
        rid = self.write_request({
            "kind": "message", "chat_id": USER, "user_id": USER,
            "message_id": 5, "text": "pic", "media_pending": True,
            "media": {"kind": "pending", "downloading": True},
            "media_source": {"kind": "photo", "file_id": "f1",
                             "file_size": 10},
            "media_attempts": 1, "media_next_try": 0})
        self.restart()
        calls = []
        self.d.download_media = mock.MagicMock(
            side_effect=self.fake_download_ok(calls))
        self.assertEqual(self.d.recover_media_pending(inline=True), 1)
        req = self.read_request(rid)
        self.assertFalse(req["media_pending"])
        self.assertEqual(req["media"]["file_id"], "f1")
        self.assertTrue(pathlib.Path(req["media"]["path"]).exists())
        self.assertEqual(calls, [("f1", rid)])

    def test_failed_download_retries_then_terminal_after_5(self):
        rid = self.write_request({
            "kind": "message", "chat_id": USER, "text": "",
            "media_pending": True,
            "media_source": {"kind": "document", "file_id": "doc1",
                             "file_size": 1},
            "media_attempts": 3, "media_next_try": 0})
        self.d.download_media = mock.MagicMock(return_value={
            "kind": "document", "file_id": "doc1", "error": "boom"})
        self.d.recover_media_pending(inline=True)      # attempt 4
        req = self.read_request(rid)
        self.assertTrue(req["media_pending"])
        self.assertEqual(req["media_attempts"], 4)
        self.assertGreater(req["media_next_try"], time.time())
        # Backoff not yet due: recovery must not retry early.
        self.d.recover_media_pending(inline=True)
        self.assertEqual(self.d.download_media.call_count, 1)
        req["media_next_try"] = 0
        self.d.atomic_write(self.d.QUEUE / "requests" / f"{rid}.json", req)
        self.d.recover_media_pending(inline=True)      # attempt 5
        req = self.read_request(rid)
        self.assertFalse(req["media_pending"])         # terminal
        self.assertEqual(req["media_attempts"], 5)
        self.assertEqual(req["media"]["error"], "boom")
        self.assertIn("media_error", req)

    def test_legacy_placeholder_without_file_id_terminal(self):
        rid = self.write_request({
            "kind": "message", "chat_id": USER, "text": "",
            "media_pending": True,
            "media": {"kind": "pending", "downloading": True}})
        self.d.download_media = mock.MagicMock()
        self.d.recover_media_pending(inline=True)
        req = self.read_request(rid)
        self.assertFalse(req["media_pending"])
        self.assertIn("cannot recover", req["media"]["error"])
        self.d.download_media.assert_not_called()
        self.assertTrue(any("terminal" in line for line in self.logs))

    def test_cancelled_and_replied_requests_untouched(self):
        base = {"kind": "message", "chat_id": USER, "text": "",
                "media_pending": True,
                "media_source": {"kind": "photo", "file_id": "f",
                                 "file_size": 1},
                "media_attempts": 0, "media_next_try": 0}
        rid_cancel = self.write_request(base)
        rid_reply = self.write_request(base)
        self.d.add_cancelled([rid_cancel])
        self.d.atomic_write(self.d.QUEUE / "replies" / f"{rid_reply}.json",
                            {"text": "done"})
        before = {r: (self.d.QUEUE / "requests" / f"{r}.json").read_bytes()
                  for r in (rid_cancel, rid_reply)}
        self.d.download_media = mock.MagicMock(
            side_effect=self.fake_download_ok())
        self.d.recover_media_pending(inline=True)
        self.d.download_media.assert_not_called()
        for r, blob in before.items():
            self.assertEqual(
                (self.d.QUEUE / "requests" / f"{r}.json").read_bytes(), blob)

    def test_inflight_guard_prevents_duplicate_download(self):
        rid = self.write_request({
            "kind": "message", "chat_id": USER, "text": "",
            "media_pending": True,
            "media_source": {"kind": "photo", "file_id": "f",
                             "file_size": 1},
            "media_attempts": 0, "media_next_try": 0})
        started, release = threading.Event(), threading.Event()
        calls = []

        def blocking(msg, r):
            calls.append(r)
            started.set()
            release.wait(5)
            return {"kind": "photo", "file_id": "f", "path": "/x.jpg"}
        self.d.download_media = mock.MagicMock(side_effect=blocking)
        t = threading.Thread(target=self.d.recover_media_pending,
                             kwargs={"inline": True})
        t.start()
        self.assertTrue(started.wait(2))
        # Concurrent recovery/process attempts must not re-download.
        self.assertEqual(self.d._process_media_pending(rid), "inflight")
        release.set()
        t.join(5)
        self.assertEqual(calls, [rid])
        self.assertFalse(self.read_request(rid)["media_pending"])

    def test_download_streams_to_tmp_then_replaces(self):
        class Resp:
            def __init__(self, chunks):
                self.chunks = list(chunks)
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self, n):
                return self.chunks.pop(0) if self.chunks else b""
        self.d.api = mock.MagicMock(return_value={
            "ok": True, "result": {"file_path": "photos/a.jpg"}})
        self.d._OPENER = mock.MagicMock()
        self.d._OPENER.open.return_value = Resp([b"hello ", b"world"])
        rid = str(uuid.uuid4())
        media = self.d.download_media(
            {"photo": [{"file_id": "f", "file_size": 11}]}, rid)
        self.assertEqual(pathlib.Path(media["path"]).read_bytes(),
                         b"hello world")
        leftovers = [p.name for p in (self.d.QUEUE / "media").glob(".*")]
        self.assertEqual(leftovers, [])

    def test_download_failure_leaves_no_partial_or_tmp(self):
        class Resp:
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def read(self, n):
                raise ConnectionError("dropped")
        self.d.api = mock.MagicMock(return_value={
            "ok": True, "result": {"file_path": "photos/a.jpg"}})
        self.d._OPENER = mock.MagicMock()
        self.d._OPENER.open.return_value = Resp()
        rid = str(uuid.uuid4())
        media = self.d.download_media(
            {"photo": [{"file_id": "f", "file_size": 11}]}, rid)
        self.assertIn("error", media)
        self.assertEqual(list((self.d.QUEUE / "media").glob("*")), [])

    def test_recovery_wired_into_startup_and_sweeper(self):
        main_src = inspect.getsource(self.d.main)
        self.assertLess(main_src.index("acquire_instance_lock"),
                        main_src.index("recover_media_pending()"))
        self.assertIn("recover_media_pending()",
                      inspect.getsource(self.d.reply_loop))


# ---------------------------------------------------------------- B
class AlbumRecoveryTests(RecoveryTestCase):
    def album_msg(self, message_id, file_id, group="album-1",
                  caption=None, update_id=None):
        extra = {"media_group_id": group,
                 "photo": [{"file_id": file_id, "file_size": 5}]}
        if caption:
            extra["caption"] = caption
        return self.msg(None, message_id=message_id, **extra)

    def settled(self):
        return [r for r in self.requests() if not r.get("media_pending")]

    def test_manifest_has_media_source_per_item(self):
        self.reload({"album_debounce_ms": 60000})
        self.d.log = lambda msg: None
        self.d.download_media = mock.MagicMock(
            side_effect=self.fake_download_ok())
        self.d.handle_album_message(self.album_msg(10, "f0", caption="a"),
                                    update_id=100)
        self.d.handle_album_message(self.album_msg(11, "f1", caption="b"),
                                    update_id=101)
        (req,) = self.requests()
        self.assertTrue(req["media_pending"])
        self.assertEqual(
            [(a["message_id"], a["media_source"]["file_id"], a["caption"])
             for a in req["album_items"]],
            [(10, "f0", "a"), (11, "f1", "b")])
        self.assertEqual(req["update_id"], 100)  # first item's uid

    def test_album_recovers_from_manifest_after_restart(self):
        self.reload({"album_debounce_ms": 60000})
        self.d.log = lambda msg: None
        self.d.download_media = mock.MagicMock(
            side_effect=self.fake_download_ok())
        self.d.handle_album_message(self.album_msg(10, "f0", caption="a"),
                                    update_id=100)
        self.d.handle_album_message(self.album_msg(11, "f1", caption="b"),
                                    update_id=101)
        (before,) = self.requests()
        self.restart({"album_debounce_ms": 20})
        calls = []
        self.d.download_media = mock.MagicMock(
            side_effect=self.fake_download_ok(calls))
        self.d.recover_media_pending()   # re-arms debounce timer
        self.assertTrue(self.wait_for(lambda: len(self.settled()) == 1))
        (req,) = self.requests()
        self.assertEqual(req["id"], before["id"])   # same logical request
        self.assertEqual([i["file_id"] for i in req["media_items"]],
                         ["f0", "f1"])
        self.assertIn("a", req["text"])
        self.assertIn("b", req["text"])

    def test_late_member_after_restart_joins_manifest_album(self):
        self.reload({"album_debounce_ms": 60000})
        self.d.log = lambda msg: None
        self.d.download_media = mock.MagicMock(
            side_effect=self.fake_download_ok())
        self.d.handle_album_message(self.album_msg(10, "f0"), update_id=100)
        (before,) = self.requests()
        self.restart({"album_debounce_ms": 20})
        self.d.download_media = mock.MagicMock(
            side_effect=self.fake_download_ok())
        # Redelivered/late second member adopts the pending manifest.
        rid = self.d.handle_album_message(self.album_msg(11, "f1"),
                                          update_id=101)
        self.assertEqual(rid, before["id"])
        self.assertTrue(self.wait_for(lambda: len(self.settled()) == 1))
        (req,) = self.requests()
        self.assertEqual([i["file_id"] for i in req["media_items"]],
                         ["f0", "f1"])

    def test_stale_timer_generation_cannot_flush_early(self):
        self.reload({"album_debounce_ms": 60000})
        self.d.log = lambda msg: None
        self.d.download_media = mock.MagicMock(
            side_effect=self.fake_download_ok())
        self.d.handle_album_message(self.album_msg(10, "f0"), update_id=100)
        key = next(iter(self.d._albums))
        stale_gen = self.d._albums[key]["generation"]
        self.d.handle_album_message(self.album_msg(11, "f1"), update_id=101)
        # The cancelled timer's callback fires late: must be a no-op.
        self.d._flush_album(key, stale_gen)
        (req,) = self.requests()
        self.assertTrue(req["media_pending"])       # not flushed early
        self.assertIn(key, self.d._albums)          # album intact
        self.d._flush_album(key, self.d._albums[key]["generation"])
        (req,) = self.requests()
        self.assertFalse(req["media_pending"])
        self.assertEqual(len(req["media_items"]), 2)

    def test_duplicate_member_deduped_and_sorted_by_message_id(self):
        self.reload({"album_debounce_ms": 60000})
        self.d.log = lambda msg: None
        self.d.download_media = mock.MagicMock(
            side_effect=self.fake_download_ok())
        self.d.handle_album_message(
            self.album_msg(12, "f2", caption="third"), update_id=102)
        self.d.handle_album_message(
            self.album_msg(10, "f0", caption="first"), update_id=100)
        self.d.handle_album_message(
            self.album_msg(10, "f0", caption="first"), update_id=100)
        self.d.handle_album_message(
            self.album_msg(11, "f1", caption="second"), update_id=101)
        (req,) = self.requests()
        self.assertEqual([a["message_id"] for a in req["album_items"]],
                         [10, 11, 12])
        key = next(iter(self.d._albums))
        self.d._flush_album(key, self.d._albums[key]["generation"])
        (req,) = self.requests()
        self.assertEqual([i["file_id"] for i in req["media_items"]],
                         ["f0", "f1", "f2"])
        self.assertEqual(req["text"], "first\nsecond\nthird")

    def test_one_member_failure_keeps_other_members(self):
        self.reload({"album_debounce_ms": 60000})
        self.d.log = lambda msg: None
        ok = self.fake_download_ok()

        def flaky(msg, rid):
            obj = msg["photo"][-1]
            if obj["file_id"] == "bad":
                return {"kind": "photo", "file_id": "bad",
                        "error": "getFile failed"}
            return ok(msg, rid)
        self.d.download_media = mock.MagicMock(side_effect=flaky)
        self.d.handle_album_message(self.album_msg(10, "good"),
                                    update_id=100)
        self.d.handle_album_message(self.album_msg(11, "bad"),
                                    update_id=101)
        (req,) = self.requests()
        req["media_attempts"] = 4     # next attempt is the last
        self.d.atomic_write(
            self.d.QUEUE / "requests" / f"{req['id']}.json", req)
        key = next(iter(self.d._albums))
        self.d._flush_album(key, self.d._albums[key]["generation"])
        (req,) = self.requests()
        self.assertFalse(req["media_pending"])       # terminal, not stuck
        self.assertIn("path", req["media_items"][0])  # good member kept
        self.assertEqual(req["media_items"][1]["error"], "getFile failed")
        self.assertEqual(req["media_items"][1]["message_id"], 11)

    def test_partial_failure_retries_only_failed_member(self):
        self.reload({"album_debounce_ms": 60000})
        self.d.log = lambda msg: None
        ok_calls = []
        ok = self.fake_download_ok(ok_calls)
        state = {"bad_fails": True}

        def flaky(msg, rid):
            obj = msg["photo"][-1]
            if obj["file_id"] == "bad" and state["bad_fails"]:
                return {"kind": "photo", "file_id": "bad", "error": "x"}
            return ok(msg, rid)
        self.d.download_media = mock.MagicMock(side_effect=flaky)
        self.d.handle_album_message(self.album_msg(10, "good"),
                                    update_id=100)
        self.d.handle_album_message(self.album_msg(11, "bad"),
                                    update_id=101)
        key = next(iter(self.d._albums))
        self.d._flush_album(key, self.d._albums[key]["generation"])
        (req,) = self.requests()
        self.assertTrue(req["media_pending"])        # retry scheduled
        self.assertIn("path", req["media_items"][0])
        state["bad_fails"] = False
        req["media_next_try"] = 0
        self.d.atomic_write(
            self.d.QUEUE / "requests" / f"{req['id']}.json", req)
        self.d.recover_media_pending(inline=True)
        (req,) = self.requests()
        self.assertFalse(req["media_pending"])
        self.assertEqual([i["file_id"] for i in req["media_items"]],
                         ["good", "bad"])
        # The good member was downloaded once, not again on retry.
        self.assertEqual([c[0] for c in ok_calls], ["good", "bad"])


# ---------------------------------------------------------------- Queue capacity / TTL
class QueueCapacityAndTTLTests(RecoveryTestCase):
    def setUp(self):
        super().setUp()
        self.reload({"max_pending_requests": 1,
                     "request_ttl_seconds": 3600})

    def upd(self, uid, text="hello", message_id=1):
        return {"update_id": uid, "message": self.msg(
            text, message_id=message_id)}

    def test_full_queue_does_not_ack_or_dead_letter_the_current_update(self):
        self.d.handle_update(self.upd(1, "already queued"))
        batch = {"ok": True, "result": [self.upd(2, "must remain pending", 2)]}
        self.d.api = mock.MagicMock(
            side_effect=lambda method, *args, **kwargs:
                batch if method == "getUpdates"
                else {"ok": True, "result": {"message_id": 10}})

        offset, failures, sleep_s = self.d.poll_once(2, {})
        self.assertEqual(offset, 2)
        self.assertEqual(failures, {})
        self.assertGreaterEqual(sleep_s, 1)
        self.assertTrue(self.d._STATUS["queue_backpressure"])
        self.assertEqual(len(self.requests()), 1)
        self.assertEqual(self.queue_files("failed"), [])

        self.queue_files("requests")[0].unlink()
        offset, failures, sleep_s = self.d.poll_once(offset, failures)
        self.assertEqual(offset, 3)
        self.assertEqual(len(self.requests()), 1)
        req_path = self.queue_files("requests")[0]
        req = json.loads(read_text_retry(req_path))
        self.assertEqual(req["update_id"], 2)

    def test_capacity_check_and_file_publish_are_atomic_under_concurrency(self):
        barrier = threading.Barrier(2)
        results = []
        result_lock = threading.Lock()

        def contender(rid):
            barrier.wait(timeout=3)
            try:
                self.d._write_request_with_capacity(
                    self.d.QUEUE / "requests" / f"{rid}.json",
                    {"id": rid, "chat_id": USER, "text": rid})
                outcome = "accepted"
            except self.d._QueueCapacityError:
                outcome = "backpressure"
            with result_lock:
                results.append(outcome)

        threads = [
            threading.Thread(target=contender, args=("race-a",)),
            threading.Thread(target=contender, args=("race-b",)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(sorted(results), ["accepted", "backpressure"])
        self.assertEqual(len(self.queue_files("requests")), 1)

    def test_cleanup_media_removes_only_stale_partial_files(self):
        media_dir = self.d.QUEUE / "media"
        media_dir.mkdir(exist_ok=True)
        stale_partial = media_dir / ".orphan-download.tmp"
        fresh_partial = media_dir / ".active-download.tmp"
        valid_media = media_dir / "valid-document.pdf"
        for path in (stale_partial, fresh_partial, valid_media):
            path.write_bytes(b"fixture")
        now = time.time()
        old_time = now - 2 * 3600
        os.utime(stale_partial, (old_time, old_time))
        os.utime(valid_media, (old_time, old_time))
        self.assertEqual(self.d.cleanup_media(ttl_days=7), 1)
        self.assertFalse(stale_partial.exists())
        self.assertTrue(fresh_partial.exists())
        self.assertTrue(valid_media.exists())

    def test_zero_media_retention_disables_partial_cleanup_too(self):
        media_dir = self.d.QUEUE / "media"
        media_dir.mkdir(exist_ok=True)
        stale_partial = media_dir / ".orphan-download.tmp"
        stale_partial.write_bytes(b"fixture")
        old_time = time.time() - 2 * 3600
        os.utime(stale_partial, (old_time, old_time))
        self.assertEqual(self.d.cleanup_media(ttl_days=0), 0)
        self.assertTrue(stale_partial.exists())

    def test_media_cache_usage_is_reported_in_status(self):
        cache_file = self.d.QUEUE / "media" / "status-fixture.bin"
        cache_file.write_bytes(b"x" * (1024 * 1024))
        counts = self.d._queue_counts()
        self.assertEqual(counts["media_cache_bytes"], 1024 * 1024)
        self.assertEqual(counts["max_media_cache_bytes"], 512 * 1024 * 1024)
        self.assertTrue(self.d._write_status())
        self.assertIn("media cache: 1/512 MiB", self.d.status_text())

    def test_media_cache_reservations_bound_concurrent_downloads(self):
        self.d.CFG["max_media_cache_mb"] = 32
        self.d.CFG["max_download_mb"] = 20
        results = []
        guard = threading.Lock()
        barrier = threading.Barrier(2)

        def reserve():
            barrier.wait(timeout=3)
            result = self.d._reserve_media_cache_bytes(20 * 1024 * 1024)
            with guard:
                results.append(result)

        threads = [threading.Thread(target=reserve) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(sorted(results), [False, True])
        self.assertEqual(
            self.d._MEDIA_CACHE_RESERVED_BYTES, 20 * 1024 * 1024)
        self.d._release_media_cache_bytes(20 * 1024 * 1024)
        self.assertEqual(self.d._MEDIA_CACHE_RESERVED_BYTES, 0)

    def test_media_cache_quota_rejects_download_before_network_call(self):
        self.d.CFG["max_media_cache_mb"] = 32
        self.d.CFG["max_download_mb"] = 20
        fill = self.d.QUEUE / "media" / "existing.bin"
        with open(fill, "wb") as stream:
            stream.truncate(13 * 1024 * 1024)
        result = self.d.download_media({
            "document": {"file_id": "test-file", "file_size": 1024}
        }, "cache-full-test")
        self.assertTrue(result["media_cache_full"])
        self.assertIn("cache quota", result["error"])
        self.assertNotIn("getFile", [call[0] for call in self.api_calls])
        self.assertEqual(self.d._MEDIA_CACHE_RESERVED_BYTES, 0)

    def test_media_cache_pressure_does_not_consume_download_attempts(self):
        self.d.CFG["max_media_cache_mb"] = 32
        self.d.CFG["max_download_mb"] = 20
        fill = self.d.QUEUE / "media" / "existing.bin"
        with open(fill, "wb") as stream:
            stream.truncate(13 * 1024 * 1024)
        now = time.time()
        rid = self.write_request({
            "kind": "message", "chat_id": USER, "text": "media",
            "media_pending": True,
            "media_source": {"kind": "document", "file_id": "test-file",
                             "file_size": 1024},
            "media_attempts": 2, "media_next_try": 0,
            "created_ts": now})
        result = self.d._process_media_pending_claimed(rid, now=now)
        self.assertEqual(result, "cache_backpressure")
        req = self.read_request(rid)
        self.assertTrue(req["media_pending"])
        self.assertEqual(req["media_attempts"], 2)
        self.assertGreaterEqual(
            req["media_next_try"], now + self.d._MEDIA_CACHE_RETRY_SECONDS)
        self.assertTrue(req["media"]["media_cache_full"])
        self.assertNotIn("getFile", [call[0] for call in self.api_calls])


    def test_full_queue_album_redelivery_retries_without_ghost_manifest(self):
        self.d.handle_update(self.upd(1, "fills the only slot"))
        album_msg = self.msg(
            None, message_id=77, media_group_id="album-capacity-test",
            document={"file_id": "test-album-file", "file_size": 1024})
        update = {"update_id": 2, "message": album_msg}
        batch = {"ok": True, "result": [update]}
        self.d.api = mock.MagicMock(
            side_effect=lambda method, *args, **kwargs:
                batch if method == "getUpdates"
                else {"ok": True, "result": {"message_id": 10}})

        with mock.patch.object(self.d, "_arm_album_timer") as arm, \
             mock.patch.object(self.d, "send_thinking"):
            offset, failures, _ = self.d.poll_once(2, {})
            self.assertEqual(offset, 2)
            self.assertEqual(failures, {})
            self.assertEqual(len(self.requests()), 1)
            self.assertEqual(self.queue_files("failed"), [])
            self.assertFalse(any(
                key[2] == "album-capacity-test" for key in self.d._albums))

            # Once space is freed, Telegram redelivers the same update. It
            # must create the durable album placeholder rather than hit an
            # in-memory duplicate-member shortcut.
            self.queue_files("requests")[0].unlink()
            offset, failures, _ = self.d.poll_once(offset, failures)

        self.assertEqual(offset, 3)
        requests = self.requests()
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]["kind"], "album")
        self.assertEqual(requests[0]["update_id"], 2)
        self.assertEqual(len(requests[0]["album_items"]), 1)


    def test_generic_update_uses_the_same_capacity_guard(self):
        self.d.handle_update(self.upd(1))
        with self.assertRaises(self.d._QueueCapacityError):
            self.d.queue_generic(
                "chat_member", USER, USER, None, "joined",
                {"new_chat_member": {"status": "member"}},
                update_id=2)
        self.assertEqual(len(self.requests()), 1)

    def test_expired_unclaimed_request_is_tombstoned_and_archived(self):
        now = time.time()
        rid = self.write_request({
            "kind": "message", "chat_id": USER, "text": "old private text",
            "created_ts": now - 7200, "media": {"path": "unused"}})
        media = self.d.QUEUE / "media" / f"{rid}.jpg"
        media.write_bytes(b"private media fixture")
        self.assertEqual(self.d._expire_stale_requests(now=now), 1)
        self.assertFalse((self.d.QUEUE / "requests" / f"{rid}.json").exists())
        self.assertFalse(media.exists())
        self.assertTrue(self.d.is_cancelled(rid))
        archived = self.d.QUEUE / "failed" / f"expired-request-{rid}.json"
        data = json.loads(read_text_retry(archived))
        self.assertEqual(data["_bridge_expired"]["reason"], "request_ttl")
        self.assertEqual(data["text"], "old private text")
        self.assertEqual(self.d._queue_counts(now)["expired"], 1)

    def test_live_claim_is_not_expired_but_stale_claim_is(self):
        now = time.time()
        rid = self.write_request({
            "kind": "message", "chat_id": USER, "text": "long task",
            "created_ts": now - 7200})
        claim = self.d.QUEUE / "claims" / f"{rid}.claim"
        claim.write_text("active", encoding="utf-8")
        os.utime(claim, (now, now))
        self.assertEqual(self.d._expire_stale_requests(now=now), 0)
        self.assertTrue((self.d.QUEUE / "requests" / f"{rid}.json").exists())
        stale = now - self.d.CFG["lease_seconds"] - 10
        os.utime(claim, (stale, stale))
        self.assertEqual(self.d._expire_stale_requests(now=now), 1)
        self.assertTrue(self.d.is_cancelled(rid))

    def test_ttl_does_not_expire_queued_or_inflight_media_download(self):
        now = time.time()
        rid = self.write_request({
            "kind": "message", "chat_id": USER, "text": "old media",
            "media_pending": True, "created_ts": now - 7200})
        with self.d._media_queue_lock:
            self.d._media_queued.add(rid)
        self.assertEqual(self.d._expire_stale_requests(now=now), 0)
        self.assertTrue((self.d.QUEUE / "requests" / f"{rid}.json").exists())

        with self.d._media_queue_lock:
            self.d._media_queued.discard(rid)
        with self.d._media_inflight_lock:
            self.d._media_inflight.add(rid)
        self.assertEqual(self.d._expire_stale_requests(now=now), 0)
        self.assertTrue((self.d.QUEUE / "requests" / f"{rid}.json").exists())
        with self.d._media_inflight_lock:
            self.d._media_inflight.discard(rid)

        self.assertEqual(self.d._expire_stale_requests(now=now), 1)
        self.assertTrue(self.d.is_cancelled(rid))

    def test_ttl_does_not_expire_a_claim_created_after_initial_scan(self):
        now = time.time()
        rid = self.write_request({
            "kind": "message", "chat_id": USER, "text": "just claimed",
            "created_ts": now - 7200})
        claim = self.d.QUEUE / "claims" / f"{rid}.claim"

        class ClaimCreatedUnderLock:
            def acquire(self, timeout=10.0):
                claim.write_text("worker 1 new-token", encoding="utf-8")
                os.utime(claim, (now, now))
                return True
            def release(self):
                return None

        # The request is a TTL candidate during the initial scan, but a
        # hook creates its claim before the final locked check. Expiry must
        # observe the new generation and leave the request untouched.
        with mock.patch.object(
                self.d, "_ClaimsFileLock",
                return_value=ClaimCreatedUnderLock()):
            self.assertEqual(self.d._expire_stale_requests(now=now), 0)
        self.assertTrue((self.d.QUEUE / "requests" / f"{rid}.json").exists())
        self.assertFalse(self.d.is_cancelled(rid))
        self.assertTrue(claim.exists())


    def test_ttl_respects_muse_environment_lease_longer_than_config(self):
        now = time.time()
        rid = self.write_request({
            "kind": "message", "chat_id": USER, "text": "long Muse job",
            "created_ts": now - 7200})
        claim = self.d.QUEUE / "claims" / f"{rid}.claim"
        claim.write_text("active", encoding="utf-8")
        # Config says 300s, Muse hook lease is 900s. A 500s-old claim
        # is still live according to the supervisor and must not expire.
        claim_time = now - 500
        os.utime(claim, (claim_time, claim_time))
        with mock.patch.dict(os.environ, {"LEASE": "900"}):
            self.assertEqual(self.d._expire_stale_requests(now=now), 0)
            claim_time = now - 901
            os.utime(claim, (claim_time, claim_time))
            self.assertEqual(self.d._expire_stale_requests(now=now), 1)
        self.assertTrue(self.d.is_cancelled(rid))

    def test_request_with_reply_is_never_expired(self):
        now = time.time()
        rid = self.write_request({
            "kind": "message", "chat_id": USER, "text": "completed",
            "created_ts": now - 7200})
        self.d.atomic_write(self.d.QUEUE / "replies" / f"{rid}.json",
                            {"text": "answer"})
        self.assertEqual(self.d._expire_stale_requests(now=now), 0)
        self.assertTrue((self.d.QUEUE / "requests" / f"{rid}.json").exists())

    def test_zero_ttl_disables_expiration(self):
        self.d.CFG["request_ttl_seconds"] = 0
        now = time.time()
        rid = self.write_request({
            "kind": "message", "chat_id": USER, "text": "keep",
            "created_ts": now - 999999})
        self.assertEqual(self.d._expire_stale_requests(now=now), 0)
        self.assertTrue((self.d.QUEUE / "requests" / f"{rid}.json").exists())


# ---------------------------------------------------------------- C
class DedupTests(RecoveryTestCase):
    def upd(self, uid, text="hi", message_id=1):
        return {"update_id": uid, "message": self.msg(text,
                                                      message_id=message_id)}

    def test_duplicate_update_queues_once_deterministic_rid(self):
        self.d.handle_update(self.upd(42))
        self.d.handle_update(self.upd(42))
        (req,) = self.requests()
        self.assertEqual(req["id"], self.d._rid_for_update(42))
        self.assertEqual(req["update_id"], 42)

    def test_duplicate_after_reply_or_claim_or_failed_or_cancel(self):
        for sub, name in (("replies", "{rid}.json"),
                          ("claims", "{rid}.claim"),
                          ("failed", "{rid}.json")):
            with self.subTest(sub=sub):
                self.restart()
                rid = self.d._rid_for_update(7)
                path = self.d.QUEUE / sub / name.format(rid=rid)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("{}", encoding="utf-8")
                self.d.handle_update(self.upd(7))
                self.assertEqual(self.requests(), [])
        self.restart()
        self.d.add_cancelled([self.d._rid_for_update(7)])
        self.d.handle_update(self.upd(7))
        self.assertEqual(self.requests(), [])

    def test_invalid_update_ids_skipped(self):
        for uid in (True, -1, "42", 1.5, None):
            with self.subTest(uid=uid):
                self.assertFalse(self.d.handle_update(
                    {"update_id": uid, "message": self.msg("hi")}))
        self.assertEqual(self.requests(), [])

    def test_uid_below_offset_skipped_in_poll(self):
        batch = {"ok": True,
                 "result": [self.upd(5), self.upd(6, message_id=2)]}
        self.d.api = mock.MagicMock(side_effect=lambda m, *a, **k:
            batch if m == "getUpdates"
            else {"ok": True, "result": {"message_id": 1}})
        offset, failures, sleep_s = self.d.poll_once(6, {})
        self.assertEqual(offset, 7)
        (req,) = self.requests()
        self.assertEqual(req["update_id"], 6)

    def test_generic_update_dedup_and_update_id_stored(self):
        upd = {"update_id": 9, "callback_query": {
            "id": "cb1", "data": "x", "from": {"id": USER},
            "message": {"message_id": 3, "chat": {"id": USER}}}}
        self.d.handle_update(upd)
        self.d.handle_update(upd)
        (req,) = self.requests()
        self.assertEqual(req["kind"], "callback_query")
        self.assertEqual(req["update_id"], 9)
        # answerCallbackQuery also sent only once.
        self.assertEqual(self.api_methods().count("answerCallbackQuery"), 1)

    def test_offset_write_failure_stops_batch_without_killing(self):
        batch = {"ok": True,
                 "result": [self.upd(1), self.upd(2, message_id=2)]}
        self.d.api = mock.MagicMock(side_effect=lambda m, *a, **k:
            batch if m == "getUpdates"
            else {"ok": True, "result": {"message_id": 1}})
        real_write = self.d.atomic_write

        def failing(path, obj):
            if pathlib.Path(path).name == "state.json":
                raise OSError("disk full")
            return real_write(path, obj)
        self.d.atomic_write = failing
        offset, failures, sleep_s = self.d.poll_once(0, {})
        self.assertEqual(offset, 0)              # not acked in memory
        self.assertEqual(len(self.requests()), 1)  # batch stopped
        self.assertGreater(sleep_s, 0)
        # Redelivery after the failure dedups the first, queues second.
        self.d.atomic_write = real_write
        offset, failures, sleep_s = self.d.poll_once(offset, failures)
        self.assertEqual(offset, 3)
        self.assertEqual(len(self.requests()), 2)

    def test_heartbeat_write_failure_is_caught(self):
        (self.tmp / "heartbeat").mkdir()
        self.assertFalse(self.d._write_heartbeat())


# ---------------------------------------------------------------- D
class StateTests(RecoveryTestCase):
    def set_api_result(self, result):
        self.d.api = mock.MagicMock(return_value=result)

    def test_missing_state_probe_skips_backlog(self):
        self.set_api_result({"ok": True, "result": [
            {"update_id": 10}, {"update_id": 12}]})
        self.assertEqual(self.d.resolve_initial_offset(), 13)
        state = json.loads((self.tmp / "state.json").read_text())
        self.assertEqual(state["offset"], 13)

    def test_missing_state_empty_backlog_offset_zero(self):
        self.set_api_result({"ok": True, "result": []})
        self.assertEqual(self.d.resolve_initial_offset(), 0)

    def test_missing_state_probe_failure_writes_no_state(self):
        for result in ({"ok": False, "description": "down"},
                       {"ok": True, "result": "nope"},
                       {"ok": True, "result": [{"update_id": "x"}]},
                       {"ok": True, "result": [{"update_id": True}]},
                       {"ok": True, "result": [42]}):
            with self.subTest(result=result):
                self.restart()
                self.set_api_result(result)
                with self.assertRaises(SystemExit):
                    self.d.resolve_initial_offset()
                self.assertFalse((self.tmp / "state.json").exists())

    def test_corrupt_state_quarantined_never_probes(self):
        (self.tmp / "state.json").write_text("{broken", encoding="utf-8")
        self.set_api_result({"ok": True, "result": []})
        with self.assertRaises(SystemExit) as ctx:
            self.d.resolve_initial_offset()
        self.assertIn("quarantined", str(ctx.exception))
        quarantined = list(self.tmp.glob("state.json.corrupt-*"))
        self.assertEqual(len(quarantined), 1)
        self.assertEqual(quarantined[0].read_text(), "{broken")
        self.assertFalse((self.tmp / "state.json").exists())
        self.d.api.assert_not_called()   # no offset=-1 backlog drop

    def test_invalid_offset_values_are_corrupt(self):
        for offset in (True, -1, "5", 1.5, None):
            with self.subTest(offset=offset):
                self.restart()
                (self.tmp / "state.json").write_text(
                    json.dumps({"offset": offset}), encoding="utf-8")
                self.set_api_result({"ok": True, "result": []})
                with self.assertRaises(SystemExit):
                    self.d.resolve_initial_offset()
                self.assertTrue(
                    list(self.tmp.glob("state.json.corrupt-*")))
                self.d.api.assert_not_called()

    def test_healthy_state_used_without_probe(self):
        (self.tmp / "state.json").write_text(
            json.dumps({"offset": 0}), encoding="utf-8")
        self.set_api_result({"ok": True, "result": [{"update_id": 99}]})
        self.assertEqual(self.d.resolve_initial_offset(), 0)
        self.d.api.assert_not_called()


# ---------------------------------------------------------------- E
class DeadLetterTests(RecoveryTestCase):
    def poison_upd(self, uid=50):
        return {"update_id": uid, "message": self.msg(
            f"boom token={FAKE_TOKEN}", message_id=8)}

    def poll_with(self, upd, offset, failures, now=None):
        self.d.api = mock.MagicMock(
            return_value={"ok": True, "result": [upd]})
        return self.d.poll_once(offset, failures, now=now)

    def test_poison_counter_persists_backoff_then_dead_letter(self):
        self.d.handle_update = mock.MagicMock(
            side_effect=RuntimeError(f"kaboom {FAKE_TOKEN}"))
        now = 1_000_000.0
        offset, failures, sleep_s = self.poll_with(
            self.poison_upd(), 50, {}, now=now)
        self.assertEqual(offset, 50)                 # not acked
        self.assertEqual(failures["50"]["attempts"], 1)
        self.assertGreater(failures["50"]["next_try"], now)
        state = json.loads((self.tmp / "state.json").read_text())
        self.assertEqual(state["update_failures"]["50"]["attempts"], 1)
        self.assertNotIn(FAKE_TOKEN, json.dumps(state))
        # Backoff: immediate redelivery does not retry.
        offset, failures, sleep_s = self.poll_with(
            self.poison_upd(), offset, failures, now=now + 1)
        self.assertEqual(self.d.handle_update.call_count, 1)
        self.assertGreater(sleep_s, 0)
        # Counter survives restart.
        self.restart()
        failures = self.d._load_update_failures()
        self.assertEqual(failures["50"]["attempts"], 1)
        self.d.handle_update = mock.MagicMock(
            side_effect=RuntimeError("kaboom"))
        offset, failures, _ = self.poll_with(
            self.poison_upd(), 50, failures, now=now + 100)
        self.assertEqual(failures["50"]["attempts"], 2)
        offset, failures, _ = self.poll_with(
            self.poison_upd(), offset, failures, now=now + 200)
        self.assertEqual(offset, 51)                 # acked after DLQ
        self.assertEqual(failures, {})
        dlq_path = self.d.QUEUE / "failed" / "update-50.json"
        dlq = json.loads(dlq_path.read_text(encoding="utf-8"))
        self.assertEqual(dlq["attempts"], 3)
        self.assertIn("first_seen", dlq)
        self.assertIn("last_seen", dlq)
        self.assertIn("dead_lettered_at", dlq)
        self.assertEqual(dlq["payload"]["chat_id"], USER)
        self.assertNotIn(FAKE_TOKEN, json.dumps(dlq))  # scrubbed
        self.assertIn("dead-letter updates: 1", self.d.status_text())

    def test_dead_letter_write_failure_means_no_ack(self):
        # A directory where the DLQ file must go makes the write fail.
        (self.d.QUEUE / "failed" / "update-50.json").mkdir(parents=True)
        self.d.handle_update = mock.MagicMock(
            side_effect=RuntimeError("kaboom"))
        failures = {"50": {"attempts": 2, "next_try": 0,
                           "first_seen": "t0", "last_seen": "t0",
                           "error": "x"}}
        offset, failures, sleep_s = self.poll_with(
            self.poison_upd(), 50, failures, now=2_000_000.0)
        self.assertEqual(offset, 50)                 # NOT acked
        self.assertEqual(failures["50"]["attempts"], 3)
        self.assertGreater(failures["50"]["next_try"], 2_000_000.0)

    def test_replay_dead_letter_handles_once_with_dedup(self):
        dlq = {"update_id": 60, "kind": "message",
               "payload": {"kind": "message", "chat_id": USER,
                           "user_id": USER, "message_id": 4,
                           "message_thread_id": None, "text": "again",
                           "caption": "", "media_group_id": None,
                           "media_source": None},
               "error": "x", "attempts": 3}
        self.d.atomic_write(self.d.QUEUE / "failed" / "update-60.json", dlq)
        self.d.atomic_write(self.tmp / "state.json", {
            "offset": 61,
            "update_failures": {"60": {"attempts": 3, "next_try": 0}}})
        self.assertTrue(self.d.replay_dead_letter(60))
        (req,) = self.requests()
        self.assertEqual(req["text"], "again")
        self.assertEqual(req["update_id"], 60)
        self.assertFalse(
            (self.d.QUEUE / "failed" / "update-60.json").exists())
        state = json.loads((self.tmp / "state.json").read_text())
        self.assertEqual(state["update_failures"], {})
        self.assertEqual(state["offset"], 61)        # offset preserved
        self.assertFalse(self.d.replay_dead_letter(60))  # gone now
        self.assertEqual(len(self.requests()), 1)

    def test_replay_when_request_already_exists_dedups(self):
        self.d.handle_update({"update_id": 61,
                              "message": self.msg("hi", message_id=1)})
        self.assertEqual(len(self.requests()), 1)
        self.d.atomic_write(self.d.QUEUE / "failed" / "update-61.json", {
            "update_id": 61, "kind": "message",
            "payload": {"kind": "message", "chat_id": USER,
                        "user_id": USER, "message_id": 1, "text": "hi",
                        "caption": "", "media_source": None},
            "error": "x", "attempts": 3})
        self.assertTrue(self.d.replay_dead_letter(61))
        self.assertEqual(len(self.requests()), 1)    # no duplicate

    def test_write_state_merges_offset_and_failures(self):
        self.d.write_state(10, {"5": {"attempts": 1, "next_try": 0}})
        self.d.write_state(11)                       # offset only
        status, state = self.d.load_state()
        self.assertEqual(status, "ok")
        self.assertEqual(state["offset"], 11)
        self.assertEqual(state["update_failures"]["5"]["attempts"], 1)


# ---------------------------------------------------------------- K
class HistoryTests(RecoveryTestCase):
    def test_non_dict_line_does_not_empty_tail(self):
        lines = [json.dumps({"ts": 1, "role": "user", "text": "a",
                             "chat_id": USER, "thread": None}),
                 "42",
                 json.dumps(["not", "dict"]),
                 "{broken",
                 json.dumps({"ts": 2, "role": "user", "text": "b",
                             "chat_id": USER, "thread": None})]
        (self.tmp / "history.jsonl").write_text("\n".join(lines) + "\n",
                                               encoding="utf-8")
        tail = self.d.history_tail(10, chat_id=USER)
        self.assertEqual([e["text"] for e in tail], ["a", "b"])

    def test_concurrent_adds_all_land_as_valid_lines(self):
        def add(i):
            for j in range(25):
                self.d.history_add("user", f"t{i}-{j}", chat_id=USER)
        threads = [threading.Thread(target=add, args=(i,))
                   for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        lines = (self.tmp / "history.jsonl").read_text(
            encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 200)
        texts = {json.loads(x)["text"] for x in lines}  # all valid JSON
        self.assertEqual(len(texts), 200)

    def test_rotation_uses_replace_and_keeps_newest(self):
        self.d._HISTORY_MAX_LINES = 100
        lines = [json.dumps({"ts": i, "role": "user",
                             "text": f"m{i}" + "x" * 200,
                             "chat_id": USER, "thread": None})
                 for i in range(6000)]   # > 1 MiB, triggers rotation
        (self.tmp / "history.jsonl").write_text("\n".join(lines) + "\n",
                                               encoding="utf-8")
        self.d.history_add("user", "newest", chat_id=USER)
        kept = (self.tmp / "history.jsonl").read_text(
            encoding="utf-8").splitlines()
        self.assertLessEqual(len(kept), 51)
        self.assertIn("newest", kept[-1])
        self.assertEqual(list(self.tmp.glob(".history.*.tmp")), [])

    def test_cleanup_skips_non_dict_lines(self):
        now = int(time.time())
        lines = ["42", json.dumps({"ts": now, "role": "user",
                                   "text": "keep", "chat_id": USER,
                                   "thread": None})]
        (self.tmp / "history.jsonl").write_text("\n".join(lines) + "\n",
                                               encoding="utf-8")
        with mock.patch.dict(self.d.CFG,
                             {"history_retention_days": 30,
                              "history_max_total_chars": 10 ** 7}):
            self.assertEqual(self.d.cleanup_history(), 1)
        kept = (self.tmp / "history.jsonl").read_text(
            encoding="utf-8").splitlines()
        self.assertEqual(len(kept), 1)
        self.assertIn("keep", kept[0])


# ---------------------------------------------------------------- L
class AtomicWriteTests(RecoveryTestCase):
    def test_load_json_status_three_states(self):
        missing = self.tmp / "nope.json"
        self.assertEqual(self.d.load_json_status(missing, "d"),
                         ("missing", "d"))
        ok = self.tmp / "ok.json"
        ok.write_text('{"a": 1}', encoding="utf-8")
        self.assertEqual(self.d.load_json_status(ok), ("ok", {"a": 1}))
        bad = self.tmp / "bad.json"
        bad.write_text("{nope", encoding="utf-8")
        self.assertEqual(self.d.load_json_status(bad, "d"),
                         ("corrupt", "d"))
        self.assertEqual(self.d.load_json(bad, "d"), "d")

    def test_atomic_write_fsyncs_directory(self):
        path = self.tmp / "sub" / "x.json"
        path.parent.mkdir()
        with mock.patch.object(self.d, "_fsync_dir") as fsync_dir:
            self.d.atomic_write(path, {"a": 1})
        fsync_dir.assert_called_once_with(path.parent)
        self.assertEqual(json.loads(path.read_text()), {"a": 1})

    def test_fsync_dir_posix_and_windows_skip(self):
        if os.name == "nt":
            self.skipTest("POSIX-only check")
        with mock.patch.object(self.d.os, "open",
                               return_value=99) as os_open, \
                mock.patch.object(self.d.os, "fsync") as os_fsync, \
                mock.patch.object(self.d.os, "close") as os_close:
            self.d._fsync_dir(self.tmp)
        os_open.assert_called_once()
        os_fsync.assert_called_once_with(99)
        os_close.assert_called_once_with(99)
        with mock.patch.object(self.d.os, "name", "nt"), \
                mock.patch.object(self.d.os, "open") as os_open:
            self.d._fsync_dir(self.tmp)
        os_open.assert_not_called()

    def test_atomic_write_survives_transient_sharing_violation(self):
        # Windows CI: os.replace raised PermissionError (sharing
        # violation) during the final album-state write, leaving
        # media_pending=True forever. Transient violations retry.
        path = self.tmp / "req.json"
        self.d.atomic_write(path, {"media_pending": True})
        real_replace = self.d.os.replace
        calls = {"n": 0}

        def flaky(src, dst):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise PermissionError(13, "sharing violation")
            return real_replace(src, dst)
        with mock.patch.object(self.d, "_REPLACE_RETRY_DELAYS",
                               (0, 0, 0)), \
                mock.patch.object(self.d.os, "replace", flaky):
            self.d.atomic_write(path, {"media_pending": False})
        self.assertEqual(calls["n"], 3)
        self.assertFalse(json.loads(path.read_text())["media_pending"])

    def test_load_json_survives_transient_sharing_violation(self):
        path = self.tmp / "req.json"
        path.write_text('{"media_pending": false}', encoding="utf-8")
        real_read = pathlib.Path.read_text
        calls = {"n": 0}

        def flaky(self_path, *a, **kw):
            if self_path == path:
                calls["n"] += 1
                if calls["n"] <= 2:
                    raise PermissionError(13, "sharing violation")
            return real_read(self_path, *a, **kw)
        with mock.patch.object(pathlib.Path, "read_text", flaky):
            status, value = self.d.load_json_status(path, None)
        self.assertEqual(status, "ok")
        self.assertFalse(value["media_pending"])

    def test_persistent_permission_error_raises_not_corrupt(self):
        # CI run #19 (Windows 3.11/3.12): read-side sharing violation.
        # A PermissionError that survives the bounded retry is a real
        # ACL problem: it must raise (and be logged), never be
        # reported as "corrupt" -- that would quarantine valid state.
        path = self.tmp / "state.json"
        path.write_text('{"offset": 5}', encoding="utf-8")
        real_read = pathlib.Path.read_text

        def denied(self_path, *a, **kw):
            if self_path == path:
                raise PermissionError(13, "access denied")
            return real_read(self_path, *a, **kw)
        with mock.patch.object(self.d, "_REPLACE_RETRY_DELAYS",
                               (0, 0)), \
                mock.patch.object(pathlib.Path, "read_text", denied):
            with self.assertRaises(PermissionError):
                self.d.load_json_status(path, None)
        self.assertTrue(any("permission denied" in m
                            for m in self.logs), self.logs)
        # The valid file is untouched (not quarantined/rebuilt).
        self.assertEqual(json.loads(path.read_text()), {"offset": 5})

    def test_history_read_survives_transient_sharing_violation(self):
        self.d.history_add("user", "hello", USER, None)
        real_open = open
        calls = {"n": 0}

        def flaky_open(file, *a, **kw):
            if pathlib.Path(file) == self.d.HISTORY and a[:1] == ("rb",):
                calls["n"] += 1
                if calls["n"] <= 2:
                    raise PermissionError(13, "sharing violation")
            return real_open(file, *a, **kw)
        with mock.patch.object(self.d, "_REPLACE_RETRY_DELAYS",
                               (0, 0, 0)), \
                mock.patch("builtins.open", flaky_open):
            tail = self.d.history_tail(chat_id=USER, thread=None)
        self.assertEqual([e["text"] for e in tail], ["hello"])
        self.assertEqual(calls["n"], 3)

    def test_test_helper_read_survives_transient_sharing_violation(self):
        # settled_requests()/requests() read queue JSON the daemon may
        # be replacing; on Windows that raised PermissionError and
        # flaked CI. The helper retries; content is still asserted.
        rid, _path = self.write_queue("requests",
                                     {"id": "r1", "media_pending": False})
        real_read = pathlib.Path.read_text
        calls = {"n": 0}

        def flaky(self_path, *a, **kw):
            if self_path.name == f"{rid}.json":
                calls["n"] += 1
                if calls["n"] <= 2:
                    raise PermissionError(13, "sharing violation")
            return real_read(self_path, *a, **kw)
        with mock.patch.object(pathlib.Path, "read_text", flaky):
            (req,) = self.requests()
        self.assertEqual(req["id"], "r1")
        self.assertFalse(req["media_pending"])
        self.assertEqual(calls["n"], 3)

    def test_failed_write_leaks_no_tmp_and_keeps_original(self):
        path = self.tmp / "x.json"
        self.d.atomic_write(path, {"a": 1})
        with self.assertRaises(TypeError):
            self.d.atomic_write(path, {"bad": object()})
        self.assertEqual(json.loads(path.read_text()), {"a": 1})
        self.assertEqual(list(self.tmp.glob(".x.json.*.tmp")), [])

    def test_tmp_name_collision_retries_without_deleting_stranger(self):
        path = self.tmp / "x.json"
        stranger = self.tmp / ".x.json.deadbeef.tmp"
        stranger.write_text("not ours", encoding="utf-8")
        real_uuid4 = uuid.uuid4
        seq = [mock.MagicMock(hex="deadbeef" + "0" * 24),
               mock.MagicMock(hex="cafebabe" + "0" * 24)]
        with mock.patch.object(self.d.uuid, "uuid4",
                               side_effect=seq):
            self.d.atomic_write(path, {"a": 2})
        self.assertEqual(json.loads(path.read_text()), {"a": 2})
        self.assertEqual(stranger.read_text(), "not ours")

    def test_corrupt_critical_files_quarantined_before_rewrite(self):
        cases = [
            ("cancelled.json",
             lambda: self.d.add_cancelled(["rid-1"]),
             lambda: self.d.is_cancelled("rid-1")),
            ("thinking.json",
             lambda: self.d.set_thinking("rid-2", USER, 5),
             lambda: "rid-2" in self.d.thinking_map()),
            ("drafts.json",
             lambda: self.d.register_draft(USER, 7, "rid-3"),
             lambda: bool(self.d._load_drafts())),
        ]
        for name, write, check in cases:
            with self.subTest(name=name):
                self.restart()
                (self.tmp / name).write_text("{corrupt", encoding="utf-8")
                write()
                quarantined = list(self.tmp.glob(f"{name}.corrupt-*"))
                self.assertEqual(len(quarantined), 1)
                self.assertEqual(quarantined[0].read_text(), "{corrupt")
                self.assertTrue(check())
                self.assertTrue(any("quarantined" in line
                                    for line in self.logs))


if __name__ == "__main__":
    unittest.main()
