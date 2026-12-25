"""Static + simulated checks for cloudflare-worker/worker.js.

The real behaviour tests are node:test cases in
cloudflare-worker/worker.test.mjs (mock AI binding + mock KV). This
wrapper runs them when node is available and always checks the
security invariants that must hold in the shipped source: no
Cloudflare API token, AI binding use, secret comparison, caps, and
no content logging.
"""
import os
import shutil
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKER_DIR = os.path.join(ROOT, "cloudflare-worker")


class WorkerSourceInvariants(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(os.path.join(WORKER_DIR, "worker.js"),
                  encoding="utf-8") as fh:
            cls.src = fh.read()

    def test_uses_ai_binding_not_api_token(self):
        self.assertIn("env.AI.run", self.src)
        self.assertNotIn("api.cloudflare.com", self.src)
        self.assertNotIn("CLOUDFLARE_API_TOKEN", self.src)

    def test_shared_secret_and_caps_present(self):
        for needle in ("AI_SHARED_SECRET", "TG_SHARED_SECRET",
                       "TELEGRAM_BOT_TOKEN", "DAILY_CAP",
                       "AI_RATE_PER_MIN", "TG_RATE_PER_MIN",
                       "secretMatches", "429"):
            self.assertIn(needle, self.src)

    def test_no_content_logging(self):
        self.assertNotIn("console.log", self.src)
        self.assertNotIn("console.error", self.src)


@unittest.skipUnless(shutil.which("node"), "node not available")
class WorkerSimulation(unittest.TestCase):
    def test_node_tests_pass(self):
        proc = subprocess.run(
            ["node", "--test", "worker.test.mjs"],
            cwd=WORKER_DIR, capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)


if __name__ == "__main__":
    unittest.main()
