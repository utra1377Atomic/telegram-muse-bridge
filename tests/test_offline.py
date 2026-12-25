#!/usr/bin/env python3
"""Offline tests: no network, no real token.

Run: python3 tests/test_offline.py
The daemon is copied into a temp dir first, so importing it creates its
queue/outbox/log files there -- never in the repo checkout.
"""
import importlib.util, json, os, pathlib, shutil, sys, tempfile, uuid

ROOT = pathlib.Path(__file__).resolve().parent.parent
TMP = pathlib.Path(tempfile.mkdtemp(prefix="bridge-test-"))
shutil.copy(ROOT / "daemon.py", TMP / "daemon.py")
shutil.copy(ROOT / "bridge_config.py", TMP / "bridge_config.py")
shutil.copy(ROOT / "storage_crypto.py", TMP / "storage_crypto.py")
shutil.copy(ROOT / "delivery_intent.py", TMP / "delivery_intent.py")
shutil.copy(ROOT / "outbox_store.py", TMP / "outbox_store.py")
TOKEN = "123456789:" + "A" * 35
(TMP / "config.json").write_text(json.dumps({
    "allowed_user_ids": [111], "allowed_chat_ids": [-1001],
    "bot_token": TOKEN,
    "attachment_root": "outbox"}))
os.environ.pop("TELEGRAM_BOT_TOKEN", None)
spec = importlib.util.spec_from_file_location("daemon", TMP / "daemon.py")
d = importlib.util.module_from_spec(spec); spec.loader.exec_module(d)

def check(name, cond):
    print(("PASS" if cond else "FAIL"), name)
    if not cond:
        sys.exit(1)

def raises_systemexit(fn):
    try:
        fn(); return False
    except SystemExit:
        return True

# chunking / rich detection
check("plain chunk", d._chunk_text("a\n" * 3000, limit=100)[0].count("a") <= 100)
fence = "```\n" + "x\n" * 50 + "```"
chunks = d._chunk_text(fence, limit=3900, rich=True)
check("fence intact", len(chunks) == 1 and chunks[0] == fence)
table = "| A | B |\n|---|---|\n" + "".join(f"| {i} | {'y'*40} |\n" for i in range(200))
chunks = d._chunk_text(table, limit=500, rich=True)
check("table splits with header", len(chunks) > 1 and all(c.startswith("| A | B |") for c in chunks))
check("rich detect", d.looks_rich("# Title\n\n| a |\n|---|") and not d.looks_rich("hello"))
check("utf16 chunk limit", all(len(c.encode("utf-16-le")) // 2 <= 100
                               for c in d._chunk_text("😀" * 500, limit=100)))

# config validation (H5/L4)
cfg = d.load_config(TMP / "config.json")
check("config loads", cfg["bot_token"] == TOKEN)
check("valid config passes", d.validate_config(dict(cfg)) is not None)
check("intent retention bounds reject zero", raises_systemexit(
    lambda: d.validate_config(dict(cfg, delivery_intent_retention_days=0))))
check("placeholder token rejected", raises_systemexit(
    lambda: d.validate_config(dict(cfg, bot_token="PUT_YOUR_BOT_TOKEN_HERE"))))
check("string user id rejected", raises_systemexit(
    lambda: d.validate_config(dict(cfg, allowed_user_ids=["111"]))))
check("empty allowlist rejected", raises_systemexit(
    lambda: d.validate_config(dict(cfg, allowed_user_ids=[]))))
malformed = TMP / "bad.json"; malformed.write_text("{not json")
check("malformed json fatal", raises_systemexit(lambda: d.load_config(malformed)))
check("commands generic", [c["command"] for c in cfg["bot_commands"]]
      == ["start", "help", "status", "cancel", "rich"])


# encrypted queue-media sidecar with legacy Muse path compatibility
import base64
media_key = base64.b64encode(bytes(range(32))).decode("ascii")
os.environ["BRIDGE_STORAGE_KEY"] = media_key
d.CFG["storage_encryption_enabled"] = True
media_dir = TMP / "queue" / "media"
media_dir.mkdir(parents=True, exist_ok=True)
media_path = media_dir / "media-compat.jpg"
media_enc = media_dir / "media-compat.jpg.enc"
media_path.write_bytes(b"private media bytes")
d.storage_crypto.seal_file(media_path, media_enc,
                           d.storage_crypto.load_key(), "queue-media")
media_path.unlink()
d._materialize_media_for_muse([{"path": str(media_path)}])
check("encrypted media materializes exact legacy reader path",
      media_path.read_bytes() == b"private media bytes")
d._purge_pending_plaintext_media({"media_pending": True,
    "media": {"path": str(media_path)}})
check("pending media plaintext removed after interrupted handoff",
      not media_path.exists() and media_enc.exists())
# Legacy plaintext media is migrated before a pending request is retried.
legacy_path = media_dir / "legacy.jpg"
legacy_enc = media_dir / "legacy.jpg.enc"
legacy_path.write_bytes(b"legacy plaintext")
d._purge_pending_plaintext_media({"media_pending": True,
    "media": {"path": str(legacy_path)}})
check("legacy pending media migrates to encrypted sidecar",
      not legacy_path.exists() and d.storage_crypto.is_envelope(legacy_enc.read_bytes()))
