import json, sys, tempfile, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import daemon

class StaleBackupWarning(unittest.TestCase):
    def test_detects_only_backups_with_token(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)
            (p / "config.json.bak.1").write_text(json.dumps({"bot_token": "x"}), encoding="utf-8")
            (p / "config.json.bak.2").write_text(json.dumps({"bot_token": ""}), encoding="utf-8")
            (p / "config.json.bak.3").write_text("not json", encoding="utf-8")
            (p / "other.json").write_text(json.dumps({"bot_token": "y"}), encoding="utf-8")
            self.assertEqual(daemon.stale_config_backups_with_token(d),
                             ["config.json.bak.1"])

if __name__ == "__main__":
    unittest.main()
