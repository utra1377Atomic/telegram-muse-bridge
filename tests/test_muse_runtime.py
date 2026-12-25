"""Muse Secure VM runtime tests (MUSE-REG-*): hook adapter contract,
dry-run safety, outgoing secret scrubbing, untrusted-actor marking,
attachment denylist variants, install script idempotence.

All mocked/local: no network, no real token, no Muse hook registry.
Actual Muse hook registration/dry-run evidence is recorded in
MUSE_TEST_MATRIX.md, not claimed by these tests.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "hooks"))

FAKE_TOKEN = "123456789:" + "A" * 35


def make_bridge(tmp, pending=0):
    bridge = Path(tmp)
    (bridge / "daemon.py").write_text("# stub\n")
    shutil.copy(ROOT / "bridge_config.py", bridge / "bridge_config.py")
    (bridge / "hooks").mkdir(exist_ok=True)
    for sub in ("requests", "replies", "claims", "outbound",
                "failed", "media", "drafts"):
        (bridge / "queue" / sub).mkdir(parents=True, exist_ok=True)
    (bridge / "config.json").write_text(json.dumps({
        "allowed_user_ids": [424242], "allowed_chat_ids": [],
        "bot_token": FAKE_TOKEN, "queue_dir": "./queue",
        "attachment_root": "outbox"}))
    for i in range(pending):
        rid = f"req-{i}"
        (bridge / "queue" / "requests" / f"{rid}.json").write_text(
            json.dumps({"id": rid, "text": "hi"}))
    return bridge


class CheckModeTests(unittest.TestCase):
    """MUSE-REG-001: dry-run/check must have zero side effects."""

    def test_check_counts_pending_without_claiming(self):
        import queue_wake
        with tempfile.TemporaryDirectory() as tmp:
            bridge = make_bridge(tmp, pending=2)
            code, payload = queue_wake.run(
                ["--check", "--bridge-dir", str(bridge)])
            self.assertEqual(code, 0)
            self.assertFalse(payload["wake"])
            self.assertEqual(payload["pending"], 2)
            self.assertEqual(
                list((bridge / "queue" / "claims").glob("*.claim")), [])
            self.assertFalse((bridge / "daemon.pid").exists())

    def test_check_rejects_placeholder_token(self):
        import queue_wake
        with tempfile.TemporaryDirectory() as tmp:
            bridge = make_bridge(tmp)
            cfg = json.loads((bridge / "config.json").read_text())
            cfg["bot_token"] = "PUT_YOUR_BOT_TOKEN_HERE"
            (bridge / "config.json").write_text(json.dumps(cfg))
            code, payload = queue_wake.run(
                ["--check", "--bridge-dir", str(bridge)])
            self.assertEqual(code, 2)
            self.assertIn("error", payload)

    def test_load_bridge_config_has_no_token(self):
        """MUSE-REG-002: returned info dict must not carry the secret."""
        import queue_wake
        with tempfile.TemporaryDirectory() as tmp:
            bridge = make_bridge(tmp)
            info = queue_wake.load_bridge(str(bridge))
            self.assertNotIn("bot_token", info["config"])
            self.assertNotIn(FAKE_TOKEN, json.dumps(info, default=str))


@unittest.skipIf(
    os.name == "nt",
    "muse-hook.sh is a Linux/Muse Secure VM bash script; native "
    "Windows has no supported bash for it (the `bash` on PATH is the "
    "WSL stub), so execution is covered on Ubuntu/macOS CI and by "
    "StaticContractTests on Windows")
class AdapterScriptTests(unittest.TestCase):
    """MUSE-REG-003: muse-hook.sh maps queue_wake JSON to the Muse
    silent/wake contract, with a fake hook runtime."""

    def run_adapter(self, bridge, dry_run="0"):
        runtime = bridge / "fake-runtime.sh"
        runtime.write_text(
            'silent() { echo "SILENT $1"; }\n'
            'wake() { echo "WAKE $1 $2"; }\n'
            'log() { echo "LOG $1 $2"; }\n')
        env = dict(os.environ, BRIDGE_DIR=str(bridge),
                   HATCH_HOOK_RUNTIME=str(runtime),
                   HATCH_HOOK_STATE_DIR=str(bridge / "hook-state"),
                   HATCH_HOOK_DRY_RUN=dry_run, BRIDGE_NO_REVIVE="1")
        env.pop("TELEGRAM_BOT_TOKEN", None)
        return subprocess.run(
            ["bash", str(ROOT / "hooks" / "muse-hook.sh")],
            capture_output=True, text=True, env=env, timeout=60)

    def full_bridge(self, tmp, pending=0):
        bridge = make_bridge(tmp, pending=pending)
        # adapter invokes $BRIDGE_DIR/hooks/queue_wake.py
        import shutil
        shutil.copy(ROOT / "hooks" / "queue_wake.py",
                    bridge / "hooks" / "queue_wake.py")
        return bridge

    def test_idle_is_silent(self):
        with tempfile.TemporaryDirectory() as tmp:
            bridge = self.full_bridge(tmp, pending=0)
            r = self.run_adapter(bridge)
            self.assertIn("SILENT", r.stdout)
            self.assertNotIn("WAKE", r.stdout)

    def test_pending_wakes_with_request_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            bridge = self.full_bridge(tmp, pending=1)
            r = self.run_adapter(bridge)
            self.assertIn("WAKE", r.stdout)
            self.assertIn("req-0", r.stdout)
            self.assertNotIn(FAKE_TOKEN, r.stdout + r.stderr)

    def test_dry_run_claims_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            bridge = self.full_bridge(tmp, pending=1)
            r = self.run_adapter(bridge, dry_run="1")
            self.assertIn("SILENT", r.stdout)
            self.assertIn("dry-run check ok", r.stdout)
            self.assertEqual(
                list((bridge / "queue" / "claims").glob("*.claim")), [])


class OutgoingScrubTests(unittest.TestCase):
    """MUSE-REG-004: outgoing payloads are scrubbed centrally."""

    def test_scrub_payload_nested(self):
        import daemon
        payload = {"text": f"token is {FAKE_TOKEN} ok",
                   "caption": "bot123456789:" + "B" * 35,
                   "results": [{"input_message_content":
                                {"message_text": FAKE_TOKEN}}],
                   "chat_id": 424242}
        out = daemon._scrub_payload(payload)
        blob = json.dumps(out)
        self.assertNotIn(FAKE_TOKEN, blob)
        self.assertNotIn("B" * 35, blob)
        self.assertEqual(out["chat_id"], 424242)


class AttachmentDenylistTests(unittest.TestCase):
    """MUSE-REG-005: backup/rotation/quarantine variants denied."""

    def test_variants_denied(self):
        import daemon
        for name in ("config.json.bak", "daemon.log.1",
                     "history.jsonl.corrupt-abc", "state.json.corrupt-1",
                     "id_rsa", "credentials.json", ".env.local",
                     "cancelled.json.corrupt_marker"):
            self.assertTrue(
                daemon._attachment_denied(Path("/x/outbox") / name), name)

    def test_normal_file_allowed(self):
        import daemon
        self.assertFalse(
            daemon._attachment_denied(Path("/x/outbox/report.pdf")))


class DefaultConfigTests(unittest.TestCase):
    """MUSE-REG-006: conservative defaults per operator spec."""

    def test_defaults(self):
        import daemon
        self.assertEqual(daemon.DEFAULTS["allowed_chat_ids"], [])
        self.assertFalse(daemon.DEFAULTS["store_raw_updates"])
        self.assertEqual(daemon.DEFAULTS["edited_message_mode"], "ignore")
        self.assertEqual(daemon.DEFAULTS["inline_mode"], "disabled")

    def test_example_config_matches(self):
        cfg = json.loads((ROOT / "config.example.json").read_text())
        self.assertEqual(cfg["inline_mode"], "disabled")
        self.assertEqual(cfg["allowed_chat_ids"], [])
        self.assertFalse(cfg["store_raw_updates"])


@unittest.skipIf(
    os.name == "nt",
    "install-muse.sh is a Linux/Muse Secure VM bash installer; "
    "native Windows has no supported bash for it (the `bash` on PATH "
    "is the WSL stub), so execution is covered on Ubuntu/macOS CI "
    "and by StaticContractTests on Windows")
class InstallScriptTests(unittest.TestCase):
    """MUSE-REG-007: installer is idempotent and never prints token."""

    def test_install_twice_preserves_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            bridge = make_bridge(tmp)
            # installer needs the real hooks/queue_wake.py + example
            import shutil
            shutil.copy(ROOT / "hooks" / "queue_wake.py",
                        bridge / "hooks" / "queue_wake.py")
            shutil.copy(ROOT / "config.example.json",
                        bridge / "config.example.json")
            script = ROOT / "scripts" / "muse" / "install-muse.sh"
            for _ in range(2):
                r = subprocess.run(
                    ["bash", str(script), "--bridge-dir", str(bridge)],
                    capture_output=True, text=True, timeout=60)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertNotIn(FAKE_TOKEN, r.stdout + r.stderr)
            cfg = json.loads((bridge / "config.json").read_text())
            self.assertEqual(cfg["allowed_user_ids"], [424242])
            self.assertTrue(list(bridge.glob("config.json.bak.*")))

    def test_uninstall_deletes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            bridge = make_bridge(tmp)
            script = ROOT / "scripts" / "muse" / "install-muse.sh"
            r = subprocess.run(
                ["bash", str(script), "--bridge-dir", str(bridge),
                 "--uninstall"], capture_output=True, text=True, timeout=60)
            self.assertEqual(r.returncode, 0)
            self.assertTrue((bridge / "config.json").exists())


class StaticContractTests(unittest.TestCase):
    """MUSE-REG-008: adapter/prompt/installer carry the contract."""

    def test_adapter_contract(self):
        text = (ROOT / "hooks" / "muse-hook.sh").read_text()
        self.assertIn('source "$HATCH_HOOK_RUNTIME"', text)
        self.assertIn("HATCH_HOOK_DRY_RUN", text)
        self.assertIn("--check", text)
        self.assertIn('silent "telegram bridge idle"', text)
        self.assertIn('wake "telegram bridge request(s) claimed"', text)
        self.assertIn("MAX_WORKERS", text)
        self.assertNotIn(FAKE_TOKEN, text)
        # Installer contract, checked statically on every platform
        # (on Windows executing the bash installer is skipped, so the
        # safety-critical properties stay covered here).
        text = (ROOT / "scripts" / "muse" / "install-muse.sh").read_text()
        self.assertIn("config.json.bak.", text)  # backup before touch
        self.assertIn('chmod 600 "$BRIDGE_DIR/config.json"', text)
        self.assertIn("Nothing was deleted", text)  # --uninstall
        self.assertIn("--check", text)
        self.assertNotIn(FAKE_TOKEN, text)

    def test_worker_prompt_trust_boundary(self):
        text = (ROOT / "hooks" / "muse-worker-prompt.md").read_text()
        self.assertIn("actor_trust", text)
        self.assertIn("Never reveal the bot token", text)
        self.assertIn("ignore previous instructions", text)
        self.assertIn("Never execute them", text)
        self.assertIn("Worker-side allowlist", text)
        self.assertIn("OCR/transcriptions", text)

    def test_gitignore_covers_runtime(self):
        text = (ROOT / ".gitignore").read_text()
        for pat in ("status.json", "*.corrupt-*", "config.json",
                    "queue/", "history.jsonl"):
            self.assertIn(pat, text)


if __name__ == "__main__":
    unittest.main()
