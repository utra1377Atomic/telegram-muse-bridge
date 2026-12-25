"""Telegram proxy Worker and daemon proxy-mode regression tests."""
import os
import shutil
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import bridge_config as bc  # noqa: E402

WORKER_DIR = os.path.join(ROOT, "cloudflare-worker")
PROXY = "https://telegram-bridge.example.workers.dev/tg"


def cfg(**over):
    base = {"allowed_user_ids": [123], "bot_token": ""}
    base.update(over)
    return bc.merged_config(base)


class WorkerSourceInvariants(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(os.path.join(WORKER_DIR, "worker.js"), encoding="utf-8") as fh:
            cls.src = fh.read()
        with open(os.path.join(ROOT, "daemon.py"), encoding="utf-8") as fh:
            cls.daemon = fh.read()

    def test_worker_secret_not_in_route_and_method_allowlist(self):
        self.assertIn("TG_SHARED_SECRET", self.src)
        self.assertIn("TG_METHODS", self.src)
        self.assertIn("verifyTgAuth", self.src)
        self.assertIn("X-Bridge-Signature", self.daemon)
        self.assertIn('"/api/"', self.daemon)
        self.assertNotIn("/bot{TOKEN}/{method}", self.daemon)

    def test_worker_has_bounded_rate_and_body(self):
        for needle in ("TG_RATE_PER_MIN", "TG_DAILY_CAP", "TG_MAX_BODY_BYTES", "Retry-After"):
            self.assertIn(needle, self.src)

    def test_no_content_logging(self):
        self.assertNotIn("console.log", self.src)
        self.assertNotIn("console.error", self.src)

    def test_no_telegram_secret_in_worker_route(self):
        self.assertIn('request.headers.get("Authorization")', self.src)
        self.assertNotIn('pathname.match(/^\\/tg\\/bot', self.src)


@unittest.skipUnless(shutil.which("node"), "node not available")
class WorkerSimulation(unittest.TestCase):
    def test_node_tests_pass(self):
        proc = subprocess.run(
            ["node", "--test", "worker.test.mjs"],
            cwd=WORKER_DIR, capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


class ProxyConfig(unittest.TestCase):
    def test_proxy_mode_without_bot_token_valid(self):
        self.assertEqual(bc.config_errors(cfg(telegram_api_base=PROXY)), [])

    def test_proxy_mode_with_real_token_rejected(self):
        errs = bc.config_errors(cfg(
            telegram_api_base=PROXY,
            bot_token="123456789:" + "A" * 35))
        self.assertTrue(any("proxy mode" in e for e in errs), errs)

    def test_direct_mode_still_requires_token(self):
        errs = bc.config_errors(cfg())
        self.assertTrue(any("bot_token" in e for e in errs), errs)

    def test_base_must_be_plain_https(self):
        for bad in ("http://x.example", "https://u:p@x.example",
                    "https://x.example/?q=1", "not a url"):
            errs = bc.config_errors(cfg(telegram_api_base=bad))
            self.assertTrue(any("telegram_api_base" in e for e in errs), (bad, errs))


if __name__ == "__main__":
    unittest.main()
