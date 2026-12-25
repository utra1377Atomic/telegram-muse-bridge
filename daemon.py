#!/usr/bin/env python3
"""Telegram <-> personal-agent file-queue bridge daemon.

Architecture:
  user -> bot daemon -> queue/requests/<uuid>.json
  5s hook claims atomically (noclobber, max 2 workers, 300s lease)
    and wakes an agent worker only when a request exists
  worker -> queue/replies/<uuid>.json (atomic rename)
  daemon polls replies/outbound every 500ms, delivers, cleans up;
  a 15s sweeper clears orphan thinking indicators and writes heartbeat.
Token comes from TELEGRAM_BOT_TOKEN or config.json (gitignored).
Token is injected via TELEGRAM_BOT_TOKEN (preferred, from a secret store)
or config.json. It is never logged.
Idle cost is zero agent tokens: no AI API is called by this daemon.
"""
import html, json, os, re, sys, threading, time, urllib.error, urllib.parse, urllib.request, uuid
from datetime import datetime, timezone
from pathlib import Path

BRIDGE = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("BRIDGE_CONFIG", BRIDGE / "config.json"))
DEFAULTS = {
    "allowed_user_ids": [], "allowed_chat_ids": [],
    "bot_token": "", "queue_dir": "./queue",
    "history_limit": 4, "history_char_cap": 600,
    "thinking_text": "thinking...", "rich_rtl": False,
    "attachment_root": "outbox",
    "max_download_mb": 20, "max_upload_mb": 50,
    "max_workers": 2, "lease_seconds": 300, "hook_interval_seconds": 5,
    "history_max_total_chars": 20000, "history_retention_days": 30,
    "media_retention_days": 7, "failed_retention_days": 7,
    "album_debounce_ms": 1200, "album_max_items": 10,
    "edited_message_mode": "ignore", "inline_mode": "echo",
    "inline_answer_timeout_seconds": 8,
    "streaming_enabled": True, "draft_can_stop": True,
    "store_raw_updates": False,
    "bot_commands": [
        {"command": "start", "description": "Start"},
        {"command": "help", "description": "Help"},
        {"command": "status", "description": "Bridge status"},
        {"command": "cancel", "description": "Cancel queue"},
        {"command": "rich", "description": "Render text as Rich"}],
}
KNOWN_CONFIG_KEYS = set(DEFAULTS)
_TOKEN_RE = re.compile(r"\d+:[\w-]{30,}")


def load_config(path=CONFIG_PATH):
    """Load config. A missing file yields defaults (validate_config() then
    fails loudly in main); a present-but-malformed file is FATAL -- never
    silently fall back to defaults (that made a silent, dead bot)."""
    cfg = dict(DEFAULTS)
    path = Path(path)
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            raise SystemExit(f"FATAL: config {path} is not valid JSON: {e}. "
                             "Fix it (see config.example.json) and restart.")
        if not isinstance(data, dict):
            raise SystemExit(f"FATAL: config {path} must contain a JSON object.")
        unknown = sorted(set(data) - KNOWN_CONFIG_KEYS)
        if unknown:
            print(f"WARNING: unknown config keys ignored: {unknown}",
                  file=sys.stderr, flush=True)
        cfg.update({k: v for k, v in data.items() if k in KNOWN_CONFIG_KEYS})
    cfg["bot_token"] = os.environ.get("TELEGRAM_BOT_TOKEN") or cfg.get("bot_token") or ""
    return cfg


def validate_config(cfg):
    """Loud startup validation; exits with every problem listed."""
    errs = []
    tok = cfg.get("bot_token")
    if not isinstance(tok, str) or not _TOKEN_RE.fullmatch(tok or ""):
        errs.append("bot_token missing/placeholder/malformed: set a real token "
                    "via TELEGRAM_BOT_TOKEN env (preferred) or config bot_token, "
                    "format '<digits>:<30+ chars>'")
    for key in ("allowed_user_ids", "allowed_chat_ids"):
        v = cfg.get(key)
        if not isinstance(v, list) or any(
                not isinstance(x, int) or isinstance(x, bool) for x in v):
            errs.append(f"{key} must be a list of integer ids "
                        f"(numeric strings like \"123\" are rejected; use 123)")
    if isinstance(cfg.get("allowed_user_ids"), list) and not cfg["allowed_user_ids"]:
        errs.append("allowed_user_ids must be non-empty (your numeric Telegram user id)")
    for key in ("queue_dir", "thinking_text", "attachment_root"):
        if not isinstance(cfg.get(key), str) or not cfg[key].strip():
            errs.append(f"{key} must be a non-empty string")
    for key, lo in (("history_limit", 0), ("history_char_cap", 0),
                    ("max_download_mb", 1), ("max_upload_mb", 1)):
        v = cfg.get(key)
        if not isinstance(v, int) or isinstance(v, bool) or v < lo:
            errs.append(f"{key} must be an integer >= {lo}")
    for key in ("rich_rtl",):
        if not isinstance(cfg.get(key), bool):
            errs.append(f"{key} must be true or false")
    for key, lo, hi in (("max_workers",1,32),("lease_seconds",60,86400),
                        ("hook_interval_seconds",1,3600),
                        ("history_max_total_chars",0,10_000_000),
                        ("history_retention_days",0,3650),
                        ("media_retention_days",0,3650),
                        ("failed_retention_days",0,3650),
                        ("album_debounce_ms",0,60000),
                        ("album_max_items",1,50),
                        ("inline_answer_timeout_seconds",1,60)):
        v=cfg.get(key)
        if not isinstance(v,int) or isinstance(v,bool) or not (lo<=v<=hi):
            errs.append(f"{key} must be an integer {lo}-{hi}")
    if cfg.get("edited_message_mode") not in ("ignore","queue"):
        errs.append("edited_message_mode must be 'ignore' or 'queue'")
    if cfg.get("inline_mode") not in ("echo","queue","disabled"):
        errs.append("inline_mode must be 'echo', 'queue' or 'disabled'")
    for key in ("streaming_enabled","draft_can_stop","store_raw_updates"):
        if not isinstance(cfg.get(key), bool):
            errs.append(f"{key} must be true or false")
    bc = cfg.get("bot_commands")
    if not isinstance(bc, list) or any(
            not isinstance(c, dict)
            or not re.fullmatch(r"[a-z0-9_]{1,32}", str(c.get("command", "")))
            or not isinstance(c.get("description"), str)
            or not (1 <= len(c["description"]) <= 256) for c in bc):
        errs.append("bot_commands must be a list of {command: [a-z0-9_]{1,32}, "
                    "description: 1-256 chars}")
    if errs:
        raise SystemExit("FATAL: invalid bridge config:\n- " + "\n- ".join(errs))
    return cfg
CFG = load_config()
QUEUE = Path(CFG["queue_dir"]) if isinstance(CFG.get("queue_dir"), str) else Path("./queue")
if not QUEUE.is_absolute():
    QUEUE = BRIDGE / QUEUE
for d in ("requests", "replies", "claims", "outbound", "failed", "media", "drafts"):
    (QUEUE / d).mkdir(parents=True, exist_ok=True)
STATE = BRIDGE / "state.json"
HISTORY = BRIDGE / "history.jsonl"
THINKING = BRIDGE / "thinking.json"
ALLOW_USERS = set(CFG["allowed_user_ids"]) if isinstance(CFG.get("allowed_user_ids"), list) else set()
ALLOW_CHATS = set(CFG["allowed_chat_ids"]) if isinstance(CFG.get("allowed_chat_ids"), list) else set()
lock = threading.RLock()
thinking_lock = threading.RLock()
_log_lock = threading.Lock()
attempts = {}  # legacy in-memory mirror; authoritative state is in-file
_att = CFG.get("attachment_root") if isinstance(CFG.get("attachment_root"), str) else "outbox"
ATTACHMENT_ROOT = Path(_att).expanduser()
if not ATTACHMENT_ROOT.is_absolute():
    ATTACHMENT_ROOT = (BRIDGE / ATTACHMENT_ROOT)
ATTACHMENT_ROOT = ATTACHMENT_ROOT.resolve()
try:
    ATTACHMENT_ROOT.mkdir(parents=True, exist_ok=True)
except Exception:
    pass
TOKEN = CFG["bot_token"] if isinstance(CFG.get("bot_token"), str) else ""
LOG_PATH = BRIDGE / "daemon.log"
CANCELLED_PATH = BRIDGE / "cancelled.json"



def allowed_outbound_chats():
    """Chats the daemon may ever send to / act in: explicitly allowed chats
    and allowed users' private chats (chat_id == user_id).
    Empty allowed_chat_ids therefore means private chats only."""
    return set(ALLOW_CHATS) | set(ALLOW_USERS)


def chat_allowed(chat_id):
    return (isinstance(chat_id, int) and not isinstance(chat_id, bool)
            and chat_id in allowed_outbound_chats())


def scrub(text):
    """Remove the bot token (and secret-shaped strings) from any text that
    may be logged or stored in queue JSON."""
    t = str(text)
    if TOKEN:
        t = t.replace(TOKEN, "<redacted>").replace(f"bot{TOKEN}", "bot<redacted>")
    t = re.sub(r"bot\d{5,}:[\w-]{20,}", "bot<redacted>", t)
    t = re.sub(r"hsurr:[^\s\"']+", "<redacted>", t)
    t = re.sub(r"(?i)(authorization\s*[:=]\s*bearer\s+)\S+", r"\1<redacted>", t)
    t = re.sub(r"(?i)\b(token|api[_-]?key|password|passwd|secret)\b(\s*[:=]\s*|\s+)\S+",
               r"\1\2<redacted>", t)
    t = re.sub(r"(https?://)[^/@\s:]+:[^/@\s]+@", r"\1<redacted>@", t)
    return t


