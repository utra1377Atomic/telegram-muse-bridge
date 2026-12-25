#!/usr/bin/env python3
"""Fast-path (zero-cost) tests: mock providers + local HTTP server.

No network beyond 127.0.0.1, no real key, no real bot token. The
daemon is copied into a temp dir (with bridge_config.py and
fast_path.py) so importing it never touches the repo checkout or a
live queue. The temp config deliberately uses the OLD schema (no
fast_path_* fields) to prove backward compatibility.
"""
import importlib.util
import json
import os
import pathlib
import shutil
import sys
import tempfile
import threading
import time
import unittest
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer

ROOT = pathlib.Path(__file__).resolve().parent.parent
TMP = pathlib.Path(tempfile.mkdtemp(prefix="bridge-fast-test-"))
for name in ("daemon.py", "bridge_config.py", "fast_path.py", "delivery_intent.py"):
    shutil.copy(ROOT / name, TMP / name)
TOKEN = "123456:" + "A" * 35
# OLD-schema config: no fast_path_* keys at all.
(TMP / "config.json").write_text(json.dumps({
    "allowed_user_ids": [111], "allowed_chat_ids": [],
    "bot_token": TOKEN, "attachment_root": "outbox"}))
os.environ.pop("TELEGRAM_BOT_TOKEN", None)
os.environ.pop("FAST_PATH_API_KEY", None)
sys.path.insert(0, str(TMP))
spec = importlib.util.spec_from_file_location("daemon_fast",
                                              TMP / "daemon.py")
d = importlib.util.module_from_spec(spec)
spec.loader.exec_module(d)
import bridge_config as bc
import fast_path as fp


class ComplexityRoutingTests(unittest.TestCase):
    def setUp(self):
        d.CFG["fast_path_enabled"] = True
        d.CFG["fast_path_routing"] = "auto"

    def tearDown(self):
        d.CFG["fast_path_enabled"] = False

    def test_complex_ask_stays_on_muse_path(self):
        rid, req = make_req("چرا آسمان آبی است؟ با دلیل کامل توضیح بده")
        ok, _, reason = d._fast_eligible(req)
        self.assertFalse(ok); self.assertEqual(reason, "complex_muse_path")

    def test_explicit_fast_overrides_complexity(self):
        rid, req = make_req("/fast چرا آسمان آبی است؟ توضیح بده")
        ok, text, _ = d._fast_eligible(req)
        self.assertTrue(ok)

    def test_simple_ask_stays_fast(self):
        rid, req = make_req("سلام، چطوری؟")
        ok, _, _ = d._fast_eligible(req)
        self.assertTrue(ok)


class MockProvider:
    requires_key = True

    def __init__(self, fn=None):
        self.fn = fn or (lambda messages: "پاسخ سریع")
        self.calls = []
        self._lock = threading.Lock()
        self._active = 0
        self.max_active = 0

    def complete(self, messages, thinking=None, max_output_tokens=None):
        with self._lock:
            self.calls.append(messages)
            self._active += 1
            self.max_active = max(self.max_active, self._active)
        try:
            return self.fn(messages)
        finally:
            with self._lock:
                self._active -= 1


def make_req(text="سلام، چطوری؟", rid=None, **over):
    rid = rid or uuid.uuid4().hex
    req = {"protocol_version": 1, "id": rid, "kind": "message",
           "chat_id": 111, "user_id": 111, "message_id": 1,
           "message_thread_id": None, "text": text, "history": [],
           "instruction": "", "media": None, "reply_to": None,
           "created_at": "2026-12-25T00:00:00+00:00",
           "input_kinds": [], "media_group_id": None}
    req.update(over)
    return rid, req


