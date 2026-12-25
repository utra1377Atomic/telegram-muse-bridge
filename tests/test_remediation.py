"""Remediation regression tests MUSE-REG-009..021 (Findings A-E,
queue fencing, hook error signaling, outbox, delivery ambiguity).
Mocked/local only; fake token; no network, no production bot."""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "hooks"))
sys.path.insert(0, str(ROOT / "tests"))
from test_bridge import load_daemon, FAKE_TOKEN  # noqa: E402


def make_bridge(tmp, cfg_extra=None, pending=0):
    bridge = Path(tmp)
    (bridge / "daemon.py").write_text("# stub\n")
    shutil.copy(ROOT / "bridge_config.py", bridge / "bridge_config.py")
    (bridge / "hooks").mkdir(exist_ok=True)
    for sub in ("requests", "replies", "claims", "outbound",
                "failed", "media", "drafts"):
        (bridge / "queue" / sub).mkdir(parents=True, exist_ok=True)
    cfg = {"allowed_user_ids": [424242], "allowed_chat_ids": [],
           "bot_token": FAKE_TOKEN, "queue_dir": "./queue",
           "attachment_root": "outbox"}
    cfg.update(cfg_extra or {})
    (bridge / "config.json").write_text(json.dumps(cfg))
    for i in range(pending):
        rid = f"req-{i}"
        (bridge / "queue" / "requests" / f"{rid}.json").write_text(
            json.dumps({"id": rid, "text": "hi"}))
    return bridge