def log(msg):
    line = f"{datetime.now(timezone.utc).isoformat()} {scrub(msg)}".replace("\r", " ").replace("\n", " ")
    print(line, flush=True)
    # Daemon writes its own log (0600) however it was started.
    try:
        with _log_lock:
            fd = os.open(LOG_PATH, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(line + "\n")
            try:
                os.chmod(LOG_PATH, 0o600)
                if LOG_PATH.stat().st_size > 2 * 1024 * 1024:  # rotate tail
                    tail = LOG_PATH.read_bytes()[-512 * 1024:]
                    fd = os.open(LOG_PATH, os.O_WRONLY | os.O_TRUNC, 0o600)
                    with os.fdopen(fd, "wb") as f:
                        f.write(tail[tail.find(b"\n") + 1:])
            except Exception:
                pass
    except Exception:
        pass


_API_MAX_BYTES = 10 * 1024 * 1024


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused")


_OPENER = urllib.request.build_opener(_NoRedirect())



def api(method, payload=None, timeout=35, multipart=None):
    url = f"https://api.telegram.org/bot{TOKEN}/{method}"
    if multipart:
        data, ctype = multipart
        req = urllib.request.Request(url, data=data, headers={"Content-Type": ctype})
    else:
        data = json.dumps(payload or {}).encode()
        req = urllib.request.Request(url, data=data,
                                     headers={"Content-Type": "application/json"})
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            body = r.read(_API_MAX_BYTES + 1)
            if len(body) > _API_MAX_BYTES:
                return {"ok": False, "description": "telegram response too large"}
            return json.loads(body.decode())
    except urllib.error.HTTPError as e:
        try:
            body = e.read(_API_MAX_BYTES + 1)
            out = json.loads(body.decode())
            if isinstance(out, dict) and out.get("description"):
                out["description"] = scrub(out["description"])[:300]
            return out
        except Exception:
            return {"ok": False, "description": f"HTTP {e.code}",
                    "error_code": e.code}
    except Exception as e:
        return {"ok": False, "description": scrub(str(e))[:200]}


def atomic_write(path, obj):
    """Atomic JSON write, 0600 (queue/state may hold private content)."""
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
        f.flush(); os.fsync(f.fileno())
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def now_iso():
    return datetime.now(timezone.utc).isoformat()


def _utf16_len(text):
    """Telegram limits are UTF-16 code units, not Python characters."""
    return len(text.encode("utf-16-le")) // 2


def _split_utf16(text, limit):
    out, cur, n = [], "", 0
    for ch in text:
        w = 2 if ord(ch) > 0xFFFF else 1
        if cur and n + w > limit:
            out.append(cur); cur, n = "", 0
        cur += ch; n += w
    if cur or not out:
        out.append(cur)
    return out


def _chunk_text(text, limit=3900, rich=False):
    """Split on line boundaries so links/configs are never cut in half.
    Lengths are measured in UTF-16 units (Telegram's limit).

    Rich mode treats fenced code blocks and markdown tables as atomic
    blocks: a fence is never split, and an over-limit table splits only
    between rows with its header repeated in the next chunk."""
    if not rich:
        chunks, current = [], ""
        for line in text.splitlines():
            if _utf16_len(line) > limit:
                if current:
                    chunks.append(current); current = ""
                chunks.extend(_split_utf16(line, limit))
                continue
            candidate = f"{current}\n{line}" if current else line
            if _utf16_len(candidate) > limit and current:
                chunks.append(current); current = line
            else:
                current = candidate
        if current or not chunks:
            chunks.append(current)
        return chunks
    blocks, lines, i = [], text.splitlines(), 0
    while i < len(lines):
        line = lines[i]
        if line.strip().startswith("```"):
            block = [line]; i += 1
            while i < len(lines):
                block.append(lines[i]); i += 1
                if block[-1].strip().startswith("```"):
                    break
            blocks.append(block)
        elif line.lstrip().startswith("|"):
            block = []
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                block.append(lines[i]); i += 1
            blocks.append(block)
        else:
            blocks.append([line]); i += 1
    chunks, current = [], ""
    def flush():
        nonlocal current
        if current:
            chunks.append(current); current = ""
    for block in blocks:
        piece = "\n".join(block)
        if _utf16_len(piece) > limit and block[0].lstrip().startswith("|") \
                and len(block) > 2:
            header = "\n".join(block[:2])
            for row in block[2:]:
                candidate = f"{current}\n{row}" if current else f"{header}\n{row}"
                if _utf16_len(candidate) > limit and current not in ("", header):
                    flush(); current = f"{header}\n{row}"
                else:
                    current = candidate
            continue
        if _utf16_len(piece) > limit:  # oversized fence/line: last resort
            flush()
            chunks.extend(_split_utf16(piece, limit))
            continue
        candidate = f"{current}\n{piece}" if current else piece
        if _utf16_len(candidate) > limit and current:
            flush(); current = piece
        else:
            current = candidate
    flush()
    return chunks or [""]


_BUTTON_STYLES = {"primary", "success", "danger", "link"}


def _valid_button_url(url):
    if not isinstance(url, str):
        return False
    u = urllib.parse.urlparse(url)
    # https only (t.me links are https); no javascript:/data:/http: etc.
    return u.scheme == "https" and bool(u.netloc) and not any(
        c in url for c in ' \t\r\n<>"\'`')


def rich_buttons_markup(buttons):
    """In-text Rich buttons (<tg-button> rows) appended to Rich markdown.

    Markup follows the official Bot API Rich Message formatting schema:
    <tg-button type="url" url="...">, type="callback_data" data="...",
    type="copy_text" text="...". The "link" style is only valid for
    callback buttons. All attributes/text are HTML-escaped; style is an
    enum; urls https-only. Invalid buttons are skipped, never raw."""
    rows = []
    for row in buttons or []:
        if not isinstance(row, list):
            continue
        cells = []
        for b in row:
            if not isinstance(b, dict) or not isinstance(b.get("text"), str) \
                    or not b["text"]:
                continue
            style = b.get("style", "primary")
            if style not in _BUTTON_STYLES:
                style = "primary"
            text = html.escape(b["text"], quote=True)
            if b.get("url"):
                if not _valid_button_url(b["url"]):
                    continue
                if style == "link":
                    style = "primary"
                cells.append(f'<tg-button type="url" style="{style}" '
                             f'url="{html.escape(b["url"], quote=True)}">{text}</tg-button>')
            elif b.get("copy_text"):
                if not isinstance(b["copy_text"], str):
                    continue
                if style == "link":
                    style = "primary"
                cells.append(f'<tg-button type="copy_text" style="{style}" '
                             f'text="{html.escape(b["copy_text"], quote=True)}">{text}</tg-button>')
            else:
                data = b.get("callback_data", b["text"])
                if not isinstance(data, str) or not (1 <= len(data.encode()) <= 64):
                    continue
                cells.append(f'<tg-button type="callback_data" style="{style}" '
                             f'data="{html.escape(data, quote=True)}">{text}</tg-button>')
        if cells:
            rows.append("<tg-button-row>" + "".join(cells) + "</tg-button-row>")
    return "\n".join(rows)


def _strip_button_markup(text):
    """Plain fallback must not show raw <tg-button> markup."""
    text = re.sub(r"<tg-button(?=[\s>])[^>]*>(.*?)</tg-button>", r"\1", text, flags=re.S)
    return re.sub(r"</?tg-button-row>", "", text)


def _html_to_plain(markup):
    """Best-effort plain text from Rich HTML: block tags become line
    breaks, all other tags are dropped, entities are unescaped."""
    if not isinstance(markup, str):
        return ""
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", "", markup)
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</(p|div|h[1-6]|li|tr|blockquote|pre|details|"
                  r"tg-button-row|table|ul|ol)>", "\n", text)
    text = re.sub(r"(?i)</t[dh]>", " ", text)
    text = _strip_button_markup(text)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln).strip()


def _blocks_to_plain(value):
    """Best-effort plain text from Rich blocks: recursively collect the
    text-bearing fields (text/title/caption/expression/code) in order."""
    parts = []
    def walk(v):
        if isinstance(v, str):
            if v.strip():
                parts.append(v.strip())
        elif isinstance(v, list):
            for item in v:
                walk(item)
        elif isinstance(v, dict):
            for key in ("text", "title", "caption", "expression", "code",
                        "summary", "label"):
                if key in v:
                    walk(v[key])
            for key in ("blocks", "items", "rows", "cells", "children",
                        "buttons"):
                if key in v:
                    walk(v[key])
    walk(value)
    # De-duplicate consecutive repeats (nested text fields repeat content).
    out = []
    for p in parts:
        if not out or out[-1] != p:
            out.append(p)
    return "\n".join(out).strip()


def _safe_inline_keyboard(buttons):
    """Plain inline buttons: only text + (callback_data | https url).
    web_app/login_url/pay etc. are dropped, never passed raw."""
    rows = []
    for row in buttons or []:
        if not isinstance(row, list):
            continue
        cells = []
        for b in row:
            if not isinstance(b, dict) or not isinstance(b.get("text"), str) or not b["text"]:
                continue
            if b.get("url"):
                if _valid_button_url(b["url"]):
                    cells.append({"text": b["text"][:64], "url": b["url"]})
            elif isinstance(b.get("callback_data"), str) and 1 <= len(b["callback_data"].encode()) <= 64:
                cells.append({"text": b["text"][:64], "callback_data": b["callback_data"]})
        if cells:
            rows.append(cells[:8])
    return rows[:20]


def send_text(chat_id, text, thread=None, reply_to=None, rich=False, buttons=None,
              rich_buttons=None, progress=None, on_progress=None,
              rich_html=None, rich_blocks=None):
    """Send (chunked) text. progress={"chunks_sent": n} is mutated and
    on_progress() called after each chunk so retries resume mid-text
    instead of duplicating already-delivered chunks. Stops at the first
    failed chunk and returns that result (incl. 429 retry_after)."""
    if not isinstance(text, str):
        text = "" if text is None else str(text)
    if not text.strip() and not (rich_html or rich_blocks):
        text = "…"
    # Do not .strip(): leading/trailing code indentation is content.
    use_rich = bool((rich or rich_buttons or rich_html or rich_blocks) and not buttons)
    chunks = [text] if (rich_html or rich_blocks) else _chunk_text(text, rich=use_rich)
    if use_rich and rich_buttons:
        markup = rich_buttons_markup(rich_buttons)
        if markup:
            # Button block stays whole in the final chunk (or its own).
            if _utf16_len(chunks[-1]) + 2 + _utf16_len(markup) <= 3900:
                chunks[-1] = chunks[-1] + "\n\n" + markup
            else:
                chunks.append(markup)
    sent = 0
    if isinstance(progress, dict):
        sent = min(int(progress.get("chunks_sent") or 0), len(chunks))
    last = {"ok": True, "result": {}}
    for idx in range(sent, len(chunks)):
        chunk = chunks[idx]
        if use_rich:
            rich_payload = {"chat_id": chat_id,
                    **({"message_thread_id": thread} if thread else {}),
                    "rich_message": ({"html": rich_html, "is_rtl": bool(CFG.get("rich_rtl"))}
                                     if rich_html else
                                     {"blocks": rich_blocks, "is_rtl": bool(CFG.get("rich_rtl"))}
                                     if rich_blocks else
                                     {"markdown": chunk, "is_rtl": bool(CFG.get("rich_rtl"))})}
            if reply_to and idx == 0:
                rich_payload["reply_parameters"] = {"message_id": reply_to}
            r = api("sendRichMessage", rich_payload)
            if r.get("ok"):
                last = r
                if isinstance(progress, dict):
                    progress["chunks_sent"] = idx + 1
                    if on_progress: on_progress()
                continue
            # Plain fallback for this chunk only, markup stripped. For
            # rich_html/rich_blocks with no accompanying text, derive the
            # fallback from the HTML/blocks themselves; never send "…"
            # in place of real content -- fail so the caller can park it.
            if rich_html or rich_blocks:
                plain = text.strip() or (_html_to_plain(rich_html)
                                         if rich_html
                                         else _blocks_to_plain(rich_blocks))
                if not plain:
                    return {"ok": False,
                            "description": "rich send failed and no "
                            "plain-text fallback could be extracted: "
                            + str(r.get("description") or "")[:150]}
                chunk = _strip_button_markup(plain)
                # Fallback may exceed one message: send it chunked here
                # and count the whole thing as this chunk's delivery.
                last = {"ok": True, "result": {}}
                for piece_idx, piece in enumerate(_chunk_text(chunk)):
                    p = {"chat_id": chat_id, "text": piece,
                         "link_preview_options": {"is_disabled": True}}
                    if thread: p["message_thread_id"] = thread
                    if reply_to and idx == 0 and piece_idx == 0:
                        p["reply_parameters"] = {"message_id": reply_to}
                    last = api("sendMessage", p)
                    if not last.get("ok"):
                        return last
                if isinstance(progress, dict):
                    progress["chunks_sent"] = idx + 1
                    if on_progress: on_progress()
                continue
            chunk = _strip_button_markup(chunk)
        payload = {"chat_id": chat_id, "text": chunk,
                   "link_preview_options": {"is_disabled": True}}
        if thread: payload["message_thread_id"] = thread
        if reply_to and idx == 0:  # reply_parameters on first chunk only
            payload["reply_parameters"] = {"message_id": reply_to}
        if buttons and idx == len(chunks) - 1:
            safe = _safe_inline_keyboard(buttons)
            if safe:
                payload["reply_markup"] = {"inline_keyboard": safe}
        last = api("sendMessage", payload)
        if not last.get("ok") and reply_to and idx == 0:
            payload.pop("reply_parameters", None)
            last = api("sendMessage", payload)
        if not last.get("ok"):
            return last
        if isinstance(progress, dict):
            progress["chunks_sent"] = idx + 1
            if on_progress: on_progress()
    return last