class FastPathBase(unittest.TestCase):
    def setUp(self):
        for sub in ("requests", "replies", "claims"):
            for p in (d.QUEUE / sub).glob("*"):
                p.unlink()
        for p in (d.BRIDGE / "cancelled.json",
                  d.BRIDGE / "cancelled.json.corrupt_marker",
                  d._FAST_STATE_PATH):
            p.unlink(missing_ok=True)
        d.CFG.update({
            "fast_path_enabled": True, "fast_path_provider": "groq",
            "fast_path_model": "test-model", "fast_path_base_url": "",
            "fast_path_timeout_seconds": 5,
            "fast_path_max_concurrency": 2,
            "fast_path_max_output_tokens": 256,
            "fast_path_routing": "auto",
            "fast_path_daily_request_cap": 400})
        d._fast_provider_override = MockProvider()
        with d._fast_lock:
            d._fast_inflight.clear()
            d._fast_rid_cooldown.clear()
        d._fast_provider_cooldown_until = 0.0

    def queue(self, text="سلام، چطوری؟", **over):
        rid, req = make_req(text, **over)
        (d.QUEUE / "requests" / f"{rid}.json").write_text(
            json.dumps(req, ensure_ascii=False), encoding="utf-8")
        return rid, req


class TestConfigCompat(unittest.TestCase):
    def base(self, **over):
        data = {"allowed_user_ids": [111],
                "bot_token": TOKEN}
        data.update(over)
        return bc.merged_config(data)

    def test_old_config_without_fast_fields_is_valid(self):
        cfg = self.base()
        self.assertEqual(bc.config_errors(cfg), [])
        self.assertFalse(cfg["fast_path_enabled"])  # default OFF
        self.assertEqual(cfg["fast_path_daily_request_cap"], 150)

    def test_enabled_requires_model(self):
        cfg = self.base(fast_path_enabled=True,
                        fast_path_provider="groq")
        self.assertTrue(any("fast_path_model" in e
                            for e in bc.config_errors(cfg)))

    def test_cloudflare_requires_base_url_groq_has_default(self):
        cfg = self.base(fast_path_enabled=True,
                        fast_path_provider="cloudflare",
                        fast_path_model="m")
        self.assertTrue(any("fast_path_base_url" in e
                            for e in bc.config_errors(cfg)))
        cfg = self.base(fast_path_enabled=True,
                        fast_path_provider="groq", fast_path_model="m")
        self.assertEqual(bc.config_errors(cfg), [])

    def test_http_only_localhost_local(self):
        ok = self.base(fast_path_enabled=True,
                       fast_path_provider="local", fast_path_model="m",
                       fast_path_base_url="http://127.0.0.1:8080/v1")
        self.assertEqual(bc.config_errors(ok), [])
        bad = self.base(fast_path_enabled=True,
                        fast_path_provider="groq", fast_path_model="m",
                        fast_path_base_url="http://127.0.0.1:8080/v1")
        self.assertTrue(bc.config_errors(bad))
        bad2 = self.base(fast_path_enabled=True,
                         fast_path_provider="local", fast_path_model="m",
                         fast_path_base_url="http://example.com/v1")
        self.assertTrue(bc.config_errors(bad2))

    def test_key_in_config_forbidden_and_not_echoed(self):
        cfg = self.base(fast_path_api_key="SECRET-VALUE-123")
        errs = bc.config_errors(cfg)
        self.assertTrue(any("FAST_PATH_API_KEY" in e for e in errs))
        self.assertNotIn("SECRET-VALUE-123", " ".join(errs))
        self.assertNotIn("fast_path_api_key", cfg)

    def test_ranges_and_routing(self):
        for over in ({"fast_path_timeout_seconds": 0},
                     {"fast_path_max_concurrency": 99},
                     {"fast_path_max_output_tokens": 0},
                     {"fast_path_daily_request_cap": -1},
                     {"fast_path_routing": "sometimes"},
                     {"fast_path_provider": "gemini"}):
            self.assertTrue(bc.config_errors(self.base(**over)), over)