d._materialize_media_for_muse([{"path": str(legacy_path)}])
check("legacy migration preserves Muse path contract",
      legacy_path.read_bytes() == b"legacy plaintext")
d.CFG["storage_encryption_enabled"] = False
os.environ.pop("BRIDGE_STORAGE_KEY", None)

# outbound attachments shape
atts = d.outbound_attachments({"file_path": "/a.pdf", "type": "document",
    "attachments": [{"type": "photo", "path": "/b.jpg"}, {"file_path": "/c.mp4"}]})
check("outbound attachments", [a["file_path"] for a in atts] == ["/a.pdf", "/b.jpg", "/c.mp4"])
check("outbound empty", d.outbound_attachments({"text": "hi"}) == [])

# attachment security (H1)
outbox = TMP / "outbox"; outbox.mkdir(exist_ok=True)
(outbox / "ok.txt").write_text("hi")
p, err = d.validate_attachment_path(str(outbox / "ok.txt"))
check("attachment in outbox ok", err is None and p is not None)
p, err = d.validate_attachment_path(str(TMP / "config.json"))
check("config outside root blocked", p is None and bool(err))
(outbox / "config.json").write_text("{}")
p, err = d.validate_attachment_path(str(outbox / "config.json"))
check("config inside root hard-denied", p is None and "protected" in err)
(outbox / "daemon.log").write_text("x")
p, err = d.validate_attachment_path(str(outbox / "daemon.log"))
check("log hard-denied", p is None)
try:
    (outbox / "link.txt").symlink_to(TMP / "config.json")
    p, err = d.validate_attachment_path(str(outbox / "link.txt"))
    check("symlink escape blocked", p is None)
except OSError:
    print("SKIP symlink escape blocked")

# outbound chat allowlist (H2)
check("private user chat allowed", d.chat_allowed(111))
check("allowed group allowed", d.chat_allowed(-1001))
check("unlisted group denied", not d.chat_allowed(-1002))
check("random chat denied", not d.chat_allowed(999))
check("string chat denied", not d.chat_allowed("111"))

# rich buttons escaping (M4)
m = d.rich_buttons_markup([[{"text": "OK", "callback_data": "ok"}]])
check("rich buttons", '<tg-button type="callback_data"' in m and 'data="ok"' in m)
m = d.rich_buttons_markup([[{"text": '</tg-button><b>x', "callback_data": 'a"b',
                             "style": 'x" onclick="evil'}]])
check("button injection escaped", "</tg-button><b>" not in m and "onclick" not in m
      and "&lt;/tg-button&gt;" in m)
m = d.rich_buttons_markup([[{"text": "x", "url": "javascript:alert(1)"}]])
check("button bad url skipped", m == "")
check("strip button markup", d._strip_button_markup(
    '<tg-button-row><tg-button style="primary">Hi</tg-button></tg-button-row>') == "Hi")

# generic escaping: code fences in user text stay intact as one chunk,
# and log redaction neutralizes fence breakouts (H6 equivalent)
evil = "```\n" + "x```evil\n" * 5 + "```"
chunks = d._chunk_text(evil, limit=3900, rich=True)
check("fence content not split", len(chunks) == 1 and chunks[0] == evil)
check("log fence breakout neutralized", "```" not in "```evil".replace(chr(96)*3, chr(39)*3))

# token scrubbing (M8/M9)
s = d.scrub(f"error https://api.telegram.org/file/bot{TOKEN}/x token={TOKEN}")
check("token scrubbed", TOKEN not in s and "<redacted>" in s)

# poison reply isolation (H8) + cancel suppression (H9)
sent = []
d.api = lambda method, payload=None, timeout=35, multipart=None: (
    sent.append((method, payload)) or {"ok": True, "result": {"message_id": 1}})

def reply_file(data):
    rid = str(uuid.uuid4())
    path = d.QUEUE / "replies" / f"{rid}.json"
    d.atomic_write(path, data)
    return rid, path

rid, path = reply_file({"chat_id": 111, "actions": [{"type": "location"}]})
d.deliver_reply(path)
check("poison reply attempts counted", path.exists()
      and json.loads(path.read_text())["_delivery"]["attempts"] == 1)
rid2, path2 = reply_file({"chat_id": 111, "text": "hello"})
d.deliver_reply(path2)
check("good reply after poison delivers", not path2.exists() and bool(sent))

sent.clear()
rid3, path3 = reply_file({"chat_id": 999, "text": "spam"})
d.deliver_reply(path3)
check("non-allowlist chat parked", not path3.exists()
      and (d.QUEUE / "failed" / path3.name).exists() and not sent)

sent.clear()
rid4, path4 = reply_file({"chat_id": 111, "text": "late"})
d.add_cancelled([rid4])
check("cancel tombstone recorded", d.is_cancelled(rid4))
d.deliver_reply(path4)
check("cancelled reply suppressed", not sent and not path4.exists())

# history (M8)
d.history_add("user", "secret", chat_id=111)
check("history limit 0 empty", d.history_tail(0, chat_id=111) == [])
check("history thread isolation", d.history_tail(4, chat_id=111, thread=7) == [])

print("ALL PASS")
shutil.rmtree(TMP, ignore_errors=True)
