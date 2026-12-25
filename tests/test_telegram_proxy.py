"""Telegram proxy Worker + daemon proxy-mode config checks.

Node tests in cloudflare-worker/worker.test.mjs cover the
forwarding behaviour with a mock fetch; here: source invariants and
bridge_config proxy-mode validation (real token must be absent).
"""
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
        with open(os.path.join(WORKER_DIR, "worker.js"),
                  encoding="utf-8") as fh:
            cls.src = fh.read()

    def test_token_only_from_worker_secret(self):
        self.assertIn("env.TELEGRAM_BOT_TOKEN", self.src)
        self.assertIn("env.TG_SHARED_SECRET", self.src)
        self.assertIn("secretMatches", self.src)
        self.assertIn("TG_RATE_PER_MIN", self.src)

    def test_allowlist_matches_daemon_methods_exactly(self):
        import re
        with open(os.path.join(ROOT, "daemon.py"), encoding="utf-8") as fh:
            daemon = fh.read()
        used = set(re.findall(
            r'"((?:get|send|edit|delete|pin|unpin|copy|forward|answer'
            r'|set|approve|decline)[A-Za-z]+)"', daemon))
        block = self.src.split("ALLOWED_TG_METHODS")[1].split("]);")[0]
        allowed = set(re.findall(r'"([A-Za-z]+)"', block))
        self.assertEqual(used, allowed)
        for dangerous in ("setWebhook", "deleteWebhook", "banChatMember"):
            self.assertNotIn(dangerous, allowed)

    def test_secret_in_header_not_url(self):
        self.assertIn("X-Bridge-Secret", self.src)
        with open(os.path.join(ROOT, "daemon.py"), encoding="utf-8") as fh:
            daemon = fh.read()
        self.assertIn("botproxy", daemon)
        self.assertIn("X-Bridge-Secret", daemon)

    def test_no_logging(self):
        self.assertNotIn("console.log", self.src)
        self.assertNotIn("console.error", self.src)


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
            self.assertTrue(any("telegram_api_base" in e for e in errs),
                            (bad, errs))


if __name__ == "__main__":
    unittest.main()