class TestProviderAdapter(unittest.TestCase):
    def provider(self, transport, **kw):
        return fp.OpenAICompatibleProvider(
            "groq", "m", api_key="KEY-123", timeout_seconds=5,
            max_output_tokens=64, transport=transport,
            sleep_fn=lambda s: None, **kw)

    @staticmethod
    def ok_body(text="hello"):
        return json.dumps({"choices": [
            {"message": {"content": text}}]}).encode()

    def test_success_headers_payload_timing(self):
        seen = {}
        events = []

        def transport(url, headers, body, timeout):
            seen.update(url=url, headers=headers,
                        body=json.loads(body))
            return 200, {}, self.ok_body("<think>hidden</think>سلام")

        p = self.provider(transport, log_fn=events.append)
        self.assertEqual(p.complete([{"role": "user",
                                      "content": "hi"}]), "سلام")
        self.assertTrue(seen["url"].endswith("/chat/completions"))
        self.assertEqual(seen["headers"]["Authorization"],
                         "Bearer KEY-123")
        self.assertEqual(seen["body"]["max_tokens"], 64)
        self.assertEqual([e["stage"] for e in events],
                         ["model_start", "first_response", "model_end"])
        self.assertNotIn("KEY-123", json.dumps(events))
        self.assertNotIn("hi", json.dumps(events))

    def test_429_no_retry_retry_after(self):
        calls = []

        def transport(*a):
            calls.append(1)
            return 429, {"Retry-After": "42"}, b"{}"

        with self.assertRaises(fp.FastPathError) as cm:
            self.provider(transport).complete([])
        self.assertEqual(cm.exception.kind, "rate_limited")
        self.assertEqual(cm.exception.retry_after, 42)
        self.assertEqual(len(calls), 1)

    def test_5xx_retries_then_success_and_exhaustion(self):
        seq = [(500, {}, b"{}"), (200, {}, self.ok_body("ok"))]
        p = self.provider(lambda *a: seq.pop(0))
        self.assertEqual(p.complete([]), "ok")
        p = self.provider(lambda *a: (503, {}, b"{}"))
        with self.assertRaises(fp.FastPathError) as cm:
            p.complete([])
        self.assertEqual(cm.exception.kind, "transient")

    def test_4xx_no_retry_bad_json_empty(self):
        calls = []

        def t400(*a):
            calls.append(1)
            return 400, {}, b"{}"

        with self.assertRaises(fp.FastPathError):
            self.provider(t400).complete([])
        self.assertEqual(len(calls), 1)
        with self.assertRaises(fp.FastPathError) as cm:
            self.provider(lambda *a: (200, {}, b"nope")).complete([])
        self.assertEqual(cm.exception.kind, "bad_response")
        with self.assertRaises(fp.FastPathError) as cm:
            self.provider(
                lambda *a: (200, {}, self.ok_body("  "))).complete([])
        self.assertEqual(cm.exception.kind, "empty")

    def test_timeout_and_deadline(self):
        def slow(*a):
            raise TimeoutError("timed out")

        with self.assertRaises(fp.FastPathError) as cm:
            self.provider(slow).complete([])
        self.assertEqual(cm.exception.kind, "timeout")

    def test_presets_and_local_no_key(self):
        self.assertEqual(fp.resolve_base_url("groq", ""),
                         "https://api.groq.com/openai/v1")
        self.assertEqual(fp.resolve_base_url("cloudflare", ""), "")
        self.assertEqual(set(fp.PRESETS), set(bc.FAST_PATH_PROVIDERS))
        seen = {}

        def transport(url, headers, body, timeout):
            seen.update(headers)
            return 200, {}, self.ok_body("local")

        p = fp.OpenAICompatibleProvider(
            "local", "m", api_key="", transport=transport)
        self.assertEqual(p.complete([]), "local")
        self.assertNotIn("Authorization", seen)

    def test_local_http_server_end_to_end(self):
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers["Content-Length"])
                self.rfile.read(length)
                body = TestProviderAdapter.ok_body("از سرور محلی")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever,
                         daemon=True).start()
        try:
            p = fp.OpenAICompatibleProvider(
                "local", "m",
                base_url=f"http://127.0.0.1:{server.server_port}/v1")
            self.assertEqual(
                p.complete([{"role": "user", "content": "hi"}]),
                "از سرور محلی")
        finally:
            server.shutdown()
            server.server_close()