_DENIED_BASENAMES = {"config.json", ".env", "history.jsonl", "state.json",
                     "thinking.json", "daemon.log", "cancelled.json",
                     "daemon.instance.lock", "heartbeat"}


def validate_attachment_path(file_path):
    """Return (resolved_path, None) or (None, error). Symlink-resolved path
    must stay under attachment_root; bridge state/config/queue files are
    hard-denied even if a user points attachment_root at the bridge dir."""
    if not isinstance(file_path, str) or not file_path:
        return None, "attachment file_path missing"
    try:
        p = Path(file_path).expanduser().resolve()
        root = ATTACHMENT_ROOT.resolve()
        p.relative_to(root)
    except Exception:
        return None, "attachment outside attachment_root blocked"
    if p.name in _DENIED_BASENAMES or p.name.startswith(".env") \
            or p.suffix == ".log" or "queue" in p.parts:
        return None, "attachment is a protected bridge file; blocked"
    if not p.is_file():
        return None, "file not found"
    try:
        if p.stat().st_size > CFG["max_upload_mb"] * 1024 * 1024:
            return None, "file over upload limit"
    except Exception as e:
        return None, scrub(str(e))[:150]
    return p, None


def _truncate_caption(caption, limit=1024):
    if not caption or len(caption) <= limit:
        return caption
    cut = caption[:limit]
    cut = re.sub(r"&[#A-Za-z0-9]*$", "", cut)  # partial HTML entity
    return cut.rstrip()


def send_file(chat_id, kind, file_path, caption=None, thread=None, caption_parse_mode=None):
    p, err = validate_attachment_path(file_path)
    if err:
        return {"ok": False, "description": err}
    # Open first, then size from the fd; stream at most that many bytes so
    # a growing/swapped file cannot break Content-Length or the cap.
    try:
        fh = open(p, "rb")
        size = os.fstat(fh.fileno()).st_size
    except Exception as e:
        return {"ok": False, "description": scrub(str(e))[:150]}
    if size > CFG["max_upload_mb"] * 1024 * 1024:  # size recheck
        fh.close()
        return {"ok": False, "description": "file over upload limit"}
    method = {"photo": "sendPhoto", "video": "sendVideo", "voice": "sendVoice",
              "audio": "sendAudio", "animation": "sendAnimation",
              "sticker": "sendSticker", "video_note": "sendVideoNote"}.get(kind, "sendDocument")
    field = {"photo": "photo", "video": "video", "voice": "voice",
             "audio": "audio", "animation": "animation",
             "sticker": "sticker", "video_note": "video_note"}.get(kind, "document")
    boundary = uuid.uuid4().hex
    safe_name = re.sub(r'[^\w.\- ]', "_", p.name).strip() or "file"
    parts = []
    def add(name, value):
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; "
                     f'name="{name}"\r\n\r\n{value}\r\n'.encode())
    add("chat_id", str(chat_id))
    if thread: add("message_thread_id", str(thread))
    caption = _truncate_caption(caption) if isinstance(caption, str) else None
    if caption: add("caption", caption)
    if caption and caption_parse_mode: add("parse_mode", caption_parse_mode)
    parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field}\"; "
                 f'filename="{safe_name}"\r\nContent-Type: application/octet-stream\r\n\r\n'.encode())
    prefix = b"".join(parts); suffix = f"\r\n--{boundary}--\r\n".encode()
    class Stream:
        def __init__(self):
            self.f = fh; self.stage = 0; self.remaining = size
            self._buf = b""
        def __len__(self): return len(prefix) + size + len(suffix)
        def read(self, n=-1):
            if n is None or n < 0:
                n = 65536
            while len(self._buf) < n and self.stage < 3:
                if self.stage == 0:
                    self._buf += prefix; self.stage = 1
                elif self.stage == 1:
                    if self.remaining <= 0:
                        self.f.close(); self.stage = 2; continue
                    chunk = self.f.read(min(65536, self.remaining))
                    if not chunk:
                        self.f.close(); self.stage = 2; continue
                    self.remaining -= len(chunk); self._buf += chunk
                else:
                    self._buf += suffix; self.stage = 3
            out, self._buf = self._buf[:n], self._buf[n:]
            return out
        def close(self):
            try: self.f.close()
            except Exception: pass
    stream = Stream()
    try:
        return api(method, timeout=300,
                   multipart=(stream, f"multipart/form-data; boundary={boundary}"))
    finally:
        stream.close()  # no fd leak when api() fails before consuming


ACTION_TYPES = {"photo","video","voice","audio","document","animation",
                "sticker","video_note","text","location","venue","contact",
                "poll","dice","reaction","edit","edit_caption","delete",
                "copy","forward","pin","unpin","chat_action","rich_draft","message_draft","media_group"}


def _req(act, field):
    v = act.get(field)
    if v is None or v == "":
        raise ValueError(f"action {act.get('type')!r} missing required field {field!r}")
    return v


def _req_int(act, field):
    v = _req(act, field)
    if not isinstance(v, int) or isinstance(v, bool):
        raise ValueError(f"action {act.get('type')!r} field {field!r} must be an integer")
    return v


def _req_num(act, field):
    v = _req(act, field)
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        raise ValueError(f"action {act.get('type')!r} field {field!r} must be a number")
    return v


def do_action(chat_id, thread, req, act):
    """All Telegram output types worker can request via reply/outbound actions.
    Missing/invalid fields raise ValueError (caught per-file by the delivery
    loop); a target chat outside the allowlist is refused, never sent."""
    if not isinstance(act, dict):
        raise ValueError("action must be an object")
    t = act.get("type")
    if t not in ACTION_TYPES:
        raise ValueError(f"unknown action {t!r}")
    target = act.get("chat_id") if act.get("chat_id") is not None else chat_id
    if not chat_allowed(target):
        return {"ok": False, "description": f"chat {target} not in outbound allowlist; blocked"}
    base = {"chat_id": target}
    if thread and t not in ("reaction", "edit", "delete", "pin", "unpin"):
        base["message_thread_id"] = thread
    if t in ("photo","video","voice","audio","document","animation","sticker","video_note"):
        if act.get("file_id"):
            m = {"photo":"sendPhoto","video":"sendVideo","voice":"sendVoice","audio":"sendAudio",
                 "document":"sendDocument","animation":"sendAnimation","sticker":"sendSticker",
                 "video_note":"sendVideoNote"}[t]
            payload = {**base, t: act["file_id"]}
            if act.get("caption"):
                payload["caption"] = _truncate_caption(str(act["caption"]))
            return api(m, payload)
        return send_file(base["chat_id"], t, _req(act, "file_path") if not act.get("path") else act["path"],
                         act.get("caption"), thread, act.get("caption_parse_mode"))
    if t == "text":
        if not isinstance(act.get("text", ""), str):
            raise ValueError("text action 'text' must be a string")
        return send_text(base["chat_id"], act.get("text",""), thread,
                         act.get("reply_to"), rich=bool(act.get("rich")),
                         buttons=act.get("buttons"),
                         rich_buttons=act.get("rich_buttons"),
                         rich_html=act.get("rich_html"),
                         rich_blocks=act.get("rich_blocks"))
    if t == "location":
        return api("sendLocation", {**base, "latitude": _req_num(act, "latitude"),
                                    "longitude": _req_num(act, "longitude")})
    if t == "venue":
        return api("sendVenue", {**base, "latitude": _req_num(act, "latitude"),
                                 "longitude": _req_num(act, "longitude"),
                                 "title": str(_req(act, "title")),
                                 "address": str(_req(act, "address"))})
    if t == "contact":
        return api("sendContact", {**base, "phone_number": str(_req(act, "phone_number")),
                                   "first_name": str(_req(act, "first_name")),
                                   **({"last_name": act["last_name"]} if act.get("last_name") else {})})
    if t == "poll":
        opts = _req(act, "options")
        if not isinstance(opts, list) or not (2 <= len(opts) <= 12):
            raise ValueError("poll 'options' must be a list of 2-12 options")
        return api("sendPoll", {**base, "question": str(_req(act, "question")),
                                "options": opts,
                                "is_anonymous": bool(act.get("is_anonymous", False)),
                                "allows_multiple_answers": bool(act.get("allows_multiple_answers", False))})
    if t == "dice":
        return api("sendDice", {**base, "emoji": act.get("emoji", "🎲")})
    if t == "reaction":
        mid = act.get("message_id") or (req or {}).get("message_id")
        if not isinstance(mid, int):
            raise ValueError("reaction needs an integer message_id")
        return api("setMessageReaction", {"chat_id": base["chat_id"], "message_id": mid,
                   "reaction": [{"type": "emoji", "emoji": act.get("emoji","👍")}]})
    if t == "edit":
        if act.get("rich_html") or act.get("rich_blocks") or act.get("rich"):
            rm = ({"html": act["rich_html"]} if act.get("rich_html") else
                  {"blocks": act["rich_blocks"]} if act.get("rich_blocks") else
                  {"markdown": str(_req(act, "text"))})
            rm["is_rtl"] = bool(CFG.get("rich_rtl"))
            return api("editMessageText", {"chat_id": base["chat_id"],
                       "message_id": _req_int(act, "message_id"), "rich_message": rm})
        payload = {"chat_id": base["chat_id"], "message_id": _req_int(act, "message_id"),
                   "text": str(_req(act, "text"))}
        if act.get("parse_mode") in ("HTML", "MarkdownV2", "Markdown"):
            payload["parse_mode"] = act["parse_mode"]
        return api("editMessageText", payload)
    if t == "edit_caption":
        return api("editMessageCaption", {"chat_id": base["chat_id"],
                   "message_id": _req_int(act, "message_id"),
                   "caption": _truncate_caption(str(act.get("caption",""))),
                   **({"caption_entities": act["caption_entities"]} if act.get("caption_entities") else {})})
    if t in ("copy", "forward"):
        from_chat = act.get("from_chat_id") if act.get("from_chat_id") is not None else chat_id
        if not chat_allowed(from_chat):
            return {"ok": False, "description": f"from_chat {from_chat} not in outbound allowlist; blocked"}
        method = "copyMessage" if t == "copy" else "forwardMessage"
        return api(method, {**base, "from_chat_id": from_chat,
                            "message_id": _req_int(act, "message_id")})
    if t == "delete":
        return api("deleteMessage", {"chat_id": base["chat_id"],
                                     "message_id": _req_int(act, "message_id")})
    if t == "pin":
        return api("pinChatMessage", {"chat_id": base["chat_id"],
                                      "message_id": _req_int(act, "message_id")})
    if t == "unpin":
        return api("unpinChatMessage", {"chat_id": base["chat_id"],
                                        "message_id": act.get("message_id")})
    if t in ("rich_draft", "message_draft"):
        rid = (req or {}).get("id") or str(uuid.uuid4())
        return send_rich_draft(base["chat_id"], thread, rid,
                               str(act.get("text", "")), rich_html=act.get("rich_html"),
                               rich_blocks=act.get("rich_blocks"))
    if t == "media_group":
        items = act.get("items") or act.get("attachments") or []
        if not isinstance(items, list) or not (2 <= len(items) <= 10):
            raise ValueError("media_group needs 2-10 items")
        media = []
        for it in items:
            if not isinstance(it, dict) or not it.get("file_id"):
                raise ValueError("media_group items need file_id (upload via attachments first for local files)")
            media.append({"type": it.get("type", "photo"), "media": it["file_id"],
                          **({"caption": _truncate_caption(str(it["caption"]))} if it.get("caption") else {})})
        return api("sendMediaGroup", {**base, "media": media})
    if t == "chat_action":
        return api("sendChatAction", {**base, "action": act.get("action","typing")})
    raise ValueError(f"unknown action {t!r}")  # unreachable; ACTION_TYPES gate