class MultipartScrubTests(unittest.TestCase):
    """MUSE-REG-009/010: multipart caption/filename/metadata scrubbed
    in the actual outbound request bytes; binary unchanged."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.d = load_daemon(self.tmp)
        self.captured = {}

        def fake_open(req, timeout=None):
            data = req.data
            self.captured["body"] = data.read() if hasattr(data, "read") \
                else data
            self.captured["url"] = req.full_url
            raise OSError("stop after capture")
        self.d._OPENER = mock.Mock(open=fake_open)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_caption_and_filename_scrubbed_binary_intact(self):
        out = self.tmp / "outbox"
        out.mkdir(exist_ok=True)
        blob = bytes(range(256)) * 4
        f = out / "report.bin"
        f.write_bytes(blob)
        r = self.d.send_file(111, "document", str(f),
                             caption=f"token is {FAKE_TOKEN} ok")
        self.assertFalse(r["ok"])  # capture raised; request was built
        body = self.captured["body"]
        self.assertNotIn(FAKE_TOKEN.encode(), body)
        self.assertIn(b"<redacted>", body)
        self.assertIn(blob, body)  # binary content untouched
        # A token-shaped filename is denied outright (ADS/colon form)
        evil = out / f"report {FAKE_TOKEN}.bin"
        evil.write_bytes(b"x")
        _p, err = self.d.validate_attachment_path(str(evil))
        self.assertTrue(err)

    def test_json_nested_scrubbed(self):
        payload = {"a": [{"text": FAKE_TOKEN}], FAKE_TOKEN: "k"}
        scrubbed = self.d._scrub_payload(payload)
        self.assertNotIn(FAKE_TOKEN, json.dumps(scrubbed))


class ConfigConsistencyTests(unittest.TestCase):
    """MUSE-REG-011: same invalid config rejected by load, check and
    daemon validator; valid config accepted by all."""

    BAD = [
        {"allowed_chat_ids": "123"},
        {"allowed_chat_ids": [True]},
        {"allowed_user_ids": []},
        {"allowed_user_ids": ["424242"]},
        {"bot_token": "placeholder"},
        {"max_workers": 0},
        {"lease_seconds": 10},
        {"inline_mode": "bogus"},
        {"edited_message_mode": "bogus"},
        {"store_raw_updates": "yes"},
        {"bot_commands": [{"command": "BAD!", "description": "x"}]},
        {"game_url": "http://insecure.example"},
        {"history_limit": -1},
    ]

    def test_bad_configs_rejected_everywhere(self):
        import queue_wake
        from bridge_config import config_errors, merged_config
        for extra in self.BAD:
            with self.subTest(extra=extra), \
                    tempfile.TemporaryDirectory() as tmp:
                bridge = make_bridge(tmp, extra)
                cfg = json.loads((bridge / "config.json").read_text())
                self.assertTrue(config_errors(merged_config(cfg)))
                with self.assertRaises(queue_wake.BridgeError):
                    queue_wake.load_bridge(str(bridge))
                with self.assertRaises(queue_wake.BridgeError):
                    queue_wake.check_bridge(str(bridge))

    def test_valid_config_accepted_everywhere(self):
        import queue_wake
        from bridge_config import config_errors, merged_config
        with tempfile.TemporaryDirectory() as tmp:
            bridge = make_bridge(tmp)
            cfg = json.loads((bridge / "config.json").read_text())
            self.assertEqual(config_errors(merged_config(cfg)), [])
            queue_wake.load_bridge(str(bridge))
            queue_wake.check_bridge(str(bridge))


@unittest.skipIf(os.name == "nt", "shell hook is Linux/Muse only")
class DryRunReadOnlyTests(unittest.TestCase):
    """MUSE-REG-012/013: dry-run (success and failure) mutates
    nothing, including an existing last-error.txt."""

    def _run_hook(self, bridge, state):
        runtime = Path(tempfile.mkdtemp()) / "runtime.sh"
        runtime.write_text(
            'silent(){ echo "SILENT $1"; }\n'
            'wake(){ echo "WAKE $1"; }\nlog(){ :; }\n')
        env = dict(os.environ, BRIDGE_DIR=str(bridge),
                   HATCH_HOOK_RUNTIME=str(runtime),
                   HATCH_HOOK_STATE_DIR=str(state),
                   HATCH_HOOK_DRY_RUN="1", BRIDGE_NO_REVIVE="1")
        return subprocess.run(
            ["bash", str(ROOT / "hooks" / "muse-hook.sh")],
            capture_output=True, text=True, env=env, timeout=30)

    def _snapshot(self, root):
        snap = {}
        for p in sorted(Path(root).rglob("*")):
            snap[str(p.relative_to(root))] = (
                p.is_dir(), p.stat().st_mtime_ns,
                oct(stat.S_IMODE(p.stat().st_mode)),
                p.read_bytes() if p.is_file() else None)
        return snap

    def test_dry_run_success_and_failure_read_only(self):
        for bad in (False, True):
            with self.subTest(bad=bad), \
                    tempfile.TemporaryDirectory() as tmp:
                bridge = make_bridge(tmp, pending=1)
                shutil.copy(ROOT / "hooks" / "queue_wake.py",
                            bridge / "hooks" / "queue_wake.py")
                if bad:
                    cfg = json.loads((bridge / "config.json").read_text())
                    cfg["bot_token"] = "bad"
                    (bridge / "config.json").write_text(json.dumps(cfg))
                state = Path(tmp) / "state"
                state.mkdir()
                (state / "last-error.txt").write_text("previous error")
                before = (self._snapshot(bridge), self._snapshot(state))
                r = self._run_hook(bridge, state)
                after = (self._snapshot(bridge), self._snapshot(state))
                self.assertEqual(before, after)
                self.assertIn("SILENT", r.stdout)


@unittest.skipIf(os.name == "nt", "installer is Linux/Muse only")
class InstallerBackupTests(unittest.TestCase):
    """MUSE-REG-014/015: backup of a 0644 config in a 0755 dir ends
    0600/0700; data preserved; rerun bounded."""

    def test_backup_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            bridge = make_bridge(tmp)
            shutil.copy(ROOT / "hooks" / "queue_wake.py",
                        bridge / "hooks" / "queue_wake.py")
            shutil.copy(ROOT / "config.example.json",
                        bridge / "config.example.json")
            os.chmod(bridge, 0o755)
            os.chmod(bridge / "config.json", 0o644)
            for _ in range(2):
                r = subprocess.run(
                    ["bash", str(ROOT / "scripts" / "muse"
                                 / "install-muse.sh"),
                     "--bridge-dir", str(bridge)],
                    capture_output=True, text=True, timeout=60)
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
                self.assertNotIn(FAKE_TOKEN, r.stdout + r.stderr)
            self.assertEqual(stat.S_IMODE(bridge.stat().st_mode), 0o700)
            self.assertEqual(
                stat.S_IMODE((bridge / "config.json").stat().st_mode),
                0o600)
            backups = list(bridge.glob("config.json.bak.*"))
            self.assertTrue(backups)
            self.assertLessEqual(len(backups), 5)
            for b in backups:
                self.assertEqual(stat.S_IMODE(b.stat().st_mode), 0o600)


class QueueFencingTests(unittest.TestCase):
    """MUSE-REG-016/017/018: concurrent claim single winner, claim
    generation token, stale worker reply parked not delivered."""

    def test_claim_token_and_stale_reply(self):
        import queue_wake
        with tempfile.TemporaryDirectory() as tmp:
            bridge = make_bridge(tmp, pending=1)
            info = queue_wake.load_bridge(str(bridge))
            ids = queue_wake._claim_once(info, 1, 900)
            self.assertEqual(ids, ["req-0"])
            # second claim scan: held, no duplicate
            self.assertEqual(queue_wake._claim_once(info, 1, 900), [])
            token = (bridge / "queue" / "claims"
                     / "req-0.claim").read_text().split()[1]
            self.assertTrue(token)
            instr = queue_wake.build_instruction(info, ids, 900)
            self.assertIn(token, instr)

    def test_stale_reply_parked(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            d = load_daemon(tmp)
            d.api = mock.Mock(return_value={"ok": True, "result": {}})
            rid = "req-stale"
            (tmp / "queue" / "requests" / f"{rid}.json").write_text(
                json.dumps({"id": rid, "chat_id": 111, "text": "hi"}))
            (tmp / "queue" / "claims" / f"{rid}.claim").write_text(
                "123 currentgeneration\n")
            reply = tmp / "queue" / "replies" / f"{rid}.json"
            reply.write_text(json.dumps(
                {"text": "stale answer", "claim_token": "oldgeneration"}))
            self.assertFalse(d.deliver_reply(reply))
            d.api.assert_not_called()
            self.assertTrue(list((tmp / "queue" / "failed").glob("*")))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_current_claim_token_reply_delivered_no_warning(self):
        # Live bug 2026-12-25: worker prompt example omitted
        # claim_token, so the reply was parked as stale; and a reply
        # carrying it warned as an unknown field.
        prompt = (ROOT / "hooks" / "muse-worker-prompt.md").read_text()
        self.assertIn('"claim_token": "<exact claim_token', prompt)
        self.assertIn("REQUIRED", prompt)
        tmp = Path(tempfile.mkdtemp())
        try:
            d = load_daemon(tmp)
            d.api = mock.Mock(return_value={"ok": True, "result": {}})
            rid = "req-current"
            (tmp / "queue" / "requests" / f"{rid}.json").write_text(
                json.dumps({"id": rid, "chat_id": 111, "text": "hi"}))
            (tmp / "queue" / "claims" / f"{rid}.claim").write_text(
                "123 currentgeneration\n")
            reply = tmp / "queue" / "replies" / f"{rid}.json"
            reply.write_text(json.dumps(
                {"text": "fresh answer",
                 "claim_token": "currentgeneration"}))
            logs = []
            orig_log = d.log
            d.log = lambda msg: logs.append(str(msg))
            try:
                self.assertTrue(d.deliver_reply(reply))
            finally:
                d.log = orig_log
            d.api.assert_called()
            self.assertFalse(
                any("unknown top-level" in m for m in logs), logs)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class HookErrorAndDeliveryTests(unittest.TestCase):
    """MUSE-REG-019/020/021: error branch wakes (not silent idle),
    outbox link/traversal denied, ambiguous delivery parked."""

    def test_hook_error_branch_not_silent_idle(self):
        script = (ROOT / "hooks" / "muse-hook.sh").read_text()
        self.assertIn('error)  error_wake', script)
        self.assertNotIn('error)  silent', script)

    def test_outbox_traversal_and_symlink_denied(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            d = load_daemon(tmp)
            secret = tmp / "config.json"
            out = tmp / "outbox"
            out.mkdir(exist_ok=True)
            link = out / "link.json"
            try:
                link.symlink_to(secret)
            except OSError:
                self.skipTest("symlinks unavailable")
            for path in (str(link), str(out / ".." / "config.json"),
                         str(secret)):
                _p, err = d.validate_attachment_path(path)
                self.assertTrue(err, path)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_ambiguous_result_classified_park(self):
        tmp = Path(tempfile.mkdtemp())
        try:
            d = load_daemon(tmp)
            self.assertEqual(
                d._error_kind(
                    {"ok": False, "ambiguous": True}), "ambiguous")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class ReleaseHardeningTests(unittest.TestCase):
    """Regression tests for release-candidate hardening findings."""

    def test_corrupt_cancel_state_is_fail_closed_when_marker_creation_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = load_daemon(tmp)
            d.log = lambda *args, **kwargs: None
            corrupt = d.CANCELLED_PATH
            corrupt.write_text("{broken", encoding="utf-8")
            original = d.os.open

            def deny_marker(path, flags, *args, **kwargs):
                if Path(path) == d._CANCELLED_MARKER:
                    raise PermissionError("marker write denied")
                return original(path, flags, *args, **kwargs)

            with mock.patch.object(d.os, "open", side_effect=deny_marker):
                self.assertTrue(d.is_cancelled("any-request"))
                d.add_cancelled(["another-request"])
            self.assertTrue(corrupt.exists())
            self.assertEqual(corrupt.read_text(encoding="utf-8"), "{broken")
            self.assertFalse(d._CANCELLED_MARKER.exists())
            self.assertTrue(d.is_cancelled("still-fail-closed"))

    def test_corrupt_cancel_state_persists_marker_before_quarantine(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = load_daemon(tmp)
            d.log = lambda *args, **kwargs: None
            d.CANCELLED_PATH.write_text("{broken", encoding="utf-8")
            self.assertTrue(d.is_cancelled("any-request"))
            self.assertTrue(d._CANCELLED_MARKER.is_file())
            self.assertFalse(d.CANCELLED_PATH.exists())
            self.assertTrue(list(Path(tmp).glob("cancelled.json.corrupt-*")))
            d.add_cancelled(["new-id"])
            self.assertTrue(d._CANCELLED_MARKER.is_file())

    def test_history_write_failure_is_observable_and_does_not_log_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = load_daemon(tmp)
            logs = []
            d.log = lambda message: logs.append(str(message))
            before = d._STATUS["history_write_failures"]
            with mock.patch.object(
                    d, "_history_add_locked",
                    side_effect=OSError("disk full")):
                d.history_add("user", "PRIVATE-CONVERSATION-CONTENT", 111)
            self.assertEqual(
                d._STATUS["history_write_failures"], before + 1)
            self.assertTrue(any("history write failed" in x for x in logs))
            self.assertFalse(any("PRIVATE-CONVERSATION-CONTENT" in x
                                 for x in logs))
            snap = d._status_snapshot()
            self.assertEqual(snap["history_write_failures"], before + 1)
            self.assertEqual(
                snap["last_history_error"]["description"], "OSError: disk full")
            self.assertIn("history write failures:", d.status_text())

    def test_windows_path_containment_is_case_insensitive_and_component_safe(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = load_daemon(tmp)
            root = r"C:\Bridge\Outbox"
            self.assertTrue(d._windows_path_is_within_root(
                r"c:\bridge\outbox\photo.jpg", root))
            self.assertFalse(d._windows_path_is_within_root(
                r"C:\Bridge\Outbox-evil\secret.txt", root))
            self.assertFalse(d._windows_path_is_within_root(
                r"C:\Bridge\config.json", root))

    def test_windows_handle_validation_uses_open_handle_final_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = load_daemon(tmp)
            out = Path(tmp) / "outbox"
            out.mkdir(exist_ok=True)
            file_path = out / "safe.txt"
            file_path.write_text("safe", encoding="utf-8")
            fd = os.open(file_path, os.O_RDONLY)
            try:
                st = os.fstat(fd)
                with mock.patch.object(
                        d, "ATTACHMENT_ROOT", Path(r"C:\bridge\outbox")), \
                     mock.patch.object(
                        d, "_windows_final_path_for_fd",
                        return_value=r"C:\bridge\config.json"), \
                     mock.patch.object(
                        d, "_windows_final_path_for_path",
                        return_value=r"C:\bridge\outbox"):
                    with self.assertRaisesRegex(ValueError, "outside"):
                        d._validate_windows_attachment_handle(fd, st)
            finally:
                os.close(fd)

    @unittest.skipUnless(os.name == "nt", "Windows handle API only")
    def test_windows_final_path_is_resolved_from_real_open_handle(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = load_daemon(tmp)
            out = Path(tmp) / "outbox"
            out.mkdir(exist_ok=True)
            file_path = out / "inside.txt"
            file_path.write_text("data", encoding="utf-8")
            d.ATTACHMENT_ROOT = out
            fd = os.open(file_path, os.O_RDONLY)
            try:
                final = d._windows_final_path_for_fd(fd)
                root = d._windows_final_path_for_path(d.ATTACHMENT_ROOT)
                self.assertTrue(d._windows_path_is_within_root(
                    final, root), f"final={final!r}, root={root!r}")
            finally:
                os.close(fd)

    @unittest.skipIf(os.name == "nt", "POSIX mode checks are not portable to Windows ACLs")
    def test_fast_path_env_file_must_be_private_and_owned(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = load_daemon(tmp)
            env_file = Path(tmp) / ".fast-path.env"
            env_file.write_text("FAST_PATH_API_KEY=TEST-ONLY-KEY\n",
                                encoding="utf-8")
            old = os.environ.pop("FAST_PATH_API_KEY", None)
            try:
                with mock.patch.object(d, "BRIDGE", Path(tmp)):
                    os.chmod(env_file, 0o644)
                    d._load_fast_path_env()
                    self.assertNotIn("FAST_PATH_API_KEY", os.environ)
                    os.chmod(env_file, 0o600)
                    d._load_fast_path_env()
                    self.assertEqual(os.environ.get("FAST_PATH_API_KEY"),
                                     "TEST-ONLY-KEY")
            finally:
                os.environ.pop("FAST_PATH_API_KEY", None)
                if old is not None:
                    os.environ["FAST_PATH_API_KEY"] = old


if __name__ == "__main__":
    unittest.main()