class TestEligibility(FastPathBase):
    def test_plain_operator_text(self):
        _rid, req = make_req()
        ok, text, _ = d._fast_eligible(req)
        self.assertTrue(ok)
        self.assertEqual(text, "سلام، چطوری؟")

    def test_rejections(self):
        cases = [
            ({"kind": "rich_format"}, "kind"),
            ({"media": {"kind": "photo"}}, "media"),
            ({"input_kinds": ["photo"]}, "input_kinds"),
            ({"instruction": "do x"}, "instruction"),
            ({"reply_to": {"text": "x"}}, "reply_to"),
            ({"actor_trust": "untrusted"}, "actor_trust"),
            ({"user_id": 999}, "not_operator"),
            ({"location": {"latitude": 1}}, "extra_fields"),
            ({"media_pending": True}, "extra_fields"),
            ({"text": "/status"}, "command"),
            ({"text": "x" * 8001}, "too_long"),
            ({"text": "   "}, "empty_text"),
        ]
        for over, reason in cases:
            _rid, req = make_req(**over)
            ok, _t, got = d._fast_eligible(req)
            self.assertFalse(ok, over)
            self.assertEqual(got, reason, over)

    def test_manual_prefixes_and_routing(self):
        _r, req = make_req("/fast سؤال")
        ok, text, _ = d._fast_eligible(req)
        self.assertTrue(ok)
        self.assertEqual(text, "سؤال")
        _r, req = make_req("/muse سؤال")
        self.assertFalse(d._fast_eligible(req)[0])
        d.CFG["fast_path_routing"] = "manual"
        _r, req = make_req("سؤال عادی")
        self.assertFalse(d._fast_eligible(req)[0])
        _r, req = make_req("/fast سؤال")
        self.assertTrue(d._fast_eligible(req)[0])
        _r, req = make_req("/muse سؤال")
        self.assertFalse(d._fast_eligible(req)[0])
        d.CFG["fast_path_routing"] = "off"
        _r, req = make_req("/fast سؤال")
        self.assertFalse(d._fast_eligible(req)[0])

    def test_disabled_default_untouched(self):
        d.CFG["fast_path_enabled"] = False
        rid, _req = self.queue()
        self.assertEqual(d._fast_scan_once(), 0)
        self.assertEqual(d._start_fast_workers(), [])
        self.assertFalse(
            (d.QUEUE / "claims" / f"{rid}.claim").exists())
        self.assertTrue((d.QUEUE / "requests" / f"{rid}.json").exists())