DRAFTS_PATH = BRIDGE / "drafts.json"
_DRAFT_MAX_AGE = 3600  # draft previews live ~30s; mappings older than
                       # an hour are stale state, never live generations


def _draft_id_for(rid):
    try:
        return int(str(rid).replace("-", "")[:8], 16) or 1
    except Exception:
        return 1


def _draft_key(chat_id, draft_id):
    """Composite key: draft ids are only unique per chat, and the id is
    derived from a UUID prefix, so collisions across chats are possible."""
    return f"{chat_id}:{draft_id}"


def _load_drafts():
    m = load_json(DRAFTS_PATH, {})
    return m if isinstance(m, dict) else {}


def _draft_entry_rid(entry):
    if isinstance(entry, dict):
        return entry.get("rid")
    return entry  # legacy format: bare rid string


def register_draft(chat_id, draft_id, rid):
    with lock:
        m = _load_drafts()
        m[_draft_key(chat_id, draft_id)] = {
            "chat_id": chat_id, "draft_id": draft_id, "rid": rid,
            "ts": int(time.time())}
        atomic_write(DRAFTS_PATH, m)


def clear_draft_for_request(rid):
    """Remove every draft mapping for a request (completion, cancel,
    failure). Safe to call when no mapping exists."""
    if not rid:
        return
    with lock:
        m = _load_drafts()
        kept = {k: v for k, v in m.items()
                if _draft_entry_rid(v) != rid}
        if len(kept) != len(m):
            atomic_write(DRAFTS_PATH, kept)


def cleanup_drafts(max_age=_DRAFT_MAX_AGE):
    """Drop expired draft mappings so drafts.json cannot grow forever."""
    now = time.time()
    with lock:
        m = _load_drafts()
        kept = {}
        for k, v in m.items():
            ts = v.get("ts") if isinstance(v, dict) else None
            if isinstance(ts, (int, float)) and now - ts > max_age:
                continue
            kept[k] = v
        if len(kept) != len(m):
            atomic_write(DRAFTS_PATH, kept)
        return len(m) - len(kept)


def send_rich_draft(chat_id, thread, rid, text, rich_html=None, rich_blocks=None):
    """sendRichMessageDraft: private chats only, ephemeral 30s preview.
    Final answer must still be sent with sendRichMessage. can_stop shows
    Telegram's native Stop button -> stopped_message_generation update."""
    if not CFG.get("streaming_enabled", True):
        return {"ok": False, "description": "streaming disabled in config"}
    if not chat_allowed(chat_id) or chat_id not in ALLOW_USERS:
        return {"ok": False, "description": "rich drafts are private-chat only and chat not allowlisted"}
    if is_cancelled(rid):
        return {"ok": False, "description": "cancelled"}
    draft_id = _draft_id_for(rid)
    rm = ({"html": rich_html} if rich_html else
          {"blocks": rich_blocks} if rich_blocks else
          {"markdown": (text or "…")[:30000]})
    rm["is_rtl"] = bool(CFG.get("rich_rtl"))
    payload = {"chat_id": chat_id, "draft_id": draft_id, "rich_message": rm,
               "can_stop": bool(CFG.get("draft_can_stop", True))}
    if thread:
        payload["message_thread_id"] = thread
    r = api("sendRichMessageDraft", payload, timeout=20)
    if r.get("ok"):
        register_draft(chat_id, draft_id, rid)
    return r


def handle_stopped_generation(obj):
    """User pressed Stop on a draft: tombstone the request so no late
    reply/draft is ever delivered."""
    chat = obj.get("chat") or {}
    if not chat_allowed(chat.get("id")):
        return False
    draft_id = obj.get("draft_id")
    with lock:
        m = _load_drafts()
        entry = m.pop(_draft_key(chat.get("id"), draft_id), None)
        if entry is None:
            entry = m.pop(str(draft_id), None)  # legacy pre-composite key
        rid = _draft_entry_rid(entry)
        atomic_write(DRAFTS_PATH, m)
    if not rid:
        log(f"stopped generation for unknown draft {draft_id}")
        return False
    add_cancelled([rid])
    for sub, name in (("requests", f"{rid}.json"), ("replies", f"{rid}.json"),
                      ("claims", f"{rid}.claim"), ("drafts", f"{rid}.json")):
        (QUEUE / sub / name).unlink(missing_ok=True)
    clear_thinking(rid)
    log(f"generation stopped by user; cancelled {rid}")
    return True


def deliver_draft(path):
    rid = path.stem
    data = load_json(path, None)
    path.unlink(missing_ok=True)  # drafts are ephemeral; never retry-loop
    if is_cancelled(rid) or not isinstance(data, dict):
        return False
    req = load_json(QUEUE / "requests" / f"{rid}.json", {})
    chat_id = data.get("chat_id") or (req.get("chat_id") if isinstance(req, dict) else None)
    thread = data.get("message_thread_id", req.get("message_thread_id") if isinstance(req, dict) else None)
    r = send_rich_draft(chat_id, thread, rid, str(data.get("text", "")),
                        rich_html=data.get("rich_html"), rich_blocks=data.get("rich_blocks"))
    if not r.get("ok"):
        log(f"draft failed {rid}: {scrub(str(r.get('description')))[:160]}")
    return bool(r.get("ok"))


def thinking_map():
    m = load_json(THINKING, {})
    return m if isinstance(m, dict) else {}


def set_thinking(rid, chat_id, msg_id, thread=None):
    with thinking_lock, lock:
        m = thinking_map(); m[rid] = {"chat_id": chat_id, "message_id": msg_id,
                                      "thread": thread}
        atomic_write(THINKING, m)

def send_thinking(rid, chat_id, thread=None):
    # One shared Thinking... per chat+thread; the whole check-send-record
    # sequence holds thinking_lock so concurrent requests cannot double-post.
    with thinking_lock:
        for info in thinking_map().values():
            if info.get("chat_id") == chat_id and info.get("thread") == thread:
                set_thinking(rid, chat_id, info["message_id"], thread)
                return
        r = send_text(chat_id, CFG["thinking_text"], thread)
        if r and r.get("ok"):
            set_thinking(rid, chat_id, r["result"]["message_id"], thread)


def clear_thinking(rid):
    with thinking_lock, lock:
        m = thinking_map(); info = m.pop(rid, None)
        shared = info and any(v.get("message_id") == info.get("message_id")
                              and v.get("chat_id") == info.get("chat_id")
                              for v in m.values())
        atomic_write(THINKING, m)
    if info and not shared:
        api("deleteMessage", {"chat_id": info["chat_id"],
                              "message_id": info["message_id"]}, timeout=15)


_HISTORY_MAX_LINES = 5000


def history_tail(n=None, chat_id=None, thread=None):
    """Exact chat AND thread matching: thread=None returns only
    no-topic history (topic entries never leak into the main
    conversation, and vice versa). chat_id=None (chat-less update)
    means NO history. history_limit 0 means NO history."""
    if n is None:
        n = CFG.get("history_limit", 4)
    if not isinstance(n, int) or n <= 0 or chat_id is None:
        return []
    try:
        out = []
        for x in HISTORY.read_text(encoding="utf-8").splitlines():
            if not x.strip(): continue
            try:
                e = json.loads(x)
            except Exception:
                continue
            if e.get("chat_id") != chat_id: continue
            if e.get("thread") != thread: continue
            out.append({"role": e.get("role"), "text": e.get("text")})
        return out[-n:]
    except Exception:
        return []


def history_add(role, text, chat_id=None, thread=None):
    try:
        cap = CFG.get("history_char_cap", 600)
        line = json.dumps({"ts": int(time.time()), "role": role,
                           "text": scrub((text or "")[:cap] if isinstance(cap, int) and cap >= 0 else ""),
                           "chat_id": chat_id, "thread": thread},
                          ensure_ascii=False) + "\n"
        fd = os.open(HISTORY, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as f:
            f.write(line)
        os.chmod(HISTORY, 0o600)
        # Cap/rotate: keep the newest lines once the file grows large.
        if HISTORY.stat().st_size > 1024 * 1024:
            lines = HISTORY.read_text(encoding="utf-8", errors="replace").splitlines()
            if len(lines) > _HISTORY_MAX_LINES:
                fd = os.open(HISTORY, os.O_WRONLY | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write("\n".join(lines[-(_HISTORY_MAX_LINES // 2):]) + "\n")
    except Exception:
        pass


def cleanup_history():
    """Apply retention days + total-char cap to history.jsonl atomically."""
    try:
        if not HISTORY.exists():
            return 0
        cutoff = time.time() - int(CFG.get("history_retention_days", 30)) * 86400
        keep = []
        for x in HISTORY.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                e = json.loads(x)
            except Exception:
                continue
            if CFG.get("history_retention_days", 30) and isinstance(e.get("ts"), (int, float)) and e["ts"] < cutoff:
                continue
            keep.append(x)
        cap = int(CFG.get("history_max_total_chars", 20000) or 0)
        if cap:
            total = 0; trimmed = []
            for x in reversed(keep):
                total += len(x) + 1
                if total > cap and trimmed:
                    break
                trimmed.append(x)
            keep = list(reversed(trimmed))
        tmp = HISTORY.with_name(f".history.{uuid.uuid4().hex[:8]}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write("\n".join(keep) + ("\n" if keep else ""))
            f.flush(); os.fsync(f.fileno())
        os.replace(tmp, HISTORY)
        return len(keep)
    except Exception:
        return 0


_MEDIA_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".mp4", ".mov",
               ".webm", ".mp3", ".m4a", ".ogg", ".oga", ".opus", ".wav",
               ".pdf", ".txt", ".zip", ".tgs", ".bin"}
_media_sem = threading.BoundedSemaphore(3)


def download_media(msg, rid):
    """Download first attachment to queue/media; return info or None.
    Bytes are capped while streaming (declared file_size is not trusted),
    partials are deleted, extension is allowlisted, errors are scrubbed
    (the download URL contains the bot token)."""
    kinds = ("photo", "document", "voice", "audio", "video", "animation",
             "sticker", "video_note")
    cap = CFG["max_download_mb"] * 1024 * 1024
    for kind in kinds:
        obj = msg.get(kind)
        if not obj:
            continue
        if kind == "photo":
            obj = obj[-1] if isinstance(obj, list) and obj else {}
        if not isinstance(obj, dict):
            return {"kind": kind, "error": "malformed media object"}
        fid = obj.get("file_id")
        size = obj.get("file_size") if isinstance(obj.get("file_size"), int) else 0
        if not fid or size > cap:
            return {"kind": kind, "file_id": fid, "too_big": bool(size > cap)}
        r = api("getFile", {"file_id": fid}, timeout=20)
        if not r.get("ok"):
            return {"kind": kind, "file_id": fid,
                    "error": scrub(r.get("description") or "getFile failed")[:150]}
        fp = (r.get("result") or {}).get("file_path") or ""
        if not isinstance(fp, str) or fp.startswith("/") or "\\" in fp or ".." in fp.split("/") \
                or any(c in fp for c in "?#"):
            return {"kind": kind, "file_id": fid, "error": "unsafe file_path from Telegram"}
        fp = "/".join(urllib.parse.quote(seg, safe="") for seg in fp.split("/"))
        ext = Path(fp).suffix.lower()
        if ext not in _MEDIA_EXTS:
            ext = ".bin"
        dest = QUEUE / "media" / f"{rid}{ext}"
        url = f"https://api.telegram.org/file/bot{TOKEN}/{fp}"
        total = 0
        try:
            with _OPENER.open(url, timeout=60) as resp:
                fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "wb") as f:
                    while True:
                        chunk = resp.read(65536)
                        if not chunk: break
                        total += len(chunk)
                        if total > cap:
                            raise ValueError("media exceeds download cap")
                        f.write(chunk)
            return {"kind": kind, "file_id": fid, "path": str(dest)}
        except Exception as e:
            dest.unlink(missing_ok=True)  # never keep partials
            return {"kind": kind, "file_id": fid, "error": scrub(str(e))[:150]}
    return None


def cleanup_media(ttl_days=7):
    """Prune downloaded media older than ttl_days. ttl_days <= 0 DISABLES
    time-based pruning entirely (it must never mean "delete everything
    older than now")."""
    if not isinstance(ttl_days, (int, float)) or ttl_days <= 0:
        return 0
    cutoff = time.time() - ttl_days * 86400
    removed = 0
    try:
        for f in (QUEUE / "media").glob("*"):
            try:
                if f.is_file() and f.stat().st_mtime < cutoff:
                    f.unlink(missing_ok=True)
                    removed += 1
            except Exception:
                pass
    except Exception:
        pass
    return removed


def cleanup_failed(ttl_days=7):
    """Prune parked failed/ files older than ttl_days. ttl_days <= 0
    DISABLES time-based pruning entirely."""
    if not isinstance(ttl_days, (int, float)) or ttl_days <= 0:
        return 0
    cutoff = time.time() - ttl_days * 86400
    removed = 0
    try:
        for f in (QUEUE / "failed").glob("*.json"):
            try:
                if f.stat().st_mtime < cutoff:
                    f.unlink(missing_ok=True)
                    removed += 1
            except Exception:
                pass
    except Exception:
        pass
    return removed


# --- /cancel tombstones: persisted so in-flight workers/media threads
# cannot resurrect cancelled work after a restart. ---------------------
def _load_cancelled():
    m = load_json(CANCELLED_PATH, {})
    return m if isinstance(m, dict) else {}


def is_cancelled(rid):
    with lock:
        return rid in _load_cancelled()


def add_cancelled(rids):
    rids = [r for r in rids if r]
    if not rids:
        return
    with lock:
        m = _load_cancelled()
        now = int(time.time())
        for r in rids:
            m[r] = now
        if len(m) > 500:  # capped: keep newest 500
            m = dict(sorted(m.items(), key=lambda kv: kv[1])[-500:])
        atomic_write(CANCELLED_PATH, m)




def cancel_all(chat_id, thread=None):
    """Hard stop for a chat (or one thread): tombstone request ids, remove
    requests/replies/claims AND outbound files for the chat."""
    n, ids = 0, []
    def matches(data):
        return (isinstance(data, dict) and data.get("chat_id") == chat_id
                and (thread is None or data.get("message_thread_id") == thread))
    for req in list((QUEUE / "requests").glob("*.json")):
        if matches(load_json(req, {})):
            ids.append(req.stem)
            req.unlink(missing_ok=True)
            (QUEUE / "replies" / f"{req.stem}.json").unlink(missing_ok=True)
            (QUEUE / "claims" / f"{req.stem}.claim").unlink(missing_ok=True)
            clear_thinking(req.stem)
            n += 1
    for rep in list((QUEUE / "replies").glob("*.json")):  # orphan replies
        if matches(load_json(rep, {})):
            ids.append(rep.stem)
            rep.unlink(missing_ok=True)
            (QUEUE / "claims" / f"{rep.stem}.claim").unlink(missing_ok=True)
            clear_thinking(rep.stem)
    for out in list((QUEUE / "outbound").glob("*.json")):
        if matches(load_json(out, {})):
            ids.append(out.stem)
            out.unlink(missing_ok=True)
            n += 1
    add_cancelled(ids)
    for rid in ids:
        clear_draft_for_request(rid)
    with _albums_lock:
        for key in [k for k, v in _albums.items() if v["rid"] in ids]:
            if _albums[key].get("timer"):
                _albums[key]["timer"].cancel()
            _albums.pop(key, None)
    return n


_STRINGS = {
    "start": "Hi \U0001f44b Bridge is connected, send a message.",
    "cancelled": "Cancelled \u2705 ({n} requests)",
    "queue_empty": "Queue is empty \u2705",
    "status": "Bridge healthy \u2705 queue: {q}",
    "rich_hint": "Send text after /rich, or reply to a message with /rich.",
}


def _t(key, **kw):
    return _STRINGS[key].format(**kw)


BOT_COMMANDS = CFG["bot_commands"] if isinstance(CFG.get("bot_commands"), list) else []


def register_commands():
    commands = list(BOT_COMMANDS)
    results = []
    for scope in (None, {"type": "all_private_chats"}):
        payload = {"commands": commands}
        if scope:
            payload["scope"] = scope
        results.append(api("setMyCommands", payload, timeout=20))
    # setMyCommands overwrites the whole menu: always register the full
    # configured list, never a subset.
    menu_ok = True
    for uid in ALLOW_USERS:
        menu = api("setChatMenuButton",
                   {"chat_id": uid, "menu_button": {"type": "commands"}},
                   timeout=20)
        menu_ok = menu_ok and bool(menu.get("ok"))
    ok = all(r.get("ok") for r in results) and menu_ok
    log(f"registered bot commands {[c.get('command') for c in commands]} "
        f"ok={ok}")
    return results[-1]


def status_text():
    def count(d, pat="*.json"):
        try: return len(list((QUEUE / d).glob(pat)))
        except Exception: return 0
    hb = None
    try: hb = int((BRIDGE / "heartbeat").read_text().strip())
    except Exception: pass
    age = max(0, int(time.time()) - hb) if hb else None
    claims = count("claims", "*.claim")
    return ("Bridge status\n"
            f"daemon heartbeat: {'%ss ago' % age if age is not None else 'unknown'}\n"
            f"queued requests: {count('requests')}\n"
            f"active claims/workers: {claims}/{CFG.get('max_workers', 2)}\n"
            f"replies pending: {count('replies')}\n"
            f"outbound pending: {count('outbound')}\n"
            f"failed: {count('failed')}\n"
            f"lease: {CFG.get('lease_seconds', 300)}s, hook: {CFG.get('hook_interval_seconds', 5)}s")


RICH_FORMAT_INSTRUCTION = (
    "This is a /rich request: rewrite only the formatting and structure of "
    "the source text into the best Telegram Rich form for its own content; "
    "do not use a ready-made or cached template. Choose the structure from "
    "the text itself: a fitting heading, a short blockquote summary only if "
    "it suits the text, sections, a table for structured/key-value/comparison "
    "data, lists for items, code blocks for commands and code, details or a "
    "footnote only when genuinely useful, and sparing bold/underline/spoiler. "
    "Preserve every fact, number, link, code and meaning exactly; add no new "
    "facts and do not explain the formatting. Keep the source language and "
    "direction. Output only the final Rich text, writing the reply file "
    "exactly as {\"text\": \"...\", \"rich\": true}."
)


def _rich_message_text(value):
    """Extract markdown/text from a Telegram rich_message payload."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("markdown", "text", "html"):
            if isinstance(value.get(key), str) and value[key].strip():
                return value[key]
        parts = [_rich_message_text(v) for v in value.values()]
        return "\n".join(p for p in parts if p.strip())
    if isinstance(value, list):
        return "\n".join(p for p in (_rich_message_text(v) for v in value) if p.strip())
    return ""


def _rich_source(msg, text, cap=12000):
    """Inline source after /rich, else the replied message's full text."""
    src = text.split(None, 1)[1].strip() if len(text.split(None, 1)) > 1 else ""
    if not src and msg.get("reply_to_message"):
        rm = msg["reply_to_message"]
        src = (rm.get("text") or rm.get("caption") or
               _rich_message_text(rm.get("rich_message")) or "").strip()
    truncated = len(src) > cap
    return (src[:cap] if truncated else src), truncated


def handle_message(msg):
    chat = msg.get("chat") or {}
    sender = msg.get("from") or {}
    chat_id, user_id = chat.get("id"), sender.get("id")
    # Allowlist: allowed user, and private chat with that user OR an
    # explicitly allowed chat. Empty allowed_chat_ids = private only,
    # never "any group the bot happens to be in".
    if user_id not in ALLOW_USERS:
        return
    if chat_id != user_id and chat_id not in ALLOW_CHATS:
        return
    thread = msg.get("message_thread_id")
    text = (msg.get("text") or msg.get("caption") or "").strip()
    cmd = text.split()[0].split("@")[0].lower() if text.startswith("/") else ""
    has_media = any(k in msg for k in ("photo", "document", "voice", "audio",
                                       "video", "animation", "sticker",
                                       "video_note"))
    if cmd == "/cancel":
        n = cancel_all(chat_id, thread)
        send_text(chat_id, _t("cancelled", n=n) if n else _t("queue_empty"),
                  thread, msg.get("message_id"))
        return
    if cmd == "/start":
        send_text(chat_id, _t("start"), thread)
        return
    if cmd == "/help":
        lines = ["Hi \U0001f44b",
                 "Send a message, photo, voice, music, video or file.",
                 "/status bridge status",
                 "/cancel cancel the queue",
                 "/rich reformat text as Rich (text after it, or reply)"]
        send_text(chat_id, chr(10).join(lines), thread)
        return
    if cmd == "/status":
        send_text(chat_id, status_text(), thread)
        return
    if cmd == "/rich":
        # Actually rich-format from the content itself,
        # chosen per text by the worker. No cached/ready templates, no
        # cache files, no background work: one normal queue request,
        # only when the command is tapped.
        src, truncated = _rich_source(msg, text)
        if not src:
            send_text(chat_id, _t("rich_hint"), thread, msg.get("message_id"))
            return
        rid = str(uuid.uuid4())
        note = ("\n\n[Note: the source text was truncated to 12000 characters.]"
                if truncated else "")
        req_text = ("Rewrite this text in formatting and structure only, in the "
                    "best Telegram Rich form:\n\n--- source text ---\n" + src + note +
                    "\n--- end of source text ---")
        _queue_request(msg, rid, None, extra_instruction=RICH_FORMAT_INSTRUCTION,
                       text_override=req_text, kind="rich_format",
                       extra_fields={"rich_format": True,
                                     "source_truncated": truncated})
        return
    if has_media and msg.get("media_group_id"):
        handle_album_message(msg)
        return
    rid = str(uuid.uuid4())
    if has_media:
        # Durable placeholder FIRST (offset is acked only after this write),
        # then a bounded download thread updates the same request file.
        # media_pending tells the worker/hook the download is still running.
        if _queue_request(msg, rid, {"kind": "pending", "downloading": True},
                          extra_fields={"media_pending": True}):
            threading.Thread(target=_queue_with_media, args=(msg, rid),
                             daemon=True).start()
        return
    _queue_request(msg, rid, None)


_albums = {}
_albums_lock = threading.Lock()


def _album_summary(msg):
    kinds = [k for k in ("photo","video","voice","audio","document","animation",
             "sticker","video_note") if k in msg]
    return {"message_id": msg.get("message_id"), "caption": msg.get("caption") or "",
            "input_kinds": kinds, "media_group_id": msg.get("media_group_id")}


def _flush_album(key):
    with _albums_lock:
        alb = _albums.pop(key, None)
    if not alb:
        return
    rid, msgs = alb["rid"], alb["msgs"]
    if is_cancelled(rid):
        return
    items = []
    with _media_sem:
        for i, m in enumerate(msgs):
            try:
                items.append(download_media(m, f"{rid}-{i}"))
            except Exception as e:
                items.append({"kind": "media", "error": scrub(str(e))[:150]})
    path = QUEUE / "requests" / f"{rid}.json"
    with lock:
        if is_cancelled(rid) or not path.exists():
            return
        req = load_json(path, None)
        if not isinstance(req, dict):
            return
        req["media_items"] = items
        req["media"] = items[0] if items else None
        req["media_pending"] = False
        captions = [m.get("caption") for m in msgs if m.get("caption")]
        if captions and not req.get("text"):
            req["text"] = "\n".join(captions)
        atomic_write(path, req)
    log(f"album ready {rid} items={len(items)}")


def handle_album_message(msg):
    """Aggregate a media_group into ONE logical request. The placeholder
    request is durable before the update offset is acked; a debounce timer
    flushes after album_debounce_ms of quiet (or album_max_items)."""
    chat = msg.get("chat") or {}
    key = (chat.get("id"), msg.get("message_thread_id"), msg.get("media_group_id"))
    with _albums_lock:
        alb = _albums.get(key)
        if alb is None:
            rid = str(uuid.uuid4())
            alb = {"rid": rid, "msgs": [msg], "timer": None}
            _albums[key] = alb
            first = True
        else:
            alb["msgs"].append(msg)
            first = False
        if alb.get("timer"):
            alb["timer"].cancel()
        full = len(alb["msgs"]) >= int(CFG.get("album_max_items", 10))
        timer = threading.Timer(0 if full else CFG.get("album_debounce_ms", 1200) / 1000,
                                _flush_album, args=(key,))
        timer.daemon = True
        alb["timer"] = timer
        rid = alb["rid"]; summaries = [_album_summary(m) for m in alb["msgs"]]
    if first:
        _queue_request(msg, rid, {"kind": "album", "downloading": True},
                       kind="album",
                       extra_fields={"media_pending": True,
                                     "album_items": summaries,
                                     "media_items": []})
    else:
        path = QUEUE / "requests" / f"{rid}.json"
        with lock:
            req = load_json(path, None)
            if isinstance(req, dict) and not is_cancelled(rid):
                req["album_items"] = summaries
                atomic_write(path, req)
    timer.start()
    return rid


def _queue_with_media(msg, rid):
    """Download (bounded concurrency) and update the placeholder request.
    Never recreates a request that was cancelled/delivered meanwhile."""
    if is_cancelled(rid):
        return
    with _media_sem:
        if is_cancelled(rid):
            return
        try:
            media = download_media(msg, rid)
        except Exception as e:
            media = {"kind": "media", "error": scrub(str(e))[:150]}
    if is_cancelled(rid):
        return
    path = QUEUE / "requests" / f"{rid}.json"
    with lock:
        if is_cancelled(rid) or not path.exists():
            log(f"media update dropped (cancelled/gone) {rid}")
            return
        req = load_json(path, None)
        if not isinstance(req, dict):
            return
        req["media"] = media
        req["media_pending"] = False
        atomic_write(path, req)
    log(f"media ready {rid}")


def _queue_request(msg, rid, media, extra_instruction=None,
                   text_override=None, kind=None, extra_fields=None):
    """Write the request file durably. Returns False if cancelled."""
    if is_cancelled(rid):
        log(f"queue suppressed by /cancel {rid}")
        return False
    chat = msg.get("chat") or {}
    sender = msg.get("from") or {}
    chat_id, user_id = chat.get("id"), sender.get("id")
    thread = msg.get("message_thread_id")
    text = (msg.get("text") or msg.get("caption") or "").strip()
    reply_ctx = None
    if msg.get("reply_to_message"):
        rm = msg["reply_to_message"]
        reply_ctx = {"text": (rm.get("text") or rm.get("caption") or "")[:600],
                     "from": (rm.get("from") or {}).get("username")}
    kinds = [k for k in ("photo","video","voice","audio","document","animation",
             "sticker","video_note","location","venue","contact","poll","dice",
             "game","invoice","successful_payment","new_chat_members",
             "left_chat_member","pinned_message","forum_topic_created") if k in msg]
    req = {"id": rid, "kind": kind or "message", "chat_id": chat_id, "user_id": user_id,
           "message_id": msg.get("message_id"), "message_thread_id": thread,
           "text": text_override if text_override is not None else text,
           "history": history_tail(chat_id=chat_id, thread=thread) if chat_id is not None else [],
           "instruction": extra_instruction or "",
           "media": media, "reply_to": reply_ctx, "created_at": now_iso(),
           "input_kinds": kinds, "media_group_id": msg.get("media_group_id"),
           "forward_origin": msg.get("forward_origin"),
           "location": msg.get("location"), "venue": msg.get("venue"),
           "contact": msg.get("contact"), "poll": msg.get("poll"),
           "dice": msg.get("dice"), "sticker": msg.get("sticker"),
           "entities": msg.get("entities") or msg.get("caption_entities"),
           **({"raw": msg} if CFG.get("store_raw_updates") else {}), **(extra_fields or {})}
    atomic_write(QUEUE / "requests" / f"{rid}.json", req)
    history_add("user", text or f"[{(media or {}).get('kind', 'media')}]", chat_id, thread)
    send_thinking(rid, chat_id, thread)
    log(f"queued {rid} chat={chat_id}")
    return True


def looks_rich(text):
    return bool(re.search(r"(?m)^#{1,3} |^\|[^\n]+\|\s*$", text or ""))


_MAX_ATTEMPTS = 8


def _validate_delivery(data, label):
    """Schema-check a reply/outbound object. Raises ValueError on poison
    shapes (non-string text, non-list actions/attachments, ...) so the
    caller parks the file instead of crash-looping on it."""
    if not isinstance(data, dict):
        raise ValueError(f"{label} must be a JSON object")
    if data.get("text") is not None and not isinstance(data["text"], str):
        raise ValueError(f"{label}.text must be a string")
    if isinstance(data.get("text"), str) and len(data["text"]) > 30000:
        raise ValueError(f"{label}.text over 30000 chars; split it")
    if len(data.get("actions") or []) > 20:
        raise ValueError(f"{label}.actions over 20")
    if len(data.get("attachments") or []) > 10:
        raise ValueError(f"{label}.attachments over 10")
    for key in ("actions", "attachments"):
        v = data.get(key)
        if v is not None and (not isinstance(v, list)
                              or any(not isinstance(x, dict) for x in v)):
            raise ValueError(f"{label}.{key} must be a list of objects")
    for act in data.get("actions") or []:
        if act.get("type") not in ACTION_TYPES:
            raise ValueError(f"unknown action {act.get('type')!r}")
        target = act.get("chat_id")
        if target is not None and not chat_allowed(target):
            raise ValueError(f"action chat {target} not in outbound allowlist")
        fc = act.get("from_chat_id")
        if fc is not None and not chat_allowed(fc):
            raise ValueError(f"action from_chat {fc} not in outbound allowlist")
    for key in ("buttons", "rich_buttons"):
        if data.get(key) is not None and not isinstance(data[key], list):
            raise ValueError(f"{label}.{key} must be a list")
    for key in ("chat_id", "message_thread_id", "reply_to_message_id"):
        v = data.get(key)
        if v is not None and (not isinstance(v, int) or isinstance(v, bool)):
            raise ValueError(f"{label}.{key} must be an integer")
    for att in data.get("attachments") or []:
        if att.get("file_id"):
            continue
        _, err = validate_attachment_path(att.get("file_path") or att.get("path"))
        if err:
            raise ValueError(f"attachment blocked: {err}")


def _delivery_state(data):
    st = data.get("_delivery")
    if not isinstance(st, dict):
        st = {}
        data["_delivery"] = st
    if not isinstance(st.get("attempts"), int) or isinstance(st.get("attempts"), bool):
        st["attempts"] = 0
    if not isinstance(st.get("next_try"), (int, float)):
        st["next_try"] = 0
    if not isinstance(st.get("text_chunks_sent"), int):
        st["text_chunks_sent"] = 0
    for _k in ("attachments_sent", "actions_done"):
        if not isinstance(st.get(_k), list):
            st[_k] = []
    st["attempts"] = min(max(st["attempts"], 0), _MAX_ATTEMPTS)
    if not (0 <= st["next_try"] <= time.time() + 3600):
        st["next_try"] = 0
    st["text_chunks_sent"] = min(max(st["text_chunks_sent"], 0), 100)
    st.setdefault("attempts", 0)
    st.setdefault("next_try", 0)
    st.setdefault("text_sent", False)
    st.setdefault("text_chunks_sent", 0)
    st.setdefault("attachments_sent", [])
    st.setdefault("actions_done", [])
    return st


def _park_failed(path, rid, reason):
    try:
        path.replace(QUEUE / "failed" / path.name)
    except Exception:
        path.unlink(missing_ok=True)
    clear_thinking(rid)
    clear_draft_for_request(rid)
    log(f"parked in failed {path.name}: {scrub(reason)[:200]}")


def _retry_or_park(path, data, st, rid, reason, retry_after=0):
    """Persist attempt count + next-try time in the file itself (survives
    restart, no sleep blocking the loop); park after _MAX_ATTEMPTS."""
    st["attempts"] = int(st.get("attempts") or 0) + 1
    attempts[rid] = st["attempts"]
    if st["attempts"] >= _MAX_ATTEMPTS:
        _park_failed(path, rid, f"{reason} (attempt {st['attempts']})")
        (QUEUE / "requests" / f"{rid}.json").unlink(missing_ok=True)
        (QUEUE / "claims" / f"{rid}.claim").unlink(missing_ok=True)
        return False
    delay = min(2 ** st["attempts"], 60)
    if retry_after:
        delay = max(delay, min(int(retry_after) + 1, 3600))  # honor 429
    st["next_try"] = time.time() + delay
    try:
        atomic_write(path, data)
    except Exception as e:
        log(f"could not persist delivery state {rid}: {scrub(str(e))[:120]}")
    log(f"delivery failed {rid} attempt {st['attempts']} retry in {delay}s: "
        f"{scrub(reason)[:160]}")
    return False


def _retry_after_of(result):
    try:
        return int((result or {}).get("parameters", {}).get("retry_after") or 0)
    except Exception:
        return 0


def _inline_query_id_of(req):
    payload = req.get("payload") or {}
    raw = req.get("raw") or {}
    return req.get("inline_query_id") or payload.get("id") or raw.get("id")


def _inline_fallback_results(req):
    query = req.get("text") or (req.get("payload") or {}).get("query") or ""
    return [{"type": "article", "id": "1", "title": "Bridge",
             "input_message_content": {"message_text": query or "…"}}]


def _finish_inline(rid):
    """Clean up after an inline query is answered or parked in failed/."""
    (QUEUE / "requests" / f"{rid}.json").unlink(missing_ok=True)
    (QUEUE / "claims" / f"{rid}.claim").unlink(missing_ok=True)
    clear_thinking(rid)
    clear_draft_for_request(rid)


def _send_inline_fallback(req_path, req):
    """Deadline passed with no worker reply: answer with the fallback,
    tombstone the request so a late reply is discarded, and clean up.
    On API failure the request stays on disk with retry state (never
    silently deleted); after _MAX_ATTEMPTS it is parked in failed/."""
    rid = req_path.stem
    st = req.get("_inline_delivery")
    if not isinstance(st, dict):
        st = {"attempts": 0, "next_try": 0}
        req["_inline_delivery"] = st
    if st.get("next_try", 0) > time.time():
        return False
    r = api("answerInlineQuery",
            {"inline_query_id": _inline_query_id_of(req),
             "cache_time": 0, "results": _inline_fallback_results(req)},
            timeout=15)
    if r.get("ok"):
        add_cancelled([rid])  # late worker reply is discarded, not sent
        _finish_inline(rid)
        log(f"inline deadline: fallback answered {rid}; late reply "
            "will be discarded")
        return True
    st["attempts"] = int(st.get("attempts") or 0) + 1
    reason = f"inline fallback answer failed: {r.get('description')}"
    if st["attempts"] >= _MAX_ATTEMPTS:
        req["inline_state"] = "failed"
        req["_failure"] = scrub(reason)[:300]
        atomic_write(req_path, req)
        _park_failed(req_path, rid, reason)
        (QUEUE / "claims" / f"{rid}.claim").unlink(missing_ok=True)
        return False
    delay = min(2 ** st["attempts"], 60)
    retry_after = _retry_after_of(r)
    if retry_after:
        delay = max(delay, min(retry_after + 1, 3600))
    st["next_try"] = time.time() + delay
    req["inline_state"] = "fallback_retry"
    atomic_write(req_path, req)
    log(f"inline fallback failed {rid} attempt {st['attempts']} "
        f"retry in {delay}s: {scrub(str(r.get('description')))[:160]}")
    return False


def sweep_inline_deadlines(now=None):
    """Answer fallback for queued inline queries past their deadline.
    Called every reply-loop iteration; a reply file that arrived before
    the deadline is delivered by deliver_reply first (it runs earlier
    in the loop), so only truly unanswered queries are swept."""
    now = time.time() if now is None else now
    swept = 0
    for p in sorted((QUEUE / "requests").glob("*.json")):
        try:
            req = load_json(p, None)
            if not isinstance(req, dict) or req.get("kind") != "inline_query":
                continue
            if req.get("inline_state") not in ("pending", "fallback_retry"):
                continue
            deadline = req.get("inline_deadline_ts")
            if not isinstance(deadline, (int, float)) or now < deadline:
                continue
            if (QUEUE / "replies" / p.name).exists():
                continue  # deliver_reply owns it (on-time or late check)
            if is_cancelled(p.stem):
                continue
            _send_inline_fallback(p, req)
            swept += 1
        except Exception as e:
            log(f"inline sweep error {p.name}: {scrub(str(e))[:160]}")
    return swept


def deliver_reply(path):
    rid = path.stem
    if is_cancelled(rid):
        path.unlink(missing_ok=True)
        (QUEUE / "requests" / f"{rid}.json").unlink(missing_ok=True)
        (QUEUE / "claims" / f"{rid}.claim").unlink(missing_ok=True)
        clear_thinking(rid)
        clear_draft_for_request(rid)
        log(f"reply suppressed by /cancel {rid}")
        return True
    reply = load_json(path, None)
    req = load_json(QUEUE / "requests" / f"{rid}.json", {})
    if not isinstance(req, dict):
        req = {}
    try:
        _validate_delivery(reply, "reply")
    except ValueError as e:
        _park_failed(path, rid, str(e))
        (QUEUE / "requests" / f"{rid}.json").unlink(missing_ok=True)
        (QUEUE / "claims" / f"{rid}.claim").unlink(missing_ok=True)
        return False
    if req.get("kind") == "inline_query":
        payload = req.get("payload") or {}
        deadline = req.get("inline_deadline_ts")
        # Late reply (written after the deadline): the fallback owns the
        # answer now. Send it if the sweep has not, discard this reply.
        try:
            reply_mtime = path.stat().st_mtime
        except OSError:
            reply_mtime = time.time()
        if isinstance(deadline, (int, float)) and reply_mtime > deadline \
                and req.get("inline_state") in ("pending", "fallback_retry"):
            log(f"inline reply arrived after deadline; discarded {rid}")
            path.unlink(missing_ok=True)
            _send_inline_fallback(QUEUE / "requests" / f"{rid}.json", req)
            return True
        results = reply.get("inline_results")
        if not isinstance(results, list):
            results = [{"type": "article", "id": "1", "title": "Bridge",
                        "input_message_content": {"message_text": reply.get("text") or payload.get("query") or req.get("text") or "…"}}]
        st = _delivery_state(reply)
        if st.get("next_try", 0) > time.time():
            return False  # backing off after an API failure
        r = api("answerInlineQuery", {"inline_query_id": _inline_query_id_of(req),
                "cache_time": 0, "results": results[:50]}, timeout=15)
        if not r.get("ok"):
            # Never delete an unanswered reply without a record: retry
            # with backoff, then park in failed/ with the reason.
            return _retry_or_park(path, reply, st, rid,
                                  f"answerInlineQuery: {r.get('description')}",
                                  _retry_after_of(r))
        path.unlink(missing_ok=True)
        _finish_inline(rid)
        log(f"answered inline query {rid} ok=True")
        return True
    chat_id = reply.get("chat_id") if reply.get("chat_id") is not None else req.get("chat_id")
    if not chat_allowed(chat_id):
        _park_failed(path, rid, f"chat {chat_id} not in outbound allowlist")
        (QUEUE / "requests" / f"{rid}.json").unlink(missing_ok=True)
        (QUEUE / "claims" / f"{rid}.claim").unlink(missing_ok=True)
        return False
    thread = reply.get("message_thread_id", req.get("message_thread_id"))
    reply_to = (reply.get("reply_to_message_id") or reply.get("reply_to")
                or req.get("message_id"))
    text = reply.get("text") or ""
    rich = bool(reply.get("rich")) or looks_rich(text)
    st = _delivery_state(reply)
    if st.get("next_try", 0) > time.time():
        return False  # backing off; other files still deliver
    try:
        if (text or reply.get("rich_html") or reply.get("rich_blocks")) and not st["text_sent"]:
            progress = {"chunks_sent": int(st.get("text_chunks_sent") or 0)}
            def _save():
                st["text_chunks_sent"] = progress["chunks_sent"]
                atomic_write(path, reply)
            r = send_text(chat_id, text, thread, reply_to, rich=rich,
                          buttons=reply.get("buttons"),
                          rich_buttons=reply.get("rich_buttons"),
                          progress=progress, on_progress=_save,
                          rich_html=reply.get("rich_html"),
                          rich_blocks=reply.get("rich_blocks"))
            if not (r and r.get("ok")):
                return _retry_or_park(path, reply, st, rid,
                                      (r or {}).get("description", "send failed"),
                                      _retry_after_of(r))
            st["text_sent"] = True
            atomic_write(path, reply)
            history_add("assistant", text, chat_id, thread)
        for i, act in enumerate(reply.get("actions") or []):
            if i in st["actions_done"]:
                continue
            if is_cancelled(rid):
                return deliver_reply(path)
            r = do_action(chat_id, thread, req, act)
            if not r.get("ok"):
                return _retry_or_park(path, reply, st, rid,
                                      f"action {act.get('type')}: {r.get('description')}",
                                      _retry_after_of(r))
            st["actions_done"].append(i)
            atomic_write(path, reply)
        for i, att in enumerate(reply.get("attachments") or []):
            if i in st["attachments_sent"]:
                continue
            if is_cancelled(rid):
                return deliver_reply(path)
            if att.get("file_id"):
                r = do_action(chat_id, thread, req,
                              {"type": att.get("type", "document"),
                               "file_id": att["file_id"],
                               "caption": att.get("caption")})
            else:
                r = send_file(chat_id, att.get("type", "document"),
                              att.get("file_path") or att.get("path", ""),
                              att.get("caption"), thread,
                              att.get("caption_parse_mode"))
            if not r.get("ok"):
                return _retry_or_park(path, reply, st, rid,
                                      f"attachment: {r.get('description')}",
                                      _retry_after_of(r))
            st["attachments_sent"].append(i)
            atomic_write(path, reply)
    except Exception as e:  # poison isolation: count it, never escape
        return _retry_or_park(path, reply, st, rid, f"{type(e).__name__}: {e}")
    attempts.pop(rid, None)
    clear_thinking(rid)
    clear_draft_for_request(rid)
    path.unlink(missing_ok=True)
    (QUEUE / "requests" / f"{rid}.json").unlink(missing_ok=True)
    (QUEUE / "claims" / f"{rid}.claim").unlink(missing_ok=True)
    log(f"delivered reply {rid}")
    return True


def outbound_attachments(data):
    """Normalize outbound file_path + attachments[] (both supported).

    Regression guard: an earlier version silently ignored
    attachments[] in outbound files and logged success anyway.
    """
    out = []
    if data.get("file_path") or data.get("path"):
        out.append({"type": data.get("type", "document"),
                    "file_path": data.get("file_path") or data.get("path"),
                    "caption": data.get("caption"),
                    "caption_parse_mode": data.get("caption_parse_mode")})
    for att in data.get("attachments") or []:
        if not isinstance(att, dict):
            continue
        att = dict(att)
        att["file_path"] = att.get("file_path") or att.get("path", "")
        out.append(att)
    return out


def deliver_outbound(path):
    rid = path.stem
    if is_cancelled(rid):
        path.unlink(missing_ok=True)
        log(f"outbound suppressed by /cancel {rid}")
        return True
    data = load_json(path, None)
    try:
        _validate_delivery(data, "outbound")
        # top-level file_path is an attachment too: validate it up front
        if isinstance(data, dict) and (data.get("file_path") or data.get("path")):
            _, err = validate_attachment_path(data.get("file_path") or data.get("path"))
            if err:
                raise ValueError(f"attachment blocked: {err}")
    except ValueError as e:
        _park_failed(path, rid, str(e))
        return False
    chat_id = data.get("chat_id")
    if not chat_allowed(chat_id):
        _park_failed(path, rid, f"chat {chat_id} not in outbound allowlist")
        return False
    thread = data.get("message_thread_id")
    st = _delivery_state(data)
    if st.get("next_try", 0) > time.time():
        return False
    try:
        for i, att in enumerate(outbound_attachments(data)):
            if i in st["attachments_sent"]:
                continue
            if is_cancelled(rid):
                return deliver_outbound(path)
            r = send_file(chat_id, att.get("type", "document"),
                          att.get("file_path", ""), att.get("caption"), thread,
                          att.get("caption_parse_mode"))
            if not r.get("ok"):
                return _retry_or_park(path, data, st, rid,
                                      f"attachment: {r.get('description')}",
                                      _retry_after_of(r))
            st["attachments_sent"].append(i)
            atomic_write(path, data)
        for i, act in enumerate(data.get("actions") or []):
            if i in st["actions_done"]:
                continue
            if is_cancelled(rid):
                return deliver_outbound(path)
            r = do_action(chat_id, thread, {}, act)
            if not r.get("ok"):
                return _retry_or_park(path, data, st, rid,
                                      f"action {act.get('type')}: {r.get('description')}",
                                      _retry_after_of(r))
            st["actions_done"].append(i)
            atomic_write(path, data)
        if data.get("text") and not st["text_sent"]:
            rich = bool(data.get("rich")) or looks_rich(data["text"])
            progress = {"chunks_sent": int(st.get("text_chunks_sent") or 0)}
            def _save():
                st["text_chunks_sent"] = progress["chunks_sent"]
                atomic_write(path, data)
            r = send_text(chat_id, data["text"], thread,
                          data.get("reply_to_message_id") or data.get("reply_to"),
                          rich=rich, buttons=data.get("buttons"),
                          rich_buttons=data.get("rich_buttons"),
                          progress=progress, on_progress=_save)
            if not (r and r.get("ok")):
                return _retry_or_park(path, data, st, rid,
                                      (r or {}).get("description", "send failed"),
                                      _retry_after_of(r))
            st["text_sent"] = True
            atomic_write(path, data)
    except Exception as e:
        return _retry_or_park(path, data, st, rid, f"{type(e).__name__}: {e}")
    attempts.pop(rid, None)
    path.unlink(missing_ok=True)
    log(f"delivered outbound {rid}")
    return True


def reply_loop():
    """Poll replies/outbound every 500ms; sweeper for orphans every 15s.
    Per-file isolation: one poison file never blocks the rest."""
    last_sweep = 0
    last_media_cleanup = 0
    while True:
        for p in sorted((QUEUE / "replies").glob("*.json")):
            try:
                deliver_reply(p)
            except Exception as e:
                log(f"deliver_reply error {p.name}: {scrub(str(e))[:160]}")
        for p in sorted((QUEUE / "drafts").glob("*.json")):
            try:
                deliver_draft(p)
            except Exception as e:
                log(f"deliver_draft error {p.name}: {scrub(str(e))[:160]}")
        for p in sorted((QUEUE / "outbound").glob("*.json")):
            try:
                deliver_outbound(p)
            except Exception as e:
                log(f"deliver_outbound error {p.name}: {scrub(str(e))[:160]}")
        try:
            sweep_inline_deadlines()
        except Exception as e:
            log(f"inline sweep error: {scrub(str(e))[:160]}")
        try:
            if time.time() - last_sweep >= 15:
                last_sweep = time.time()
                for rid in list(thinking_map()):
                    if not (QUEUE / "requests" / f"{rid}.json").exists() and \
                       not (QUEUE / "replies" / f"{rid}.json").exists():
                        clear_thinking(rid)
                (BRIDGE / "heartbeat").write_text(str(int(time.time())))
            if time.time() - last_media_cleanup >= 3600:
                last_media_cleanup = time.time()
                cleanup_media(ttl_days=int(CFG.get("media_retention_days", 7)))
                cleanup_history()
                cleanup_failed(ttl_days=int(CFG.get("failed_retention_days", 7)))
                cleanup_drafts()
        except Exception as e:
            log(f"reply_loop sweeper error {scrub(str(e))[:160]}")
        time.sleep(0.5)


def _minimal_payload(kind, raw):
    """Only the fields needed to process/answer this update kind.
    Used when store_raw_updates is false: the raw Telegram object
    (sender profile, chat details, ...) never reaches disk."""
    raw = raw if isinstance(raw, dict) else {}
    if kind == "inline_query":
        return {"id": raw.get("id"), "query": raw.get("query") or ""}
    if kind == "callback_query":
        m = raw.get("message") or {}
        return {"id": raw.get("id"), "data": raw.get("data") or "",
                "message_id": m.get("message_id"),
                "chat_id": (m.get("chat") or {}).get("id"),
                "inline_message_id": raw.get("inline_message_id")}
    if kind == "poll_answer":
        return {"poll_id": raw.get("poll_id"),
                "option_ids": raw.get("option_ids") or []}
    if kind == "poll":
        return {"id": raw.get("id"), "question": raw.get("question"),
                "options": [o.get("text") for o in raw.get("options") or []
                            if isinstance(o, dict)],
                "total_voter_count": raw.get("total_voter_count")}
    if kind in ("message_reaction", "message_reaction_count"):
        return {"message_id": raw.get("message_id"),
                "chat_id": (raw.get("chat") or {}).get("id"),
                "new_reaction": raw.get("new_reaction"),
                "reactions": raw.get("reactions")}
    if kind == "chosen_inline_result":
        return {"result_id": raw.get("result_id"),
                "query": raw.get("query") or "",
                "inline_message_id": raw.get("inline_message_id")}
    if kind == "edited_message":
        return {"message_id": raw.get("message_id"),
                "text": raw.get("text") or raw.get("caption") or "",
                "chat_id": (raw.get("chat") or {}).get("id")}
    # Generic kinds: identifiers only, never the whole object.
    return {k: raw[k] for k in ("id", "message_id", "chat_id", "status")
            if k in raw}


def queue_generic(kind, user_id, chat_id, thread, text, raw, message_id=None,
                  extra_fields=None):
    """Queue non-message updates. Both user AND chat must be allowlisted
    (chat may be None only for chat-less kinds like poll_answer)."""
    if user_id not in ALLOW_USERS:
        return False
    if chat_id is not None and not chat_allowed(chat_id):
        log(f"ignored {kind} from non-allowlisted chat {chat_id}")
        return False
    rid = str(uuid.uuid4())
    if is_cancelled(rid):
        return False
    req = {"id": rid, "kind": kind, "chat_id": chat_id,
           "user_id": user_id, "message_id": message_id,
           "message_thread_id": thread, "text": text or "",
           "history": history_tail(chat_id=chat_id, thread=thread),
           "instruction": "",
           "input_kinds": [kind],
           **({"raw": raw} if CFG.get("store_raw_updates")
              else {"payload": _minimal_payload(kind, raw)}),
           "created_at": now_iso(), "created_ts": time.time(),
           **(extra_fields or {})}
    atomic_write(QUEUE / "requests" / f"{rid}.json", req)
    if chat_id is not None:
        send_thinking(rid, chat_id, thread)
    log(f"queued {kind} {rid}")
    return rid


def handle_update(upd):
    if upd.get("message"):
        handle_message(upd["message"]); return
    if upd.get("business_message"):
        handle_message(upd["business_message"]); return
    if upd.get("stopped_message_generation"):
        handle_stopped_generation(upd["stopped_message_generation"])
        return
    if upd.get("edited_message") or upd.get("edited_business_message"):
        msg = upd.get("edited_message") or upd.get("edited_business_message")
        if CFG.get("edited_message_mode") == "queue":
            sender = msg.get("from") or {}; chat = msg.get("chat") or {}
            if sender.get("id") in ALLOW_USERS and chat_allowed(chat.get("id")):
                queue_generic("edited_message", sender.get("id"), chat.get("id"),
                              msg.get("message_thread_id"),
                              msg.get("text") or msg.get("caption") or "",
                              msg, msg.get("message_id"))
        else:
            log("ignored edited message (edited_message_mode=ignore)")
        return
    if upd.get("callback_query"):
        cq = upd["callback_query"]
        api("answerCallbackQuery", {"callback_query_id": cq["id"]}, timeout=15)
        m = cq.get("message") or {}
        queue_generic("callback_query", (cq.get("from") or {}).get("id"),
                      (m.get("chat") or {}).get("id"), m.get("message_thread_id"),
                      cq.get("data") or "", cq, m.get("message_id"))
        return
    if upd.get("inline_query"):
        iq = upd["inline_query"]
        if (iq.get("from") or {}).get("id") not in ALLOW_USERS:
            # Inline allowlist: strangers get an empty answer, no echo.
            api("answerInlineQuery", {"inline_query_id": iq["id"],
                                      "cache_time": 0, "results": []},
                timeout=15)
            return
        if CFG.get("inline_mode") == "queue":
            # Delegated to a worker with a hard deadline: if no reply
            # arrives within inline_answer_timeout_seconds, the delivery
            # loop sends a fallback answer and discards the late reply.
            timeout = int(CFG.get("inline_answer_timeout_seconds", 8))
            queue_generic("inline_query", iq["from"]["id"], iq["from"]["id"],
                          None, iq.get("query") or "", iq,
                          extra_fields={
                              "inline_query_id": iq.get("id"),
                              "inline_deadline_ts": time.time() + timeout,
                              "inline_state": "pending"})
            return
        if CFG.get("inline_mode") == "disabled":
            api("answerInlineQuery", {"inline_query_id": iq["id"],
                                      "cache_time": 0, "results": []}, timeout=15)
            return
        api("answerInlineQuery", {"inline_query_id": iq["id"], "cache_time": 0,
            "results": [{"type": "article", "id": "1", "title": "Bridge",
                         "input_message_content": {"message_text": iq.get("query") or "…"}}]},
            timeout=15)
        return
    for kind in ("chosen_inline_result", "poll", "poll_answer",
                 "message_reaction", "message_reaction_count", "chat_member",
                 "my_chat_member", "chat_join_request", "business_connection",
                 "deleted_business_messages", "purchased_paid_media",
                 "chat_boost", "removed_chat_boost", "widget_query",
                 "shared_widget_query", "subscription"):
        if upd.get(kind) is not None:
            obj = upd[kind] if isinstance(upd[kind], dict) else {}
            user = (obj.get("from") or obj.get("user") or {})
            chat = obj.get("chat") or {}
            if user.get("id") in ALLOW_USERS:
                queue_generic(kind, user.get("id"), chat.get("id"),
                              None, "", obj)
            return


_ALLOWED_UPDATES = ["message", "edited_message", "business_connection",
                    "business_message", "edited_business_message",
                    "deleted_business_messages", "message_reaction",
                    "message_reaction_count", "inline_query",
                    "chosen_inline_result", "callback_query",
                    "purchased_paid_media", "poll", "poll_answer",
                    "my_chat_member", "chat_member", "chat_join_request",
                    "chat_boost", "removed_chat_boost",
                    "stopped_message_generation", "widget_query",
                    "shared_widget_query", "subscription"]


def acquire_instance_lock(fh):
    """Non-blocking exclusive lock: msvcrt on Windows, fcntl on POSIX."""
    try:
        fh.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def main():
    validate_config(CFG)  # loud exit on placeholder/malformed config
    try:
        if CONFIG_PATH.exists():
            os.chmod(CONFIG_PATH, 0o600)  # may contain the bot token
    except Exception:
        pass
    _lock_f = open(BRIDGE / "daemon.instance.lock", "a+b")
    try:
        if not acquire_instance_lock(_lock_f):
            raise OSError("locked")
    except OSError:
        log("another daemon instance running in this directory; exiting"); return
    # getMe sanity: catch a wrong/revoked token immediately, not via an
    # endless getUpdates retry loop.
    me = api("getMe", {}, timeout=15)
    if me.get("ok"):
        log(f"bot identity ok: @{(me.get('result') or {}).get('username')}")
    elif me.get("error_code") in (401, 404):
        raise SystemExit("FATAL: Telegram rejected the bot token (getMe "
                         f"{me.get('error_code')}). Check TELEGRAM_BOT_TOKEN/config.")
    else:
        log(f"getMe check inconclusive: {me.get('description')}; continuing")
    state = load_json(STATE, None)
    if not isinstance(state, dict) or not isinstance(state.get("offset"), int):
        r = api("getUpdates", {"offset": -1, "timeout": 0}, timeout=15)
        result = r.get("result") or []
        last = result[-1] if result else {}
        offset = (last.get("update_id", 0) + 1) if last else 0
        atomic_write(STATE, {"offset": offset})
        log(f"new state, backlog skipped offset={offset}")
    else:
        offset = state["offset"]  # offset=0 is a valid stored offset
    threading.Thread(target=reply_loop, daemon=True).start()
    try:
        register_commands()
    except Exception as e:
        log(f"register commands failed {scrub(str(e))[:160]}")
    log(f"daemon start offset={offset}")
    update_failures = {}  # update_id -> consecutive handle failures
    while True:
        (BRIDGE / "heartbeat").write_text(str(int(time.time())))
        r = api("getUpdates", {"offset": offset, "timeout": 25,
                               "allowed_updates": _ALLOWED_UPDATES},
                timeout=35)
        if not r.get("ok"):
            if r.get("error_code") == 409:
                log("getUpdates 409 Conflict: another process is polling with "
                    "the SAME bot token (second install/checkout?). Stop the "
                    "other instance; this one will keep retrying.")
                time.sleep(30); continue
            log(f"getUpdates error {r.get('description')}")
            retry_after = (r.get("parameters") or {}).get("retry_after") or 0
            time.sleep(min(max(2, retry_after + 1), 60)); continue
        for upd in r.get("result", []):
            if not isinstance(upd, dict):
                log("skipped non-dict update from Telegram")
                continue
            uid = upd.get("update_id")
            try:
                handle_update(upd)
            except Exception as e:
                # Do NOT ack: offset stays, Telegram redelivers. After 3
                # failures the update is poison: ack it and move on.
                n = update_failures.get(uid, 0) + 1
                update_failures[uid] = n
                log(f"handle error update={uid} failure {n}: "
                    f"{scrub(str(e))[:200]}")
                if n < 3:
                    time.sleep(1)
                    break
                log(f"poison update {uid} acked after 3 failures")
            # Offset persisted only AFTER the update was handled durably
            # (request file on disk / command answered).
            update_failures.pop(uid, None)
            if isinstance(uid, int):
                offset = max(offset, uid + 1)
                atomic_write(STATE, {"offset": offset})


if __name__ == "__main__":
    main()