class TestClaimAndDelivery(FastPathBase):
    def test_scan_replies_with_claim_token(self):
        rid, _req = self.queue()
        self.assertEqual(d._fast_scan_once(), 1)
        reply = json.loads(
            (d.QUEUE / "replies" / f"{rid}.json").read_text(encoding="utf-8"))
        claim = (d.QUEUE / "claims" / f"{rid}.claim").read_text(encoding="utf-8")
        self.assertEqual(reply["claim_token"], claim.split()[1])
        self.assertEqual(reply["text"], "پاسخ سریع")

    def test_hook_claim_wins_race(self):
        rid, _req = self.queue()
        (d.QUEUE / "claims" / f"{rid}.claim").write_text(
            f"{int(time.time())} hooktoken\n")
        self.assertEqual(d._fast_scan_once(), 0)
        self.assertEqual(d._fast_provider_override.calls, [])
        self.assertFalse((d.QUEUE / "replies" / f"{rid}.json").exists())

    def test_fencing_claim_stolen_mid_call(self):
        rid, _req = self.queue()

        def steal(messages):
            (d.QUEUE / "claims" / f"{rid}.claim").write_text(
                f"{int(time.time())} othertoken\n")
            return "نباید منتشر شود"

        d._fast_provider_override = MockProvider(steal)
        self.assertEqual(d._fast_scan_once(), 0)
        self.assertFalse((d.QUEUE / "replies" / f"{rid}.json").exists())
        # The other owner's claim is untouched; request remains.
        self.assertIn("othertoken",
                      (d.QUEUE / "claims" / f"{rid}.claim").read_text(encoding="utf-8"))
        self.assertTrue((d.QUEUE / "requests" / f"{rid}.json").exists())

    def test_long_reply_uses_existing_chunking_delivery(self):
        long_text = "جملهٔ طولانی. " * 600
        d._fast_provider_override = MockProvider(lambda m: long_text)
        rid, _req = self.queue()
        self.assertEqual(d._fast_scan_once(), 1)
        sent = []
        orig_api = d.api
        d.api = lambda method, payload=None, timeout=35, \
            multipart=None: (sent.append((method, payload)) or
                             {"ok": True, "result": {"message_id": 7}})
        try:
            self.assertTrue(
                d.deliver_reply(d.QUEUE / "replies" / f"{rid}.json"))
        finally:
            d.api = orig_api
        texts = [p["text"] for m, p in sent if m == "sendMessage"]
        self.assertGreater(len(texts), 1)  # chunked by existing path
        self.assertFalse((d.QUEUE / "requests" / f"{rid}.json").exists())

    def test_concurrent_requests_no_interference(self):
        entered = []
        second_entered = threading.Event()

        def slow(messages):
            entered.append(1)
            if len(entered) >= 2:
                second_entered.set()
            # First caller blocks until a second is concurrently
            # inside the provider; a serial implementation times
            # out here and max_active stays 1.
            second_entered.wait(timeout=5)
            return "جواب: " + messages[-1]["content"]

        mock = MockProvider(slow)
        d._fast_provider_override = mock
        rids = [self.queue(f"سؤال {i}")[0] for i in range(3)]
        threads = [threading.Thread(target=d._fast_scan_once)
                   for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        for i, rid in enumerate(rids):
            reply = json.loads(
                (d.QUEUE / "replies" / f"{rid}.json").read_text(encoding="utf-8"))
            self.assertEqual(reply["text"], f"جواب: سؤال {i}")
        self.assertGreater(mock.max_active, 1)


class TestFallback(FastPathBase):
    def test_error_releases_claim_cooldown_then_retry(self):
        rid, _req = self.queue()
        d._fast_provider_override = MockProvider(
            lambda m: (_ for _ in ()).throw(
                fp.FastPathError("transient", "boom")))
        self.assertEqual(d._fast_scan_once(), 0)
        self.assertFalse((d.QUEUE / "claims" / f"{rid}.claim").exists())
        self.assertTrue((d.QUEUE / "requests" / f"{rid}.json").exists())
        self.assertFalse((d.QUEUE / "replies" / f"{rid}.json").exists())
        # Cooldown: immediate rescan does not re-claim/re-call.
        self.assertEqual(d._fast_scan_once(), 0)
        self.assertEqual(len(d._fast_provider_override.calls), 1)
        with d._fast_lock:
            d._fast_rid_cooldown.clear()
        d._fast_provider_override = MockProvider()
        self.assertEqual(d._fast_scan_once(), 1)

    def test_429_provider_cooldown_blocks_others(self):
        self.queue("اول")
        d._fast_provider_override = MockProvider(
            lambda m: (_ for _ in ()).throw(
                fp.FastPathError("rate_limited", "429",
                                 retry_after=30)))
        self.assertEqual(d._fast_scan_once(), 0)
        rid2, _ = self.queue("دوم")
        d._fast_provider_override = MockProvider()
        self.assertEqual(d._fast_scan_once(), 0)  # provider cooling
        self.assertFalse(
            (d.QUEUE / "claims" / f"{rid2}.claim").exists())

    def test_timeout_fallback(self):
        rid, _req = self.queue()
        d._fast_provider_override = MockProvider(
            lambda m: (_ for _ in ()).throw(
                fp.FastPathError("timeout", "slow")))
        self.assertEqual(d._fast_scan_once(), 0)
        self.assertTrue((d.QUEUE / "requests" / f"{rid}.json").exists())
        self.assertFalse((d.QUEUE / "claims" / f"{rid}.claim").exists())

    def test_cancel_during_call_discards_reply(self):
        rid, _req = self.queue()

        def cancel_then_reply(messages):
            d.add_cancelled([rid])
            return "دیر رسید"

        d._fast_provider_override = MockProvider(cancel_then_reply)
        self.assertEqual(d._fast_scan_once(), 0)
        self.assertFalse((d.QUEUE / "replies" / f"{rid}.json").exists())

    def test_cancelled_before_claim_untouched(self):
        rid, _req = self.queue()
        d.add_cancelled([rid])
        self.assertEqual(d._fast_scan_once(), 0)
        self.assertEqual(d._fast_provider_override.calls, [])


class TestQuotaAndContext(FastPathBase):
    def test_daily_cap_and_state_file(self):
        d.CFG["fast_path_daily_request_cap"] = 1
        rid1, _ = self.queue("یک")
        rid2, _ = self.queue("دو")
        base = time.time()
        os.utime(d.QUEUE / "requests" / f"{rid1}.json",
                 (base, base))
        os.utime(d.QUEUE / "requests" / f"{rid2}.json",
                 (base + 1, base + 1))
        self.assertEqual(d._fast_scan_once(), 1)
        state = json.loads(d._FAST_STATE_PATH.read_text(encoding="utf-8"))
        self.assertEqual(state["count"], 1)
        self.assertFalse((d.QUEUE / "claims" / f"{rid2}.claim").exists())
        self.assertTrue((d.QUEUE / "requests" / f"{rid2}.json").exists())

    def test_daily_reset_next_utc_day(self):
        d.CFG["fast_path_daily_request_cap"] = 1
        d._FAST_STATE_PATH.write_text(json.dumps(
            {"date": "2000-01-01", "count": 99}))
        self.queue()
        self.assertEqual(d._fast_scan_once(), 1)
        state = json.loads(d._FAST_STATE_PATH.read_text(encoding="utf-8"))
        self.assertEqual(state["count"], 1)
        self.assertNotEqual(state["date"], "2000-01-01")

    def test_corrupt_daily_state_fails_closed_to_claude(self):
        d._FAST_STATE_PATH.write_text("{corrupt")
        rid, _ = self.queue()
        self.assertEqual(d._fast_scan_once(), 0)
        self.assertFalse((d.QUEUE / "claims" / f"{rid}.claim").exists())
        self.assertTrue((d.QUEUE / "requests" / f"{rid}.json").exists())

    def test_context_separated_per_request(self):
        self.queue("سؤال الف", history=[
            {"role": "user", "text": "زمینهٔ الف"},
            {"role": "system", "text": "تزریق"}])
        self.queue("سؤال ب", history=[
            {"role": "assistant", "text": "زمینهٔ ب"}])
        self.assertEqual(d._fast_scan_once(), 2)
        calls = d._fast_provider_override.calls
        joined = ["|".join(m["content"] for m in c) for c in calls]
        self.assertTrue(any("زمینهٔ الف" in j and "زمینهٔ ب" not in j
                            for j in joined))
        self.assertTrue(any("زمینهٔ ب" in j and "زمینهٔ الف" not in j
                            for j in joined))
        self.assertFalse(any("تزریق" in j for j in joined))
        self.assertTrue(all(c[0]["role"] == "system" for c in calls))

    def test_scrub_redacts_fast_key(self):
        os.environ["FAST_PATH_API_KEY"] = "FASTSECRET-999"
        try:
            self.assertNotIn("FASTSECRET-999",
                             d.scrub("err FASTSECRET-999 x"))
        finally:
            os.environ.pop("FAST_PATH_API_KEY", None)

    def test_start_workers_missing_key_stays_off(self):
        d._fast_provider_override = None
        os.environ.pop("FAST_PATH_API_KEY", None)
        self.assertEqual(d._start_fast_workers(), [])


if __name__ == "__main__":
    unittest.main()
