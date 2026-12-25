#!/usr/bin/env python3
"""Telegram <-> personal-agent file-queue bridge daemon.

Architecture:
  user -> bot daemon -> queue/requests/<uuid>.json
  5s hook claims atomically (noclobber, max 2 workers, 300s lease)
    and wakes an agent worker only when a request exists
  worker -> queue/replies/<uuid>.json (atomic rename)
  daemon polls replies/outbound every 500ms, delivers, cleans up;
  a sweeper clears orphan thinking indicators, recovers media and
  atomically writes status.json with per-thread heartbeats.
Token comes from TELEGRAM_BOT_TOKEN or config.json (gitignored).
Token is injected via TELEGRAM_BOT_TOKEN (preferred, from a secret store)
or config.json. It is never logged.
Idle cost is zero agent tokens: no AI API is called by this daemon.
"""
import hashlib, hmac, html, json, os, queue as _queue_mod, random, re, stat, sys, threading, time, urllib.error, urllib.parse, urllib.request, uuid
from datetime import datetime, timezone
from pathlib import Path

__version__ = "1.2.0rc1"
MIN_PYTHON = (3, 11)
if sys.version_info < MIN_PYTHON:
    raise SystemExit(
        f"FATAL: telegram-muse-bridge requires Python "
        f"{MIN_PYTHON[0]}.{MIN_PYTHON[1]} or newer, got "
        f"{sys.version_info[0]}.{sys.version_info[1]} "
        f"({sys.executable}). Install a newer Python and restart.")


class _FatalExit(SystemExit):
    """Fatal startup/runtime error with a supervisor exit code.

    78 (EX_CONFIG): config/token/state/another-instance problems a
    supervisor must NOT restart-loop on (systemd
    RestartPreventExitStatus=78; run-daemon.ps1 maps it to success so
    Task Scheduler does not restart either). 75 (EX_TEMPFAIL):
    transient startup failure worth a bounded supervisor retry.
    Subclasses SystemExit so existing callers/tests still see one."""

    def __init__(self, message, exit_code=78):
        super().__init__(message)
        self.exit_code = exit_code

BRIDGE = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("BRIDGE_CONFIG", BRIDGE / "config.json"))
import sys as _sys
_sys.path.insert(0, str(Path(__file__).resolve().parent))
from bridge_config import DEFAULTS, KNOWN_CONFIG_KEYS, TOKEN_RE as _TOKEN_RE, config_errors, merged_config
import storage_crypto
import outbox_store
try:
    import fast_path as _fast_path_mod
except Exception:  # fast path is optional; Muse path must never break
    _fast_path_mod = None
# File-queue protocol version, stamped into every request and wake
# payload. Replies/outbound may carry it; a higher version is parked
# (this daemon cannot know its semantics), a missing one is legacy v1.
PROTOCOL_VERSION = 1


_REPLACE_RETRY_DELAYS = (0.01, 0.02, 0.05, 0.1, 0.2, 0.3, 0.5)


def _read_text_with_retry(path, encoding="utf-8", errors=None):
    """Path.read_text with bounded retry on PermissionError.

    Same Windows sharing violation as _replace_with_retry, read side:
    reading a queue/state file in the instant another process replaces
    it (or an indexer/antivirus holds it) raises PermissionError even
    though the file is fine milliseconds later (observed on Windows
    CI reading request JSON). Genuine permission errors still raise
    after the bounded delays (~1.2s total) -- never swallowed, so a
    real ACL problem stays loud instead of masquerading as corrupt
    or missing data."""
    kwargs = {"encoding": encoding}
    if errors is not None:
        kwargs["errors"] = errors
    for delay in _REPLACE_RETRY_DELAYS:
        try:
            return Path(path).read_text(**kwargs)
        except PermissionError:
            time.sleep(delay)
    return Path(path).read_text(**kwargs)


def _read_bytes_with_retry(path):
    """Path.read_bytes with the same bounded sharing-violation retry."""
    for delay in _REPLACE_RETRY_DELAYS:
        try:
            return Path(path).read_bytes()
        except PermissionError:
            time.sleep(delay)
    return Path(path).read_bytes()




def load_config(path=CONFIG_PATH):
    """Load config. A missing file yields defaults (validate_config() then
    fails loudly in main); a present-but-malformed file is FATAL -- never
    silently fall back to defaults (that made a silent, dead bot)."""
    cfg = dict(DEFAULTS)
    path = Path(path)
    if path.exists():
        try:
            data = json.loads(_read_text_with_retry(path))
        except Exception as e:
            raise SystemExit(f"FATAL: config {path} is not valid JSON: {e}. "
                             "Fix it (see config.example.json) and restart.")
        if not isinstance(data, dict):
            raise SystemExit(f"FATAL: config {path} must contain a JSON object.")
        unknown = sorted(set(data) - KNOWN_CONFIG_KEYS)
        if unknown:
            print(f"WARNING: unknown config keys ignored: {unknown}",
                  file=sys.stderr, flush=True)
        cfg = merged_config(data)
    cfg["bot_token"] = os.environ.get("TELEGRAM_BOT_TOKEN") or cfg.get("bot_token") or ""
    return cfg


def validate_config(cfg):
    """Loud startup validation; exits with every problem listed.
    Rules live in bridge_config.config_errors, shared with the hook
    load/check paths and the installer (Finding B)."""
    errs = config_errors(cfg)
    if errs:
        raise SystemExit("FATAL: invalid bridge config:\n- " + "\n- ".join(errs))
    return cfg
def _load_fast_path_env():
    """Load FAST_PATH_* from a private, regular, owner-controlled file.

    Windows deployments must inject secrets through a protected process
    environment; this file is accepted only on POSIX where ownership and
    mode can be checked. The file is opened with O_NOFOLLOW and validated
    on the opened descriptor before any value is read. Unsafe files are
    ignored (the Muse queue path remains available).
    """
    env_path = BRIDGE / ".fast-path.env"
    if os.name == "nt":
        if env_path.exists():
            sys.stderr.write(
                "WARNING: ignoring .fast-path.env on Windows; inject "
                "FAST_PATH_* through the protected daemon environment.\n")
        return
    fd = None
    try:
        fd = os.open(env_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise PermissionError(".fast-path.env is not a regular file")
        if st.st_uid != os.geteuid():
            raise PermissionError(".fast-path.env is not owned by daemon user")
        if stat.S_IMODE(st.st_mode) & 0o077:
            raise PermissionError(".fast-path.env must not grant group/other access")
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            fd = None
            lines = f.read().splitlines()
    except FileNotFoundError:
        return
    except OSError as e:
        sys.stderr.write(
            "WARNING: ignoring unsafe .fast-path.env: "
            f"{type(e).__name__}: {e}\n")
        return
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.startswith("FAST_PATH_") and key not in os.environ:
            os.environ[key] = value.strip().strip('"').strip("'")

_load_fast_path_env()
CFG = load_config()
QUEUE = Path(CFG["queue_dir"]) if isinstance(CFG.get("queue_dir"), str) else Path("./queue")
if not QUEUE.is_absolute():
    QUEUE = BRIDGE / QUEUE
for d in ("requests", "replies", "claims", "outbound", "failed", "media", "drafts"):
    (QUEUE / d).mkdir(parents=True, exist_ok=True)
import delivery_intent as _delivery_intent
_delivery_intent.configure(
    QUEUE / "delivery-intents.jsonl",
    encrypt=bool(CFG.get("storage_encryption_enabled", False)))
if os.name != "nt":
    # Queue contents are private conversation data: 0700 however the
    # daemon was started (umask of a scheduler must not widen it).
    for _d in [QUEUE] + [QUEUE / d for d in
                         ("requests", "replies", "claims", "outbound",
                          "failed", "media", "drafts")]:
        try:
            os.chmod(_d, 0o700)
        except Exception:
            pass
STATE = BRIDGE / "state.json"
HISTORY = BRIDGE / "history.jsonl"
THINKING = BRIDGE / "thinking.json"
ALLOW_USERS = set(CFG["allowed_user_ids"]) if isinstance(CFG.get("allowed_user_ids"), list) else set()
ALLOW_CHATS = set(CFG["allowed_chat_ids"]) if isinstance(CFG.get("allowed_chat_ids"), list) else set()
lock = threading.RLock()
_fast_wake = threading.Event()  # set by _queue_request when fast path on
thinking_lock = threading.RLock()
_log_lock = threading.Lock()
_history_lock = threading.RLock()
attempts = {}  # legacy in-memory mirror; authoritative state is in-file
_att = CFG.get("attachment_root") if isinstance(CFG.get("attachment_root"), str) else "outbox"
ATTACHMENT_ROOT = Path(_att).expanduser()
if not ATTACHMENT_ROOT.is_absolute():
    ATTACHMENT_ROOT = (BRIDGE / ATTACHMENT_ROOT)
ATTACHMENT_ROOT = ATTACHMENT_ROOT.resolve()
try:
    ATTACHMENT_ROOT.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        os.chmod(ATTACHMENT_ROOT, 0o700)
except Exception:
    pass
API_BASE = (CFG.get("telegram_api_base") or "https://api.telegram.org").rstrip("/")
PROXY_MODE = API_BASE != "https://api.telegram.org"
TOKEN = ((os.environ.get("TELEGRAM_PROXY_SECRET") or "") if PROXY_MODE
         else (CFG["bot_token"] if isinstance(CFG.get("bot_token"), str) else ""))
LOG_PATH = BRIDGE / "daemon.log"
STATUS_PATH = BRIDGE / "status.json"
CANCELLED_PATH = BRIDGE / "cancelled.json"
if os.name != "nt":
    # The bridge folder holds config/queue/history plaintext: 0700 on
    # POSIX however the daemon was started. (Windows has no chmod ACL
    # equivalent; install-task.ps1 restricts the folder ACL instead --
    # see SECURITY.md. A same-user or root/admin attacker is outside
    # the threat model either way.)
    try:
        if stat.S_IMODE(BRIDGE.stat().st_mode) & 0o077:
            os.chmod(BRIDGE, 0o700)
    except Exception:
        pass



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
    for _secret_name in ("FAST_PATH_API_KEY", "TELEGRAM_PROXY_SECRET",
                         "BRIDGE_STORAGE_KEY"):
        _secret = os.environ.get(_secret_name) or ""
        if _secret:
            t = t.replace(_secret, "<redacted>")
    t = re.sub(r"bot\d{5,}:[\w-]{20,}", "bot<redacted>", t)
    # A bare bot token of ANY bot (not only ours, not only bot-prefixed).
    t = re.sub(r"\b\d{5,}:[\w-]{30,}\b", "<redacted>", t)
    # JSON key-value secrets: {"bot_token": "...", "password": "..."}.
    t = re.sub(r'(?i)("(?:bot_token|password|passwd|token|api[_-]?key|'
               r'secret|authorization)"\s*:\s*")[^"]*(")',
               r"\1<redacted>\2", t)
    t = re.sub(r"(?i)('(?:bot_token|password|passwd|token|api[_-]?key|"
               r"secret|authorization)'\s*:\s*')[^']*(')",
               r"\1<redacted>\2", t)
    t = re.sub(r"hsurr:[^\s\"']+", "<redacted>", t)
    t = re.sub(r"(?i)(authorization\s*[:=]\s*bearer\s+)\S+", r"\1<redacted>", t)
    t = re.sub(r"(?i)\b(bot_token|token|api[_-]?key|password|passwd|secret)\b(\s*[:=]\s*|\s+)\S+",
               r"\1\2<redacted>", t)
    t = re.sub(r"(https?://)[^/@\s:]+:[^/@\s]+@", r"\1<redacted>@", t)
    return t


_LOG_MAX_BYTES = 2 * 1024 * 1024
_LOG_KEEP = 3  # daemon.log.1 .. daemon.log.3
_log_state = {"fh": None, "inode": None, "writes": 0, "checked_at": 0.0}


def _rotate_log_locked():
    """Standard size rotation: daemon.log -> .1 -> .2 -> .3 (0600).
    Caller holds _log_lock and has closed the cached handle."""
    for i in range(_LOG_KEEP - 1, 0, -1):
        src = LOG_PATH.with_name(f"{LOG_PATH.name}.{i}")
        dst = LOG_PATH.with_name(f"{LOG_PATH.name}.{i + 1}")
        try:
            _replace_with_retry(src, dst)
        except OSError:
            pass
    try:
        _replace_with_retry(LOG_PATH,
                            LOG_PATH.with_name(f"{LOG_PATH.name}.1"))
    except OSError:
        pass


def log(msg):
    line = f"{datetime.now(timezone.utc).isoformat()} {scrub(msg)}".replace("\r", " ").replace("\n", " ")
    print(line, flush=True)
    # Daemon writes its own log (0600) however it was started. The
    # handle is cached: no open/chmod/stat per line; size/inode are
    # rechecked at most every 100 writes or 60s (external rotation or
    # truncation is picked up then, and rotation is size-based).
    try:
        with _log_lock:
            st = _log_state
            now = time.monotonic()
            if st["fh"] is not None and (
                    st["writes"] >= 100 or now - st["checked_at"] >= 60):
                st["writes"] = 0
                st["checked_at"] = now
                try:
                    cur = LOG_PATH.stat()
                    if cur.st_ino != st["inode"] \
                            or cur.st_size > _LOG_MAX_BYTES:
                        st["fh"].close()
                        st["fh"] = None
                        if cur.st_size > _LOG_MAX_BYTES \
                                and cur.st_ino == st["inode"]:
                            _rotate_log_locked()
                except OSError:
                    try:
                        st["fh"].close()
                    except Exception:
                        pass
                    st["fh"] = None
            if st["fh"] is None:
                fd = os.open(LOG_PATH,
                             os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
                st["fh"] = os.fdopen(fd, "a", encoding="utf-8")
                try:
                    os.chmod(LOG_PATH, 0o600)
                    st["inode"] = os.fstat(fd).st_ino
                except Exception:
                    st["inode"] = None
                st["checked_at"] = now
            st["fh"].write(line + "\n")
            st["fh"].flush()
            st["writes"] += 1
    except Exception:
        try:
            if _log_state["fh"] is not None:
                _log_state["fh"].close()
        except Exception:
            pass
        _log_state["fh"] = None


_API_MAX_BYTES = 10 * 1024 * 1024


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused")


_OPENER = urllib.request.build_opener(_NoRedirect())



def _normalize_api_result(out, http_code=None):
    """api() ALWAYS returns a dict with a boolean "ok".

    A list/string/garbage body, a non-boolean ok, or an unparseable
    response must never crash a caller (r["result"]["message_id"] and
    friends). Such outcomes are AMBIGUOUS: Telegram may have processed
    the request, so the delivery layer parks the unit instead of
    auto-retrying it into a duplicate. Identifiable transient failures
    are retried durably and duplicate suppression is best-effort, but
    ambiguous outcomes park for operator review; neither exactly-once
    nor at-least-once delivery is guaranteed."""
    if not isinstance(out, dict) or not isinstance(out.get("ok"), bool):
        return {"ok": False, "ambiguous": True,
                "description": "unparseable telegram response; "
                               "the request may have been delivered",
                **({"error_code": http_code} if http_code else {})}
    if out.get("description") is not None:
        out["description"] = scrub(str(out["description"]))[:300]
    code = out.get("error_code")
    if not isinstance(code, int) or isinstance(code, bool):
        if http_code:
            out["error_code"] = http_code
        else:
            out.pop("error_code", None)
    if out["ok"] and "result" not in out:
        out["result"] = {}
    if not out["ok"] and isinstance(out.get("error_code"), int) \
            and out["error_code"] >= 500:
        # A 5xx is flagged ambiguous (processing state unknown) but
        # classified transient by the delivery layer: Telegram
        # answered with an error, and an outage must not kill a reply
        # after a handful of attempts. See _error_kind().
        out["ambiguous"] = True
    return out


# Network failures that prove the request never reached Telegram
# (DNS, refused, unreachable): safe to retry for a long time.
# Timeouts/resets mid-flight are ambiguous instead.
_PRE_SEND_ERRNOS = None  # built lazily; errno values are platform data


def _is_pre_send_failure(exc):
    import errno as _errno
    global _PRE_SEND_ERRNOS
    if _PRE_SEND_ERRNOS is None:
        _PRE_SEND_ERRNOS = {_errno.ECONNREFUSED, _errno.EHOSTUNREACH,
                            _errno.ENETUNREACH, _errno.EADDRNOTAVAIL}
    reason = getattr(exc, "reason", exc)
    if isinstance(reason, OSError) and reason.errno in _PRE_SEND_ERRNOS:
        return True
    # DNS resolution failure: nothing was sent.
    return type(reason).__name__ == "gaierror"


def _scrub_payload(value):
    """Recursively scrub secret-shaped strings from an outgoing JSON
    payload. A worker reply/caption/draft/inline result must never be
    able to exfiltrate the bot token (or any token-shaped secret) to a
    chat, even an allowlisted group. Multipart file bytes are not
    touched (attachment confinement governs those)."""
    if isinstance(value, str):
        return scrub(value)
    if isinstance(value, dict):
        return {scrub(str(k)): _scrub_payload(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_scrub_payload(v) for v in value]
    return value


def _telegram_proxy_headers(method, path):
    """Short-lived signed proxy request. Secret never appears in URL.
    KV nonce replay protection is best-effort (KV is not linearizable)."""
    ts = str(int(time.time()))
    nonce = uuid.uuid4().hex
    canonical = "\n".join((ts, nonce, method, path))
    signature = hmac.new(TOKEN.encode(), canonical.encode(),
                         hashlib.sha256).hexdigest()
    return {
        "Authorization": f"Bearer {TOKEN}",
        "X-Bridge-Timestamp": ts,
        "X-Bridge-Nonce": nonce,
        "X-Bridge-Signature": signature,
        "User-Agent": "telegram-muse-bridge/daemon",
    }


def _api_transport(method, payload=None, timeout=35, multipart=None):
    if PROXY_MODE:
        url = f"{API_BASE}/api/{method}"
        headers = _telegram_proxy_headers("POST", urllib.parse.urlsplit(url).path)
    else:
        url = f"{API_BASE}/bot{TOKEN}/{method}"
        headers = {"User-Agent": "telegram-muse-bridge/daemon"}
    if payload is not None:
        payload = _scrub_payload(payload)
    if multipart:
        data, ctype = multipart
        headers["Content-Type"] = ctype
        req = urllib.request.Request(url, data=data, headers=headers)
    else:
        data = json.dumps(payload or {}).encode()
        headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers)
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            body = r.read(_API_MAX_BYTES + 1)
            if len(body) > _API_MAX_BYTES:
                return {"ok": False, "ambiguous": True,
                        "description": "telegram response too large; "
                                       "the request may have been delivered"}
            try:
                out = json.loads(body.decode())
            except Exception:
                return {"ok": False, "ambiguous": True,
                        "description": "unparseable telegram response; "
                                       "the request may have been delivered"}
            return _normalize_api_result(out)
    except urllib.error.HTTPError as e:
        try:
            body = e.read(_API_MAX_BYTES + 1)
            if len(body) > _API_MAX_BYTES:
                raise ValueError("response too large")
            out = json.loads(body.decode())
            return _normalize_api_result(out, http_code=e.code)
        except Exception:
            # An HTTP error status with an unreadable body: 5xx stays
            # ambiguous/transient, 4xx is a definite rejection.
            return {"ok": False, "description": f"HTTP {e.code}",
                    "error_code": e.code,
                    **({"ambiguous": True} if e.code >= 500 else {})}
    except Exception as e:
        if _is_pre_send_failure(e):
            return {"ok": False, "transient": True,
                    "description": scrub(str(e))[:200]}
        # Timeout / reset / TLS failure after (possibly) sending:
        # ambiguous -- may have been delivered, do not auto-retry.
        return {"ok": False, "ambiguous": True,
                "description": scrub(str(e))[:200]}


def api(method, payload=None, timeout=35, multipart=None):
    """Telegram API transport, journaled inside delivery scopes."""
    sender = lambda: _api_transport(method, payload, timeout, multipart)
    if _delivery_intent.active() and not method.startswith("get"):
        return _delivery_intent.call(method, payload, multipart, sender)
    return sender()


def _fsync_dir(dir_path):
    """fsync a directory so a rename inside it survives a crash (POSIX).
    Windows has no directory fsync; silently skip there."""
    if os.name == "nt":
        return
    fd = os.open(dir_path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)



def _replace_with_retry(src, dst):
    """os.replace with bounded retry on PermissionError.

    On Windows, replacing (or reading) a file that another process
    momentarily has open -- antivirus, indexer, a concurrent reader
    -- raises PermissionError (sharing violation) even though the
    operation is legal and succeeds milliseconds later. Without the
    retry, one transient violation during the final media-state
    write left an album request stuck at media_pending=True forever
    (observed on Windows CI). Genuine permission errors still raise
    after the bounded delays (~1.2s total)."""
    for delay in _REPLACE_RETRY_DELAYS:
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            time.sleep(delay)
    os.replace(src, dst)


def _queue_encryption_kind(path):
    """Return a versioned encryption domain for sensitive queue JSON."""
    if not CFG.get("storage_encryption_enabled", False):
        return None
    try:
        rel = Path(path).resolve().relative_to(QUEUE.resolve())
    except ValueError:
        return None
    if len(rel.parts) < 2 or rel.suffix.lower() != ".json":
        return None
    area = rel.parts[0]
    if area not in {"replies", "outbound", "failed", "drafts"}:
        return None
    # One domain across daemon-owned queue folders: records move between
    # replies/outbound/failed during normal lifecycle transitions.
    return "queue-json"


def _storage_key():
    return storage_crypto.load_key()


def atomic_write(path, obj):
    """Atomic JSON write; selected queue JSON is AES-256-GCM encrypted."""
    path = Path(path)
    kind = _queue_encryption_kind(path)
    payload = json.dumps(obj, ensure_ascii=False,
                         separators=(",", ":")).encode("utf-8")
    if kind:
        payload = storage_crypto.seal(payload, _storage_key(), kind)
    tmp = None
    try:
        for _ in range(10):
            candidate = path.with_name(
                f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
            try:
                fd = os.open(candidate,
                             os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                continue
            tmp = candidate
            break
        if tmp is None:
            raise FileExistsError(f"cannot allocate tmp name for {path}")
        with os.fdopen(fd, "wb") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        _replace_with_retry(tmp, path)
        tmp = None
        try:
            _fsync_dir(path.parent)
        except Exception:
            pass
        try:
            os.chmod(path, 0o600)
        except Exception:
            pass
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)

def load_json_status(path, default=None):
    """Three-state JSON load. Encrypted records are authenticated before
    parsing. Wrong/missing keys raise without modifying bytes; corrupt
    envelopes are reported corrupt. Legacy plaintext migrates atomically."""
    path = Path(path)
    kind = _queue_encryption_kind(path)
    try:
        if kind:
            raw = _read_bytes_with_retry(path)
        else:
            # Preserve the established text-read retry contract for
            # plaintext operational state and worker-facing request JSON.
            text = _read_text_with_retry(path)
            raw = text.encode("utf-8")
    except FileNotFoundError:
        return "missing", default
    except PermissionError:
        log(f"ERROR: cannot read {path} (permission denied after "
            "sharing-violation retries); not treating it as corrupt")
        raise
    except Exception:
        return "corrupt", default
    try:
        if kind:
            plain = storage_crypto.open_sealed(raw, _storage_key(), kind)
            if plain is None:
                value = json.loads(raw.decode("utf-8"))
                atomic_write(path, value)
                return "ok", value
            raw = plain
        return "ok", json.loads(raw.decode("utf-8"))
    except (storage_crypto.StorageKeyMissing,
            storage_crypto.StorageKeyMismatch):
        raise
    except (storage_crypto.StorageIntegrityError, UnicodeDecodeError,
            json.JSONDecodeError, TypeError, ValueError):
        return "corrupt", default

def load_json(path, default):
    return load_json_status(path, default)[1]


def _quarantine_file(path, label):
    """Move a corrupt file aside as <name>.corrupt-<ts> (never delete
    the evidence) and log loudly. Returns the quarantine path or None."""
    path = Path(path)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    dest = path.with_name(f"{path.name}.corrupt-{ts}")
    n = 1
    while dest.exists():
        n += 1
        dest = path.with_name(f"{path.name}.corrupt-{ts}-{n}")
    try:
        _replace_with_retry(path, dest)
    except FileNotFoundError:
        return None
    try:
        _fsync_dir(path.parent)
    except Exception:
        pass
    log(f"WARNING: {label} {path.name} was corrupt; quarantined to "
        f"{dest.name} and rebuilt empty. Inspect it before deleting.")
    return dest


def _load_critical_dict(path, label):
    """Load a critical {..} state file. Missing -> {}. Corrupt or
    non-object -> quarantine + loud log, then {} (so the next write
    rebuilds a clean file instead of silently overwriting evidence)."""
    with lock:
        status, value = load_json_status(path, {})
        if status == "ok" and isinstance(value, dict):
            return value
        if status == "missing":
            return {}
        _quarantine_file(path, label)
        return {}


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
        # current=None sentinel: blank lines (leading, consecutive,
        # trailing) are content and must survive chunking.
        chunks, current = [], None
        for line in text.split("\n"):
            if _utf16_len(line) > limit:
                if current is not None:
                    chunks.append(current); current = None
                chunks.extend(_split_utf16(line, limit))
                continue
            candidate = line if current is None else f"{current}\n{line}"
            if _utf16_len(candidate) > limit and current is not None:
                chunks.append(current); current = line
            else:
                current = candidate
        if current is not None or not chunks:
            chunks.append(current if current is not None else "")
        return chunks
    blocks, lines, i = [], text.split("\n"), 0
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
    chunks, current = [], None  # None sentinel keeps blank lines
    def flush():
        nonlocal current
        if current is not None:
            chunks.append(current); current = None
    for block in blocks:
        piece = "\n".join(block)
        if _utf16_len(piece) > limit and block[0].lstrip().startswith("|") \
                and len(block) > 2:
            header = "\n".join(block[:2])
            if current is None:
                current = header
            elif current != header:
                base = f"{current}\n{header}"
                if _utf16_len(base) > limit:
                    flush(); current = header
                else:
                    current = base
            for row in block[2:]:
                if _utf16_len(header) + 1 + _utf16_len(row) > limit:
                    # A single oversized row must still respect the
                    # limit: split the row itself, header repeated
                    # on every piece (or plain-split if even the
                    # header leaves no room).
                    if current is not None and current != header:
                        flush()
                    elif current == header:
                        current = None
                    room = limit - _utf16_len(header) - 1
                    if room < 1:
                        flush()
                        chunks.extend(_split_utf16(row, limit))
                    else:
                        for part in _split_utf16(row, room):
                            chunks.append(f"{header}\n{part}")
                    continue
                candidate = f"{current}\n{row}" if current else f"{header}\n{row}"
                if _utf16_len(candidate) > limit and current not in (None, "", header):
                    if current.endswith("\n" + header):
                        # Don't strand a header with no rows.
                        chunks.append(current[:-(len(header) + 1)])
                        current = None
                    else:
                        flush()
                    current = f"{header}\n{row}"
                else:
                    current = candidate
            continue
        if _utf16_len(piece) > limit:  # oversized fence/line: last resort
            flush()
            chunks.extend(_split_utf16(piece, limit))
            continue
        candidate = piece if current is None else f"{current}\n{piece}"
        if _utf16_len(candidate) > limit and current is not None:
            flush(); current = piece
        else:
            current = candidate
    flush()
    return chunks or [""]


_BUTTON_STYLES = {"primary", "success", "danger", "link"}


def _valid_button_url(url):
    if not isinstance(url, str) or not url or len(url) > 2048:
        return False
    # No whitespace/control characters anywhere (header/markup
    # injection, confusable URLs), no userinfo (https://user:pass@host
    # or https://trusted@evil), https only.
    if any(ord(c) < 0x20 or ord(c) == 0x7F or c in ' <>"\'`\\'
           for c in url):
        return False
    try:
        u = urllib.parse.urlparse(url)
        _ = u.port  # raises on a malformed port
    except Exception:
        return False
    return (u.scheme == "https" and bool(u.hostname)
            and u.username is None and u.password is None)


def rich_buttons_markup(buttons):
    """In-text Rich buttons (<tg-button> rows) appended to Rich markdown.

    Markup follows the official Bot API Rich Message formatting schema:
    <tg-button type="url" url="...">, type="callback_data" data="...",
    type="copy_text" text="...". The "link" style is only valid for
    callback buttons. All attributes/text are HTML-escaped; style is an
    enum; urls https-only. Invalid buttons are skipped, never raw."""
    rows = []
    for row in (buttons or [])[:20]:  # row/cell/text caps
        if not isinstance(row, list):
            continue
        cells = []
        for b in row[:8]:
            if not isinstance(b, dict) or not isinstance(b.get("text"), str) \
                    or not b["text"]:
                continue
            style = b.get("style", "primary")
            if style not in _BUTTON_STYLES:
                style = "primary"
            text = html.escape(b["text"][:64], quote=True)
            if b.get("url"):
                if not _valid_button_url(b["url"]):
                    continue
                if style == "link":
                    style = "primary"
                cells.append(f'<tg-button type="url" style="{style}" '
                             f'url="{html.escape(b["url"], quote=True)}">{text}</tg-button>')
            elif b.get("copy_text"):
                if not isinstance(b["copy_text"], str) \
                        or len(b["copy_text"]) > 256:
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
    """Plain fallback must not show raw <tg-button> markup, but a
    link's URL is content: keep it as "text (url)"."""
    def _button(m):
        attrs, label = m.group(1), m.group(2)
        url_m = re.search(r'url="([^"]*)"', attrs)
        if url_m:
            url = html.unescape(url_m.group(1))
            if _valid_button_url(url) and url not in label:
                return f"{label} ({url})"
        return label
    text = re.sub(r"<tg-button(?=[\s>])([^>]*)>(.*?)</tg-button>",
                  _button, text, flags=re.S)
    text = re.sub(r"</?tg-button-row>", "", text)
    # Markdown links keep their target in plain fallback too.
    def _md_link(m):
        label, url = m.group(1), m.group(2)
        return f"{label} ({url})" if _valid_button_url(url) \
            and url not in label else label
    return re.sub(r"\[([^\]]+)\]\((https://[^)\s]+)\)", _md_link, text)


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
    # <a href="...">label</a> -> "label (url)": the href is content.
    def _anchor(m):
        url = html.unescape(m.group(1))
        label = re.sub(r"<[^>]+>", "", m.group(2)).strip()
        if _valid_button_url(url) and url not in label:
            return f"{label} ({url})" if label else url
        return label
    text = re.sub(r'(?is)<a\s[^>]*href="([^"]*)"[^>]*>(.*?)</a>',
                  _anchor, text)
    text = _strip_button_markup(text)
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln).strip()


def _blocks_to_plain(value):
    """Best-effort plain text from Rich blocks: recursively collect the
    text-bearing fields (text/title/caption/expression/code) in order."""
    parts = []
    def walk(v, depth=0):
        if depth > 20:
            return
        if isinstance(v, str):
            if v.strip():
                parts.append(v.strip())
        elif isinstance(v, list):
            for item in v:
                walk(item, depth + 1)
        elif isinstance(v, dict):
            for key in ("text", "title", "caption", "expression", "code",
                        "summary", "label"):
                if key in v:
                    walk(v[key], depth + 1)
            for key in ("blocks", "items", "rows", "cells", "children",
                        "buttons"):
                if key in v:
                    walk(v[key], depth + 1)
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


def _cancelled_result():
    return {"ok": False, "cancelled": True, "description": "cancelled"}


def _is_definite_format_error(result):
    """True only for a definite format rejection (HTTP 400), the one
    case where an immediate plain fallback / retry-without-reply_to
    cannot duplicate a delivered message. 429, 5xx and ambiguous
    outcomes go back to the caller's retry/park logic untouched.
    A result with no error_code and no ambiguous flag (legacy/test
    doubles; real api() always sets one of them) is a definite
    rejection."""
    if not isinstance(result, dict) or result.get("ok"):
        return False
    if result.get("ambiguous") or result.get("transient"):
        return False
    code = result.get("error_code")
    return code == 400 or code is None


def send_text(chat_id, text, thread=None, reply_to=None, rich=False, buttons=None,
              rich_buttons=None, progress=None, on_progress=None,
              rich_html=None, rich_blocks=None, should_cancel=None,
              business_connection_id=None):
    """Send (chunked) text. progress={"chunks_sent": n,
    "fallback_pieces_sent": m, "fallback_active": bool} is mutated and
    on_progress() called after each chunk AND each Rich-fallback piece
    so retries resume exactly where delivery stopped (a retry after a
    partial fallback continues the fallback; it never re-attempts the
    Rich send). should_cancel() is checked before EVERY api() call --
    chunk, fallback piece, and retry-without-reply_to -- so /cancel
    stops a multi-chunk send between units. Stops at the first failed
    unit and returns that result (incl. 429 retry_after)."""
    if buttons and (rich_html or rich_blocks or rich_buttons):
        # Never silently drop one of the two: explicit validation error.
        raise ValueError("buttons cannot be combined with rich_html/"
                         "rich_blocks/rich_buttons; use rich_buttons "
                         "for Rich messages")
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
        raw_sent = progress.get("chunks_sent")
        sent = min(raw_sent if isinstance(raw_sent, int)
                   and not isinstance(raw_sent, bool) and raw_sent > 0 else 0,
                   len(chunks))
    def _save():
        if isinstance(progress, dict) and on_progress:
            on_progress()
    def _cancelled():
        try:
            return bool(should_cancel and should_cancel())
        except Exception:
            return False
    last = {"ok": True, "result": {}}
    for idx in range(sent, len(chunks)):
        chunk = chunks[idx]
        # Resume an interrupted Rich fallback for this chunk: do not
        # re-attempt Rich (it already failed definitively) and do not
        # resend fallback pieces already delivered.
        resume_fallback = bool(
            use_rich and (rich_html or rich_blocks)
            and isinstance(progress, dict)
            and progress.get("fallback_active") is True)
        if use_rich and not resume_fallback:
            if _cancelled():
                return _cancelled_result()
            rich_payload = {"chat_id": chat_id,
                    **({"business_connection_id": business_connection_id}
                       if business_connection_id else {}),
                    **({"message_thread_id": thread} if thread else {}),
                    "rich_message": ({"html": rich_html, "is_rtl": bool(CFG.get("rich_rtl"))}
                                     if rich_html else
                                     {"blocks": rich_blocks, "is_rtl": bool(CFG.get("rich_rtl"))}
                                     if rich_blocks else
                                     {"markdown": chunk, "is_rtl": bool(CFG.get("rich_rtl"))})}
            if reply_to and idx == 0:
                rich_payload["reply_parameters"] = {"message_id": reply_to}
            with _delivery_intent.operation(f"text:chunk:{idx}:rich"):
                r = api("sendRichMessage", rich_payload)
            if r.get("ok"):
                last = r
                if isinstance(progress, dict):
                    progress["chunks_sent"] = idx + 1
                    progress["fallback_active"] = False
                    progress["fallback_pieces_sent"] = 0
                    _save()
                continue
            if not _is_definite_format_error(r):
                # 429 / 5xx / ambiguous / permanent: no immediate
                # fallback (it could duplicate or ignore retry_after).
                return r
            if not (rich_html or rich_blocks):
                chunk = _strip_button_markup(chunk)
                # fall through to the plain send below
            else:
                resume_fallback = True
                if isinstance(progress, dict):
                    progress["fallback_active"] = True
                    progress.setdefault("fallback_pieces_sent", 0)
                    _save()  # record fallback mode BEFORE piece 1
        if use_rich and (rich_html or rich_blocks) and resume_fallback:
            # Plain fallback, markup stripped. With no accompanying
            # text, derive it from the HTML/blocks; never send "…"
            # in place of real content -- fail so the caller parks it.
            plain = text.strip() or (_html_to_plain(rich_html)
                                     if rich_html
                                     else _blocks_to_plain(rich_blocks))
            if not plain:
                return {"ok": False,
                        "description": "rich send failed and no "
                        "plain-text fallback could be extracted"}
            pieces = _chunk_text(_strip_button_markup(plain))
            done = 0
            if isinstance(progress, dict):
                raw_done = progress.get("fallback_pieces_sent")
                done = min(raw_done if isinstance(raw_done, int)
                           and not isinstance(raw_done, bool)
                           and raw_done > 0 else 0, len(pieces))
            last = {"ok": True, "result": {}}
            for piece_idx in range(done, len(pieces)):
                if _cancelled():
                    return _cancelled_result()
                p = {"chat_id": chat_id, "text": pieces[piece_idx],
                     **({"business_connection_id": business_connection_id}
                        if business_connection_id else {}),
                     "link_preview_options": {"is_disabled": True}}
                if thread: p["message_thread_id"] = thread
                if reply_to and idx == 0 and piece_idx == 0:
                    p["reply_parameters"] = {"message_id": reply_to}
                with _delivery_intent.operation(f"text:chunk:{idx}:fallback:{piece_idx}"):
                    last = api("sendMessage", p)
                if not last.get("ok"):
                    if reply_to and idx == 0 and piece_idx == 0 \
                            and _is_definite_format_error(last):
                        if _cancelled():
                            return _cancelled_result()
                        p.pop("reply_parameters", None)
                        with _delivery_intent.operation(f"text:chunk:{idx}:fallback:{piece_idx}:without-reply"):
                            last = api("sendMessage", p)
                    if not last.get("ok"):
                        return last
                if isinstance(progress, dict):
                    progress["fallback_pieces_sent"] = piece_idx + 1
                    _save()
            if isinstance(progress, dict):
                progress["chunks_sent"] = idx + 1
                progress["fallback_active"] = False
                progress["fallback_pieces_sent"] = 0
                _save()
            continue
        if _cancelled():
            return _cancelled_result()
        payload = {"chat_id": chat_id, "text": chunk,
                   **({"business_connection_id": business_connection_id}
                      if business_connection_id else {}),
                   "link_preview_options": {"is_disabled": True}}
        if thread: payload["message_thread_id"] = thread
        if reply_to and idx == 0:  # reply_parameters on first chunk only
            payload["reply_parameters"] = {"message_id": reply_to}
        if buttons and idx == len(chunks) - 1:
            safe = _safe_inline_keyboard(buttons)
            if safe:
                payload["reply_markup"] = {"inline_keyboard": safe}
        with _delivery_intent.operation(f"text:chunk:{idx}:plain"):
            last = api("sendMessage", payload)
        if not last.get("ok") and reply_to and idx == 0 \
                and _is_definite_format_error(last):
            # Only a definite rejection (e.g. reply target deleted)
            # may retry immediately without reply_to; 429/5xx/
            # ambiguous must not (duplicate / retry_after).
            if _cancelled():
                return _cancelled_result()
            payload.pop("reply_parameters", None)
            with _delivery_intent.operation(f"text:chunk:{idx}:plain:without-reply"):
                last = api("sendMessage", payload)
        if not last.get("ok"):
            return last
        if isinstance(progress, dict):
            progress["chunks_sent"] = idx + 1
            _save()
    return last


_DENIED_BASENAMES = {"config.json", ".env", "history.jsonl", "state.json",
                     "thinking.json", "daemon.log", "cancelled.json",
                     "drafts.json", "daemon.py", "queue_wake.py",
                     "daemon.instance.lock", "daemon.pid", "heartbeat",
                     "status.json", "keepalive.log",
                     "cancelled.json.corrupt_marker", "claims.lock"}
_DENIED_SUFFIXES = {".log", ".key", ".pem", ".p12", ".pfx", ".lock"}
_WINDOWS_RESERVED = {"con", "prn", "aux", "nul"} | \
    {f"com{i}" for i in range(1, 10)} | {f"lpt{i}" for i in range(1, 10)}
_CAPTION_PARSE_MODES = {"HTML", "MarkdownV2", "Markdown"}


def _windows_path_hazard(raw):
    """Windows-only path tricks, rejected on every platform so a
    reply written on Linux cannot exfiltrate on a Windows daemon:
    ADS (file.txt:stream), trailing dot/space (config.json. / "x "),
    reserved device names (CON, NUL.txt), control characters.
    A drive-letter colon (C:\\...) is the one legal colon."""
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in raw):
        return True
    parts = re.split(r"[\\/]+", raw)
    for i, part in enumerate(parts):
        if not part or part in (".", ".."):
            continue
        if i == 0 and re.fullmatch(r"[A-Za-z]:", part):
            continue  # drive letter
        if ":" in part:  # ADS or stray drive syntax
            return True
        if part != part.rstrip(". "):
            return True  # trailing dot/space: Windows strips them
        if part.split(".")[0].casefold() in _WINDOWS_RESERVED:
            return True
    return False


def _attachment_denied(path):
    """Denylist on the RESOLVED path, case-insensitively (Windows
    filesystems fold case: CONFIG.JSON is config.json there)."""
    name = path.name.casefold()
    if name in _DENIED_BASENAMES or name.startswith(".env") \
            or name.startswith("cancelled.json.corrupt") \
            or Path(name).suffix in _DENIED_SUFFIXES:
        return True
    # Backup / rotation / quarantine variants of protected files, and
    # well-known credential filenames, wherever they were copied.
    if name.endswith((".bak", ".orig", ".save", "~")) \
            or ".corrupt" in name \
            or re.fullmatch(r".*\.log\.\d+", name) \
            or name in ("id_rsa", "id_ed25519", "id_ecdsa", "id_dsa",
                        "credentials.json", "credentials", ".netrc",
                        "authorized_keys") \
            or name.startswith(("config.json.", "history.jsonl.",
                                "state.json.", "daemon.log.")):
        return True
    return any(part.casefold() in ("queue", ".git") for part in path.parts)


def _protected_inodes():
    """(st_dev, st_ino) of bridge state/config files, so a hardlink
    aliasing one of them into the outbox is refused by identity,
    not by name."""
    out = set()
    for name in ("config.json", ".env", "history.jsonl", "state.json",
                 "thinking.json", "cancelled.json", "drafts.json",
                 "daemon.py", "daemon.log"):
        try:
            st = (BRIDGE / name).stat()
            out.add((st.st_dev, st.st_ino))
        except Exception:
            pass
    try:
        st = CONFIG_PATH.stat()
        out.add((st.st_dev, st.st_ino))
    except Exception:
        pass
    return out


def _check_attachment_stat(st):
    """Identity checks on a stat result (validate-time and, crucially,
    again on the opened fd). Returns an error string or None."""
    if not stat.S_ISREG(st.st_mode):
        return "attachment is not a regular file; blocked"
    if (st.st_dev, st.st_ino) in _protected_inodes():
        return "attachment is a hardlink to a protected bridge file; blocked"
    if st.st_nlink > 1 and not CFG.get("allow_hardlinked_attachments"):
        return ("attachment has multiple hardlinks; blocked "
                "(set allow_hardlinked_attachments to permit)")
    if st.st_size > CFG["max_upload_mb"] * 1024 * 1024:
        return "file over upload limit"
    return None


def validate_attachment_path(file_path):
    """Return (resolved_path, None) or (None, error). Symlink-resolved
    path must stay under attachment_root; a RELATIVE path is resolved
    against attachment_root (never the daemon CWD). Bridge
    state/config/queue files, key material and Windows path tricks
    are hard-denied even if attachment_root points at the bridge dir.
    NOTE: this is only the first gate -- send_file re-checks identity
    on the opened fd, so swapping the file after validation (TOCTOU)
    does not help."""
    if not isinstance(file_path, str) or not file_path.strip():
        return None, "attachment file_path missing"
    if _windows_path_hazard(file_path):
        return None, "attachment path uses a blocked Windows path form"
    try:
        root = ATTACHMENT_ROOT.resolve()
        raw = Path(file_path).expanduser()
        if not raw.is_absolute():
            raw = root / raw
        p = raw.resolve()
        p.relative_to(root)
    except Exception:
        return None, "attachment outside attachment_root blocked"
    if _attachment_denied(p):
        return None, "attachment is a protected bridge file; blocked"
    try:
        st = p.stat()
    except Exception:
        return None, "file not found"
    err = _check_attachment_stat(st)
    if err:
        return None, err
    return p, None


def _windows_final_path_from_handle(handle):
    """Return a normalized DOS/UNC path for a native Windows HANDLE."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    get_final = kernel32.GetFinalPathNameByHandleW
    get_final.argtypes = [wintypes.HANDLE, wintypes.LPWSTR,
                          wintypes.DWORD, wintypes.DWORD]
    get_final.restype = wintypes.DWORD
    buf = ctypes.create_unicode_buffer(32768)
    length = get_final(handle, buf, len(buf), 0)
    if not length:
        raise ctypes.WinError(ctypes.get_last_error())
    if length >= len(buf):
        raise OSError("opened path exceeds Windows path buffer limit")
    final = buf.value
    if final.startswith("\\\\?\\UNC\\"):
        final = "\\\\" + final[8:]
    elif final.startswith("\\\\?\\"):
        final = final[4:]
    return final


def _windows_final_path_for_fd(fd):
    """Resolve the final path from the opened Windows file descriptor."""
    if os.name != "nt":
        raise OSError("Windows handle-path lookup is available only on Windows")
    import msvcrt
    import ntpath
    from ctypes import wintypes
    handle = wintypes.HANDLE(msvcrt.get_osfhandle(fd))
    return ntpath.normpath(_windows_final_path_from_handle(handle))


def _windows_final_path_for_path(path):
    """Resolve a directory path through a handle so 8.3/long-name aliases
    are compared in the same canonical namespace as the opened file handle.
    Junctions are followed by CreateFileW; the returned directory target,
    not the textual input, becomes the attachment-root trust anchor.
    """
    if os.name != "nt":
        raise OSError("Windows path-handle lookup is available only on Windows")
    import ctypes
    import ntpath
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel32.CreateFileW
    create_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                            wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                            wintypes.HANDLE]
    create_file.restype = wintypes.HANDLE
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = [wintypes.HANDLE]
    close_handle.restype = wintypes.BOOL
    handle = create_file(str(path), 0, 0x1 | 0x2 | 0x4, None, 3,
                         0x02000000, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ntpath.normpath(_windows_final_path_from_handle(handle))
    finally:
        close_handle(handle)

def _windows_path_is_within_root(final_path, root_path):
    """Windows case-insensitive, separator-aware path containment."""
    import ntpath
    try:
        final = ntpath.normcase(ntpath.normpath(str(final_path)))
        root = ntpath.normcase(ntpath.normpath(str(root_path)))
        return ntpath.commonpath([root, final]) == root
    except (OSError, ValueError):
        return False


def _validate_windows_attachment_handle(fd, st):
    """Validate path confinement and denylist against the opened handle."""
    attrs = getattr(st, "st_file_attributes", 0)
    if attrs & 0x400:  # FILE_ATTRIBUTE_REPARSE_POINT
        raise ValueError("attachment is a reparse point; blocked")
    final_text = _windows_final_path_for_fd(fd)
    root_text = _windows_final_path_for_path(ATTACHMENT_ROOT)
    if not _windows_path_is_within_root(final_text, root_text):
        raise ValueError("attachment outside attachment_root blocked")
    final = Path(final_text)
    if _attachment_denied(final):
        raise ValueError("attachment is a protected bridge file; blocked")
    return final


def _open_attachment(p):
    """Open and validate the exact file object that will be uploaded.

    POSIX uses O_NOFOLLOW/O_NONBLOCK, then checks the opened descriptor's
    identity and (where available) /proc/self/fd final path. Windows uses
    GetFinalPathNameByHandleW on the opened descriptor, not realpath(path),
    so a path/junction swap cannot make the check inspect a different object.
    """
    flags = os.O_RDONLY
    if os.name != "nt":
        flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(p, flags)
    try:
        st = os.fstat(fd)
        err = _check_attachment_stat(st)
        if err:
            raise ValueError(err)
        if os.name == "nt":
            _validate_windows_attachment_handle(fd, st)
        elif os.path.isdir("/proc/self/fd"):
            final_raw = os.readlink(f"/proc/self/fd/{fd}")
            if final_raw.endswith(" (deleted)"):
                raise ValueError("attachment vanished before upload")
            final = Path(final_raw)
            try:
                final.relative_to(ATTACHMENT_ROOT.resolve())
            except Exception:
                raise ValueError(
                    "attachment outside attachment_root blocked")
            if _attachment_denied(final):
                raise ValueError(
                    "attachment is a protected bridge file; blocked")
        return os.fdopen(fd, "rb"), st.st_size
    except BaseException:
        os.close(fd)
        raise


def _truncate_caption(caption, limit=1024):
    """Caption cap is in UTF-16 units (Telegram's measure)."""
    if not caption or _utf16_len(caption) <= limit:
        return caption
    cut = _split_utf16(caption, limit)[0]
    cut = re.sub(r"&[#A-Za-z0-9]*$", "", cut)  # partial HTML entity
    return cut.rstrip()


def send_file(chat_id, kind, file_path, caption=None, thread=None,
              caption_parse_mode=None, should_cancel=None,
              business_connection_id=None):
    if caption is not None and not isinstance(caption, str):
        return {"ok": False, "description": "caption must be a string"}
    if caption_parse_mode is not None \
            and caption_parse_mode not in _CAPTION_PARSE_MODES:
        return {"ok": False,
                "description": f"invalid caption_parse_mode "
                               f"{caption_parse_mode!r}"}
    owned_descriptor = (file_path.get("_daemon_owned")
                        if isinstance(file_path, dict) else None)
    if owned_descriptor is not None:
        try:
            fh, size, owned_name = outbox_store.open_stream(
                owned_descriptor, QUEUE, _storage_key())
            p = Path(owned_name)
        except Exception as e:
            return {"ok": False, "description": scrub(str(e))[:150]}
    else:
        p, err = validate_attachment_path(file_path)
        if err:
            return {"ok": False, "description": err}
        # Safe-open (fd identity re-checked), then size from the fd;
        # stream at most that many bytes so a growing/swapped file cannot
        # break Content-Length or the cap.
        try:
            fh, size = _open_attachment(p)
        except Exception as e:
            return {"ok": False, "description": scrub(str(e))[:150]}
    if should_cancel and should_cancel():
        fh.close()
        return _cancelled_result()
    if size > CFG["max_upload_mb"] * 1024 * 1024:
        fh.close()
        return {"ok": False, "description": "file over upload limit"}
    if should_cancel and should_cancel():
        fh.close()
        return _cancelled_result()
    method = {"photo": "sendPhoto", "video": "sendVideo", "voice": "sendVoice",
              "audio": "sendAudio", "animation": "sendAnimation",
              "sticker": "sendSticker", "video_note": "sendVideoNote"}.get(kind, "sendDocument")
    field = {"photo": "photo", "video": "video", "voice": "voice",
             "audio": "audio", "animation": "animation",
             "sticker": "sticker", "video_note": "video_note"}.get(kind, "document")
    boundary = uuid.uuid4().hex
    safe_name = re.sub(r'[^\w.\- ]', "_", scrub(p.name)).strip() or "file"
    parts = []
    def add(name, value):
        # Central outbound scrubbing covers multipart text fields too
        # (caption, ids, parse_mode, ...), not only JSON payloads:
        # a caption must not exfiltrate the bot token (Finding A).
        value = scrub(str(value))
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; "
                     f'name="{name}"\r\n\r\n{value}\r\n'.encode())
    add("chat_id", str(chat_id))
    if business_connection_id:
        add("business_connection_id", str(business_connection_id))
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
                "copy","forward","pin","unpin","chat_action","rich_draft","message_draft","media_group",
                "approve_join","decline_join","edit_reply_markup"}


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


def _valid_file_id(v):
    return (isinstance(v, str) and 1 <= len(v) <= 512
            and not any(c.isspace() or ord(c) < 0x20 for c in v))


def _validate_caption_entities(v, label="caption_entities"):
    if v is None:
        return
    if not isinstance(v, list) or len(v) > 100:
        raise ValueError(f"{label} must be a list of at most 100 entities")
    for e in v:
        if not isinstance(e, dict) or not isinstance(e.get("type"), str) \
                or not e["type"]:
            raise ValueError(f"{label} entries need a string type")
        for k in ("offset", "length"):
            if not isinstance(e.get(k), int) or isinstance(e.get(k), bool) \
                    or e[k] < 0:
                raise ValueError(f"{label}.{k} must be a non-negative integer")


def _validate_poll_options(opts):
    if not isinstance(opts, list) or not (2 <= len(opts) <= 12):
        raise ValueError("poll 'options' must be a list of 2-12 options")
    out = []
    for o in opts:
        text = o if isinstance(o, str) else \
            o.get("text") if isinstance(o, dict) else None
        if not isinstance(text, str) or not text or len(text) > 100:
            raise ValueError("poll options need text of 1-100 chars")
        out.append(o if isinstance(o, dict) else {"text": o})
    return out


def do_action(chat_id, thread, req, act, should_cancel=None,
              business_connection_id=None):
    """All Telegram output types worker can request via reply/outbound actions.
    Missing/invalid fields raise ValueError (caught per-file by the delivery
    loop); a target chat outside the allowlist is refused, never sent."""
    if not isinstance(act, dict):
        raise ValueError("action must be an object")
    t = act.get("type")
    if t not in ACTION_TYPES:
        raise ValueError(f"unknown action {t!r}")
    target = act.get("chat_id") if act.get("chat_id") is not None else chat_id
    inline_mid = act.get("inline_message_id")
    if inline_mid is not None and not (
            isinstance(inline_mid, str) and 1 <= len(inline_mid) <= 512
            and not any(c.isspace() or ord(c) < 0x20 for c in inline_mid)):
        raise ValueError("inline_message_id must be a non-empty string")
    # Inline-message edits address the message by inline_message_id
    # alone (no chat exists to allowlist; the callback that produced
    # it was already gated on an allowlisted user). Join approve/
    # decline may target the chat_join_request's own chat even when
    # that group is not (yet) in allowed_chat_ids -- the request was
    # queued only for an allowlisted user/chat, and approving joins
    # to it is the whole point of queueing it.
    join_own_chat = t in ("approve_join", "decline_join") and req \
        and target is not None and target == req.get("chat_id") \
        and req.get("kind") == "chat_join_request"
    if not (inline_mid and t in ("edit", "edit_caption",
                                  "edit_reply_markup")) \
            and not join_own_chat and not chat_allowed(target):
        return {"ok": False, "description": f"chat {target} not in outbound allowlist; blocked"}
    base = {"chat_id": target}
    bcid = act.get("business_connection_id") or business_connection_id \
        or (req or {}).get("business_connection_id")
    if bcid:
        if not isinstance(bcid, str) or len(bcid) > 512:
            raise ValueError("business_connection_id must be a string")
        base["business_connection_id"] = bcid
    def _api(method, payload=None, **kw):
        # /cancel is honoured before EVERY action api() call.
        if should_cancel and should_cancel():
            return _cancelled_result()
        return api(method, payload, **kw)
    if thread and t not in ("reaction", "edit", "delete", "pin", "unpin"):
        base["message_thread_id"] = thread
    if t in ("photo","video","voice","audio","document","animation","sticker","video_note"):
        if act.get("file_id"):
            if not _valid_file_id(act["file_id"]):
                raise ValueError("file_id must be a non-empty string")
            if act.get("caption") is not None \
                    and not isinstance(act["caption"], str):
                raise ValueError("caption must be a string")
            if act.get("caption_parse_mode") is not None \
                    and act["caption_parse_mode"] not in _CAPTION_PARSE_MODES:
                raise ValueError("invalid caption_parse_mode")
            _validate_caption_entities(act.get("caption_entities"))
            m = {"photo":"sendPhoto","video":"sendVideo","voice":"sendVoice","audio":"sendAudio",
                 "document":"sendDocument","animation":"sendAnimation","sticker":"sendSticker",
                 "video_note":"sendVideoNote"}[t]
            payload = {**base, t: act["file_id"]}
            if act.get("caption"):
                payload["caption"] = _truncate_caption(act["caption"])
                if act.get("caption_parse_mode"):
                    payload["parse_mode"] = act["caption_parse_mode"]
                if act.get("caption_entities"):
                    payload["caption_entities"] = act["caption_entities"]
            return _api(m, payload)
        return send_file(base["chat_id"], t, _req(act, "file_path") if not act.get("path") else act["path"],
                         act.get("caption"), thread, act.get("caption_parse_mode"),
                         should_cancel=should_cancel,
                         business_connection_id=base.get("business_connection_id"))
    if t == "text":
        if not isinstance(act.get("text", ""), str):
            raise ValueError("text action 'text' must be a string")
        if len(act.get("text", "")) > 30000:
            raise ValueError("text action text over 30000 chars; split it")
        return send_text(base["chat_id"], act.get("text",""), thread,
                         act.get("reply_to"), rich=bool(act.get("rich")),
                         buttons=act.get("buttons"),
                         rich_buttons=act.get("rich_buttons"),
                         rich_html=act.get("rich_html"),
                         rich_blocks=act.get("rich_blocks"),
                         should_cancel=should_cancel,
                         business_connection_id=base.get("business_connection_id"))
    if t in ("location", "venue"):
        lat, lon = _req_num(act, "latitude"), _req_num(act, "longitude")
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError("latitude/longitude out of range")
        if t == "location":
            return _api("sendLocation", {**base, "latitude": lat,
                                        "longitude": lon})
        return _api("sendVenue", {**base, "latitude": lat, "longitude": lon,
                                 "title": str(_req(act, "title"))[:256],
                                 "address": str(_req(act, "address"))[:256]})
    if t == "contact":
        return _api("sendContact", {**base, "phone_number": str(_req(act, "phone_number")),
                                   "first_name": str(_req(act, "first_name")),
                                   **({"last_name": act["last_name"]} if act.get("last_name") else {})})
    if t == "poll":
        opts = _validate_poll_options(_req(act, "options"))
        question = str(_req(act, "question"))
        if len(question) > 300:
            raise ValueError("poll question over 300 chars")
        return _api("sendPoll", {**base, "question": question,
                                "options": opts,
                                "is_anonymous": bool(act.get("is_anonymous", False)),
                                "allows_multiple_answers": bool(act.get("allows_multiple_answers", False))})
    if t == "dice":
        if act.get("emoji", "🎲") not in ("🎲", "🎯", "🏀", "⚽", "🎳", "🎰"):
            raise ValueError("unsupported dice emoji")
        return _api("sendDice", {**base, "emoji": act.get("emoji", "🎲")})
    if t == "reaction":
        mid = act.get("message_id") or (req or {}).get("message_id")
        if not isinstance(mid, int) or isinstance(mid, bool):
            raise ValueError("reaction needs an integer message_id")
        return _api("setMessageReaction", {**base, "message_id": mid,
                   "reaction": [{"type": "emoji", "emoji": act.get("emoji","👍")}]})
    if t in ("edit", "edit_caption", "edit_reply_markup"):
        # Address either chat_id+message_id or inline_message_id
        # (inline-mode message the bot cannot otherwise reach).
        addr = {"inline_message_id": inline_mid} if inline_mid else {
            "chat_id": base["chat_id"],
            "message_id": _req_int(act, "message_id"),
            **({"business_connection_id": base["business_connection_id"]}
               if base.get("business_connection_id") else {})}
        markup = None
        if act.get("buttons") is not None:
            _validate_buttons(act.get("buttons"), "action.buttons")
            markup = {"inline_keyboard":
                      _safe_inline_keyboard(act.get("buttons"))}
        if t == "edit_reply_markup":
            return _api("editMessageReplyMarkup",
                        {**addr, **({"reply_markup": markup}
                                    if markup else {})})
        if t == "edit_caption":
            _validate_caption_entities(act.get("caption_entities"))
            return _api("editMessageCaption", {
                **addr,
                "caption": _truncate_caption(str(act.get("caption", ""))),
                **({"caption_entities": act["caption_entities"]}
                   if act.get("caption_entities") else {}),
                **({"reply_markup": markup} if markup else {})})
        if act.get("rich_html") or act.get("rich_blocks") or act.get("rich"):
            rm = ({"html": act["rich_html"]} if act.get("rich_html") else
                  {"blocks": act["rich_blocks"]} if act.get("rich_blocks") else
                  {"markdown": str(_req(act, "text"))})
            rm["is_rtl"] = bool(CFG.get("rich_rtl"))
            return _api("editMessageText", {
                **addr, "rich_message": rm,
                **({"reply_markup": markup} if markup else {})})
        if len(str(act.get("text", ""))) > 30000:
            raise ValueError("edit text over 30000 chars")
        payload = {**addr, "text": str(_req(act, "text"))}
        if act.get("parse_mode") in ("HTML", "MarkdownV2", "Markdown"):
            payload["parse_mode"] = act["parse_mode"]
        if markup:
            payload["reply_markup"] = markup
        return _api("editMessageText", payload)
    if t in ("approve_join", "decline_join"):
        # chat_join_request answer: user_id defaults to the queued
        # request's user; query_id (when present) is preserved in the
        # request payload for the worker, the API needs chat+user.
        uid = act.get("user_id") or (req or {}).get("join_user_id") \
            or (req or {}).get("user_id")
        if not isinstance(uid, int) or isinstance(uid, bool):
            raise ValueError(f"{t} needs an integer user_id")
        method = ("approveChatJoinRequest" if t == "approve_join"
                  else "declineChatJoinRequest")
        return _api(method, {"chat_id": target, "user_id": uid})
    if t in ("copy", "forward"):
        from_chat = act.get("from_chat_id") if act.get("from_chat_id") is not None else chat_id
        if not chat_allowed(from_chat):
            return {"ok": False, "description": f"from_chat {from_chat} not in outbound allowlist; blocked"}
        method = "copyMessage" if t == "copy" else "forwardMessage"
        return _api(method, {**base, "from_chat_id": from_chat,
                            "message_id": _req_int(act, "message_id")})
    if t == "delete":
        return _api("deleteMessage", {"chat_id": base["chat_id"],
                                     "message_id": _req_int(act, "message_id")})
    if t == "pin":
        return _api("pinChatMessage", {"chat_id": base["chat_id"],
                                      "message_id": _req_int(act, "message_id")})
    if t == "unpin":
        return _api("unpinChatMessage", {"chat_id": base["chat_id"],
                                        "message_id": act.get("message_id")})
    if t in ("rich_draft", "message_draft"):
        rid = (req or {}).get("id") or str(uuid.uuid4())
        return send_rich_draft(base["chat_id"], thread, rid,
                               str(act.get("text", "")), rich_html=act.get("rich_html"),
                               rich_blocks=act.get("rich_blocks"),
                               should_cancel=should_cancel)
    if t == "media_group":
        items = act.get("items") or act.get("attachments") or []
        if not isinstance(items, list) or not (2 <= len(items) <= 10):
            raise ValueError("media_group needs 2-10 items")
        media = []
        for it in items:
            if not isinstance(it, dict) or not _valid_file_id(it.get("file_id")):
                raise ValueError("media_group items need file_id (upload via attachments first for local files)")
            if it.get("type", "photo") not in ("photo", "video", "audio", "document"):
                raise ValueError("media_group item type unsupported")
            _validate_caption_entities(it.get("caption_entities"))
            media.append({"type": it.get("type", "photo"), "media": it["file_id"],
                          **({"caption": _truncate_caption(str(it["caption"]))} if it.get("caption") else {}),
                          **({"caption_entities": it["caption_entities"]} if it.get("caption_entities") else {})})
        return _api("sendMediaGroup", {**base, "media": media})
    if t == "chat_action":
        if act.get("action", "typing") not in (
                "typing", "upload_photo", "record_video", "upload_video",
                "record_voice", "upload_voice", "upload_document",
                "choose_sticker", "find_location", "record_video_note",
                "upload_video_note"):
            raise ValueError("unsupported chat_action")
        return _api("sendChatAction", {**base, "action": act.get("action","typing")})
    raise ValueError(f"unknown action {t!r}")  # unreachable; ACTION_TYPES gate


DRAFTS_PATH = BRIDGE / "drafts.json"
_DRAFT_MAX_AGE = 3600  # draft previews live ~30s; mappings older than
                       # an hour are stale state, never live generations


def _draft_id_for(rid):
    """31-bit draft id from a full SHA-256 of the rid (the old
    8-hex-digit UUID prefix collided far too easily)."""
    digest = hashlib.sha256(str(rid).encode()).digest()
    return int.from_bytes(digest[:4], "big") & 0x7FFFFFFF or 1


def _draft_key(chat_id, draft_id):
    """Composite key: draft ids are only unique per chat, and the id is
    derived from a UUID prefix, so collisions across chats are possible."""
    return f"{chat_id}:{draft_id}"


def _load_drafts():
    return _load_critical_dict(DRAFTS_PATH, "drafts state")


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
            # No/invalid ts = unknown age = expired (retention must
            # not keep undated state forever).
            if not isinstance(ts, (int, float)) or isinstance(ts, bool) \
                    or now - ts > max_age:
                continue
            kept[k] = v
        if len(kept) != len(m):
            atomic_write(DRAFTS_PATH, kept)
        return len(m) - len(kept)


def send_rich_draft(chat_id, thread, rid, text, rich_html=None, rich_blocks=None,
                    should_cancel=None):
    """sendRichMessageDraft: private chats only, ephemeral 30s preview.
    Final answer must still be sent with sendRichMessage. can_stop shows
    Telegram's native Stop button -> stopped_message_generation update."""
    if not CFG.get("streaming_enabled", True):
        return {"ok": False, "description": "streaming disabled in config"}
    if not chat_allowed(chat_id) or chat_id not in ALLOW_USERS:
        return {"ok": False, "description": "rich drafts are private-chat only and chat not allowlisted"}
    if is_cancelled(rid) or (should_cancel and should_cancel()):
        return _cancelled_result()
    draft_id = _draft_id_for(rid)
    rm = ({"html": rich_html} if rich_html else
          {"blocks": rich_blocks} if rich_blocks else
          {"markdown": (text or "…")[:30000]})
    rm["is_rtl"] = bool(CFG.get("rich_rtl"))
    payload = {"chat_id": chat_id, "draft_id": draft_id, "rich_message": rm,
               "can_stop": bool(CFG.get("draft_can_stop", True))}
    if thread:
        payload["message_thread_id"] = thread
    # Register BEFORE the api() call: a Stop pressed the instant the
    # draft appears must find its mapping. On failure the mapping is
    # removed again (no draft was shown, nothing to stop).
    register_draft(chat_id, draft_id, rid)
    if should_cancel and should_cancel():
        clear_draft_for_request(rid)
        return _cancelled_result()
    r = api("sendRichMessageDraft", payload, timeout=20)
    if not r.get("ok"):
        clear_draft_for_request(rid)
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
        entry = m.get(_draft_key(chat.get("id"), draft_id))
        if entry is None:
            entry = m.get(str(draft_id))  # legacy pre-composite key
        rid = _draft_entry_rid(entry)
    if not rid:
        log(f"stopped generation for unknown draft {draft_id}")
        return False
    # Tombstone FIRST, delete second: a reply landing between the
    # two must already see the cancellation.
    add_cancelled([rid])
    with lock:
        m = _load_drafts()
        m.pop(_draft_key(chat.get("id"), draft_id), None)
        m.pop(str(draft_id), None)
        atomic_write(DRAFTS_PATH, m)
    for sub, name in (("requests", f"{rid}.json"), ("replies", f"{rid}.json"),
                      ("claims", f"{rid}.claim"), ("drafts", f"{rid}.json")):
        (QUEUE / sub / name).unlink(missing_ok=True)
    _delete_request_media(rid)
    clear_thinking(rid)
    log(f"generation stopped by user; cancelled {rid}")
    return True


@_delivery_intent.decorate("draft")
def deliver_draft(path):
    rid = path.stem
    status, data = _load_delivery_file(path)
    if status == "fresh":
        return False  # half-written draft; grace by mtime
    if status != "ok" or is_cancelled(rid) or not isinstance(data, dict):
        path.unlink(missing_ok=True)
        if status in ("corrupt", "too_large"):
            log(f"draft dropped {rid}: {status}")
        return False
    pv = data.get("protocol_version")
    if pv is not None and (not isinstance(pv, int)
                           or isinstance(pv, bool)
                           or pv > PROTOCOL_VERSION):
        path.unlink(missing_ok=True)
        log(f"draft dropped {rid}: unsupported protocol_version {pv!r}")
        return False
    req = load_json(QUEUE / "requests" / f"{rid}.json", {})
    if not isinstance(req, dict):
        req = {}
    if req.get("chat_id") is not None and data.get("chat_id") is not None \
            and data["chat_id"] != req["chat_id"]:
        path.unlink(missing_ok=True)
        log(f"draft dropped {rid}: chat_id differs from request chat")
        return False
    chat_id = data.get("chat_id") or req.get("chat_id")
    thread = data.get("message_thread_id", req.get("message_thread_id"))
    text = data.get("text", "")
    if not isinstance(text, str) or len(text) > 30000:
        path.unlink(missing_ok=True)
        log(f"draft dropped {rid}: invalid/oversized text")
        return False
    try:
        _validate_rich_payload(data, "draft")
    except ValueError as e:
        path.unlink(missing_ok=True)
        log(f"draft dropped {rid}: {e}")
        return False
    # Keep the draft file until the journal has CONFIRMED the send. This
    # lets PREPARED resume after a crash, while IN_FLIGHT is recovered as
    # AMBIGUOUS and parked without sending again.
    r = send_rich_draft(chat_id, thread, rid, text,
                        rich_html=data.get("rich_html"),
                        rich_blocks=data.get("rich_blocks"),
                        should_cancel=lambda: is_cancelled(rid))
    if r.get("ok"):
        path.unlink(missing_ok=True)
        return True
    reason = scrub(str(r.get("description") or "draft delivery failed"))[:160]
    _park_failed(path, rid, reason)
    log(f"draft failed and parked {rid}: {reason}")
    return False


def thinking_map():
    return _load_critical_dict(THINKING, "thinking state")


def set_thinking(rid, chat_id, msg_id, thread=None,
                 business_connection_id=None):
    with thinking_lock, lock:
        m = thinking_map()
        m[rid] = {"chat_id": chat_id, "message_id": msg_id,
                  "thread": thread,
                  **({"business_connection_id": business_connection_id}
                     if business_connection_id else {})}
        atomic_write(THINKING, m)

_typing_active = {}  # rid -> target + delivery/retry state
_typing_thread = None
# Telegram keeps a chat action visible for roughly five seconds and offers
# no cancel. Delay the first action so sub-second Fast Path replies never
# flash typing after the answer; renew before expiry while work is pending.
_TYPING_GRACE_SECONDS = 1.2
_TYPING_RENEW_SECONDS = 4.0
_TYPING_RETRY_BASE_SECONDS = 2.0
_TYPING_RETRY_MAX_SECONDS = 30.0


def _send_typing(chat_id, thread=None, business_connection_id=None):
    """Send one typing action and report Telegram's actual API result.

    The old implementation ignored {ok:false} responses as well as network
    exceptions, so the daemon silently treated rejected actions as success.
    Typing is best-effort, but failure must be observable and retryable.
    """
    payload = {"chat_id": chat_id, "action": "typing"}
    if thread is not None:
        payload["message_thread_id"] = thread
    if business_connection_id:
        payload["business_connection_id"] = business_connection_id
    try:
        result = api("sendChatAction", payload, timeout=10)
    except Exception as e:
        result = {"ok": False,
                  "description": f"{type(e).__name__}: {scrub(str(e))[:120]}"}
    if not isinstance(result, dict):
        result = {"ok": False, "description": "invalid Telegram API response"}
    if result.get("ok") is not True:
        code = result.get("error_code")
        detail = scrub(str(result.get("description") or
                            "Telegram rejected sendChatAction"))[:160]
        log(f"typing action failed (code={code}): {detail}")
        return False, result
    return True, result


def _typing_due_targets(now=None):
    """Return chat targets due for a typing action.

    Failed API attempts use bounded backoff. An in-flight target is never
    submitted twice, and queued replies are removed before another action
    can be sent.
    """
    now = time.monotonic() if now is None else now
    due = {}
    with thinking_lock:
        for rid, state in list(_typing_active.items()):
            if (QUEUE / "replies" / f"{rid}.json").exists():
                _typing_active.pop(rid, None)
                continue
            if state.get("in_flight"):
                continue
            if now - state["since"] < _TYPING_GRACE_SECONDS:
                continue
            if now < state.get("next_try", 0):
                continue
            last_sent = state.get("last_sent")
            if last_sent is not None and \
                    now - last_sent < _TYPING_RENEW_SECONDS:
                continue
            key = (state["chat_id"], state.get("thread"),
                   state.get("bcid"))
            due.setdefault(key, []).append(rid)
    return due


def _typing_renew_once(now=None):
    """Perform one renewal pass; split out for deterministic regression tests."""
    now = time.monotonic() if now is None else now
    attempted = 0
    for (chat_id, thread, bcid), rids in _typing_due_targets(now).items():
        with thinking_lock:
            live = [rid for rid in rids
                    if rid in _typing_active
                    and not (QUEUE / "replies" / f"{rid}.json").exists()]
            for rid in live:
                _typing_active[rid]["in_flight"] = True
        if not live:
            continue

        ok, result = _send_typing(chat_id, thread, bcid)
        finished = time.monotonic()
        params = result.get("parameters") if isinstance(result, dict) else None
        retry_after = params.get("retry_after") if isinstance(params, dict) else None
        if retry_after is None and isinstance(result, dict):
            retry_after = result.get("retry_after")
        if (isinstance(retry_after, (int, float))
                and not isinstance(retry_after, bool) and retry_after > 0):
            retry_delay = min(60.0, max(1.0, float(retry_after) + 1.0))
        else:
            retry_delay = None

        with thinking_lock:
            for rid in live:
                state = _typing_active.get(rid)
                if state is None:
                    continue
                state["in_flight"] = False
                if ok:
                    # Only a confirmed Telegram success advances last_sent.
                    state["last_sent"] = finished
                    state["failures"] = 0
                    state["next_try"] = 0.0
                else:
                    failures = int(state.get("failures", 0)) + 1
                    state["failures"] = failures
                    delay = (retry_delay if retry_delay is not None else
                             min(_TYPING_RETRY_MAX_SECONDS,
                                 _TYPING_RETRY_BASE_SECONDS *
                                 (2 ** min(failures - 1, 4))))
                    state["next_try"] = finished + delay
        attempted += 1
    return attempted


def _typing_renewal_loop():
    while True:
        try:
            time.sleep(0.25)
            _typing_renew_once()
        except Exception as e:
            # One malformed state entry, transient filesystem issue, or
            # scheduler sleep error must not kill the renewal thread.
            log("typing renewal loop recovered from "
                f"{type(e).__name__}: {scrub(str(e))[:120]}")


def _ensure_typing_thread():
    """Start/restart the renewal thread if it is absent or has died."""
    global _typing_thread
    with thinking_lock:
        if _typing_thread is not None and _typing_thread.is_alive():
            return True
        thread = threading.Thread(target=_typing_renewal_loop, daemon=True,
                                  name="typing-renewal")
        _typing_thread = thread
        try:
            thread.start()
            return True
        except Exception as e:
            _typing_thread = None
            log("could not start typing renewal thread: "
                f"{type(e).__name__}: {scrub(str(e))[:120]}")
            return False

def send_thinking(rid, chat_id, thread=None, business_connection_id=None):
    # One shared indicator per chat+thread+business connection.
    # Notifications never post a thinking indicator.
    indicator = CFG.get("thinking_indicator", "typing")
    if indicator == "off":
        return
    if indicator == "typing":
        with thinking_lock:
            _typing_active[rid] = {
                "chat_id": chat_id, "thread": thread,
                "bcid": business_connection_id,
                "since": time.monotonic(), "last_sent": None,
                "next_try": 0.0, "failures": 0, "in_flight": False}
        # Always check liveness, not a one-way boolean: if the previous
        # renewal thread died, the next request must be able to restart it.
        _ensure_typing_thread()
        return
    with thinking_lock:
        for info in thinking_map().values():
            if info.get("chat_id") == chat_id and info.get("thread") == thread \
                    and info.get("business_connection_id") == business_connection_id:
                set_thinking(rid, chat_id, info["message_id"], thread,
                             business_connection_id)
                return
        r = send_text(chat_id, CFG["thinking_text"], thread,
                      business_connection_id=business_connection_id)
        result = r.get("result") if isinstance(r, dict) else None
        if r and r.get("ok") and isinstance(result, dict) \
                and isinstance(result.get("message_id"), int):
            set_thinking(rid, chat_id, result["message_id"], thread,
                         business_connection_id)


def clear_thinking(rid):
    with thinking_lock:
        _typing_active.pop(rid, None)
    with thinking_lock, lock:
        m = thinking_map(); info = m.pop(rid, None)
        shared = info and any(v.get("message_id") == info.get("message_id")
                              and v.get("chat_id") == info.get("chat_id")
                              for v in m.values())
        atomic_write(THINKING, m)
    if info and not shared:
        api("deleteMessage", {"chat_id": info["chat_id"],
                              "message_id": info["message_id"],
                              **({"business_connection_id":
                                  info["business_connection_id"]}
                                 if info.get("business_connection_id")
                                 else {})}, timeout=15)


_HISTORY_MAX_LINES = 5000


def _history_storage_enabled():
    return bool(CFG.get("storage_encryption_enabled", False))


def _history_read_bytes():
    """Read authenticated history or migrate legacy plaintext atomically."""
    try:
        raw = _read_bytes_with_retry(HISTORY)
    except FileNotFoundError:
        return b""
    if not _history_storage_enabled():
        return raw
    plain = storage_crypto.open_sealed(raw, _storage_key(), "history-jsonl")
    if plain is None:
        raw.decode("utf-8")  # reject malformed legacy bytes before replacement
        _history_write_bytes(raw)
        return raw
    return plain


def _history_write_bytes(plain):
    payload = (storage_crypto.seal(plain, _storage_key(), "history-jsonl")
               if _history_storage_enabled() else plain)
    storage_crypto.atomic_replace_bytes(HISTORY, payload, mode=0o600)


def _history_tail_lines(n, chat_id, thread):
    """Read the tail of plaintext history; encrypted history is a bounded
    1MiB blob and is decrypted in full before filtering."""
    if _history_storage_enabled():
        try:
            return _history_read_bytes().decode("utf-8", errors="replace").splitlines()
        except FileNotFoundError:
            return []
    try:
        size = HISTORY.stat().st_size
    except OSError:
        return []
    window = 65536
    while True:
        start = max(0, size - window)
        for delay in _REPLACE_RETRY_DELAYS:
            try:
                with open(HISTORY, "rb") as f:
                    f.seek(start)
                    raw = f.read()
                break
            except PermissionError:
                time.sleep(delay)
        else:
            with open(HISTORY, "rb") as f:
                f.seek(start)
                raw = f.read()
        text = raw.decode("utf-8", errors="replace")
        lines = text.splitlines()
        if start > 0 and lines:
            lines = lines[1:]
        if start == 0:
            return lines
        matches = 0
        for x in lines:
            try:
                e = json.loads(x)
            except Exception:
                continue
            if isinstance(e, dict) and e.get("chat_id") == chat_id \
                    and e.get("thread") == thread:
                matches += 1
        if matches >= n:
            return lines
        window *= 4

def history_tail(n=None, chat_id=None, thread=None):
    """Exact chat AND thread matching: thread=None returns only
    no-topic history (topic entries never leak into the main
    conversation, and vice versa). chat_id=None (chat-less update)
    means NO history. history_limit 0 means NO history."""
    if n is None:
        n = CFG.get("history_limit", 4)
    if not isinstance(n, int) or isinstance(n, bool) or n <= 0 or chat_id is None:
        return []
    try:
        out = []
        with _history_lock:
            lines = _history_tail_lines(n, chat_id, thread)
        for x in lines:
            if not x.strip(): continue
            try:
                e = json.loads(x)
            except Exception:
                continue
            if not isinstance(e, dict): continue  # one bad line, not all
            if e.get("chat_id") != chat_id: continue
            if e.get("thread") != thread: continue
            out.append({"role": e.get("role"), "text": e.get("text")})
        return out[-n:]
    except Exception:
        return []


def _rewrite_history(lines):
    """Atomically replace history. Plaintext retains the original Windows
    sharing-violation retry path; encrypted mode seals before atomic rename."""
    payload = "\n".join(lines) + ("\n" if lines else "")
    if _history_storage_enabled():
        _history_write_bytes(payload.encode("utf-8"))
        return
    tmp = None
    try:
        candidate = HISTORY.with_name(f".history.{uuid.uuid4().hex[:8]}.tmp")
        fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        tmp = candidate
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush(); os.fsync(f.fileno())
        _replace_with_retry(tmp, HISTORY)
        tmp = None
        try:
            _fsync_dir(HISTORY.parent)
        except Exception:
            pass
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)

def history_add(role, text, chat_id=None, thread=None):
    try:
        with _history_lock:
            _history_add_locked(role, text, chat_id, thread)
    except Exception as e:
        _history_note_failure(e)


def _history_add_locked(role, text, chat_id=None, thread=None):
    try:
        cap = CFG.get("history_char_cap", 600)
        # history_limit=0 or history_char_cap=0 means store NOTHING
        # (not "store it but never show it").
        if CFG.get("history_limit", 4) == 0 or cap == 0:
            return
        if not isinstance(cap, int) or isinstance(cap, bool) or cap < 0:
            cap = 600
        # Scrub BEFORE truncating: truncating first can cut a secret
        # in half so the scrub patterns no longer match it.
        line = json.dumps({"ts": int(time.time()), "role": role,
                           "text": scrub(text or "")[:cap],
                           "chat_id": chat_id, "thread": thread},
                          ensure_ascii=False) + "\n"
        if _history_storage_enabled():
            # Authenticated encryption cannot safely append in place.
            combined = _history_read_bytes() + line.encode("utf-8")
            if len(combined) > 1024 * 1024:
                lines = combined.decode("utf-8", errors="replace").splitlines()
                if len(lines) > _HISTORY_MAX_LINES:
                    combined = ("\n".join(
                        lines[-(_HISTORY_MAX_LINES // 2):]) + "\n").encode("utf-8")
            _history_write_bytes(combined)
        else:
            # Preserve the legacy append path and its bounded Windows read
            # retry semantics when encryption is disabled.
            fd = os.open(HISTORY, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(line)
            os.chmod(HISTORY, 0o600)
            if HISTORY.stat().st_size > 1024 * 1024:
                lines = _read_text_with_retry(HISTORY, errors="replace").splitlines()
                if len(lines) > _HISTORY_MAX_LINES:
                    _rewrite_history(lines[-(_HISTORY_MAX_LINES // 2):])
    except Exception:
        raise


def cleanup_history():
    """Apply retention days + total-char cap to history.jsonl atomically."""
    with _history_lock:
        return _cleanup_history_locked()


def _cleanup_history_locked():
    try:
        if not HISTORY.exists():
            return 0
        cutoff = time.time() - int(CFG.get("history_retention_days", 30)) * 86400
        keep = []
        history_text = (
            _history_read_bytes().decode("utf-8", errors="replace")
            if _history_storage_enabled()
            else _read_text_with_retry(HISTORY, errors="replace"))
        for x in history_text.splitlines():
            try:
                e = json.loads(x)
            except Exception:
                continue
            if not isinstance(e, dict):
                continue
            if CFG.get("history_retention_days", 30):
                ts = e.get("ts")
                # Undated/invalid-ts entries expire too: retention
                # must not keep them forever.
                if not isinstance(ts, (int, float)) \
                        or isinstance(ts, bool) or ts < cutoff:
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
        _rewrite_history(keep)
        return len(keep)
    except Exception:
        return 0


_MEDIA_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".mp4", ".mov",
               ".webm", ".mp3", ".m4a", ".ogg", ".oga", ".opus", ".wav",
               ".pdf", ".txt", ".zip", ".tgs", ".bin"}
_media_sem = threading.BoundedSemaphore(3)
# Bounded media work queue: at most _MEDIA_QUEUE_MAX requests wait
# for the 3 download workers, however many media messages arrive at
# once. Overflow stays media_pending on disk and the sweeper's
# recover_media_pending() resubmits it -- threads never pile up.
_MEDIA_WORKERS = 3
_MEDIA_QUEUE_MAX = 64
_MEDIA_DOWNLOAD_DEADLINE = 180  # overall seconds per file (slow-drip cap)
_media_queue = _queue_mod.Queue(maxsize=_MEDIA_QUEUE_MAX)
_media_queued = set()
_media_workers_started = False
_media_queue_lock = threading.Lock()
_MEDIA_KINDS = ("photo", "document", "voice", "audio", "video",
                "animation", "sticker", "video_note")
_MEDIA_MAX_ATTEMPTS = 5
_media_inflight = set()
_media_inflight_lock = threading.Lock()


def _media_source(msg):
    """Durable download descriptor {kind, file_id, file_size} for the
    first attachment in *msg*, or None. Stored in the placeholder
    request BEFORE the offset is acked, so a crash during the download
    can be recovered from disk alone (the in-memory message is gone)."""
    if not isinstance(msg, dict):
        return None
    for kind in _MEDIA_KINDS:
        obj = msg.get(kind)
        if not obj:
            continue
        if kind == "photo":
            obj = obj[-1] if isinstance(obj, list) and obj else {}
        if not isinstance(obj, dict):
            return {"kind": kind, "file_id": None, "file_size": None}
        size = obj.get("file_size")
        return {"kind": kind, "file_id": obj.get("file_id"),
                "file_size": size if isinstance(size, int)
                and not isinstance(size, bool) else None}
    return None


def _msg_from_media_source(source):
    """Rebuild a minimal message dict download_media() can consume
    from a stored media_source descriptor."""
    kind = source.get("kind")
    obj = {"file_id": source.get("file_id"),
           "file_size": source.get("file_size")}
    return {kind: [obj] if kind == "photo" else obj}


def _claim_media(rid):
    """In-flight guard: exactly one downloader per request, however
    many of {download thread, album timer, startup/sweeper recovery}
    race for it."""
    with _media_inflight_lock:
        if rid in _media_inflight:
            return False
        _media_inflight.add(rid)
        return True


def _release_media(rid):
    with _media_inflight_lock:
        _media_inflight.discard(rid)


_MEDIA_CACHE_LOCK = threading.Lock()
_MEDIA_CACHE_RESERVED_BYTES = 0
_MEDIA_CACHE_RETRY_SECONDS = 30


def _media_cache_usage_bytes():
    """Size regular files in queue/media without following symlinks."""
    total = 0
    with os.scandir(QUEUE / "media") as entries:
        for entry in entries:
            try:
                st = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(st.st_mode):
                total += st.st_size
    return total


def _reserve_media_cache_bytes(amount):
    """Reserve worst-case per-download bytes before streaming to disk.

    Concurrent download workers account for in-flight reservations as well
    as completed files. If the directory cannot be inspected, fail closed.
    """
    global _MEDIA_CACHE_RESERVED_BYTES
    maximum = int(CFG.get("max_media_cache_mb", 512)) * 1024 * 1024
    amount = max(0, int(amount))
    with _MEDIA_CACHE_LOCK:
        try:
            used = _media_cache_usage_bytes()
        except OSError:
            return False
        if used + _MEDIA_CACHE_RESERVED_BYTES + amount > maximum:
            return False
        _MEDIA_CACHE_RESERVED_BYTES += amount
        return True


def _release_media_cache_bytes(amount):
    global _MEDIA_CACHE_RESERVED_BYTES
    with _MEDIA_CACHE_LOCK:
        _MEDIA_CACHE_RESERVED_BYTES = max(
            0, _MEDIA_CACHE_RESERVED_BYTES - max(0, int(amount)))


def _media_cache_full_result(msg):
    kind = next((name for name in _MEDIA_KINDS if msg.get(name)), "media")
    obj = msg.get(kind)
    if kind == "photo" and isinstance(obj, list):
        obj = obj[-1] if obj else {}
    fid = obj.get("file_id") if isinstance(obj, dict) else None
    return {
        "kind": kind, "file_id": fid,
        "error": "media cache quota is full; download deferred",
        "media_cache_full": True,
    }


def download_media(msg, rid):
    """Bound cache usage across concurrent downloads; cache pressure is
    retryable and does not consume the media failure-attempt budget."""
    reservation = int(CFG.get("max_download_mb", 20)) * 1024 * 1024
    if not _reserve_media_cache_bytes(reservation):
        return _media_cache_full_result(msg)
    try:
        return _download_media_unreserved(msg, rid)
    finally:
        _release_media_cache_bytes(reservation)


def _download_media_unreserved(msg, rid):
    """Download first attachment to queue/media; return info or None.
    Bytes are capped while streaming (declared file_size is not trusted),
    partials are deleted, extension is allowlisted, errors are scrubbed
    (the download URL contains the bot token)."""
    kinds = _MEDIA_KINDS
    cap = CFG["max_download_mb"] * 1024 * 1024
    deadline = time.monotonic() + _MEDIA_DOWNLOAD_DEADLINE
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
        r = api("getFile", {"file_id": fid},
                timeout=max(1, min(20, int(deadline - time.monotonic()))))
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
        if PROXY_MODE:
            url = f"{API_BASE}/file/{fp}"
            dl_headers = _telegram_proxy_headers(
                "GET", urllib.parse.urlsplit(url).path)
        else:
            url = f"{API_BASE}/file/bot{TOKEN}/{fp}"
            dl_headers = {"User-Agent": "telegram-muse-bridge/daemon"}
        total = 0
        # Stream to a tmp file in the SAME directory, fsync, then
        # os.replace: a crash mid-download never leaves a partial file
        # at the final path, and a retry never truncates a good copy.
        tmp = None
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {"kind": kind, "file_id": fid,
                        "error": "media download deadline exceeded"}
            dl_req = urllib.request.Request(url, headers=dl_headers)
            with _OPENER.open(dl_req, timeout=min(60, remaining)) as resp:
                # Tighten the socket timeout as the deadline nears so
                # a slow-drip sender cannot hold a download slot past
                # the overall deadline one tiny chunk at a time.
                try:
                    sock = resp.fp.raw._sock
                except Exception:
                    sock = None
                candidate = dest.with_name(
                    f".{dest.name}.{uuid.uuid4().hex[:8]}.tmp")
                fd = os.open(candidate,
                             os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                tmp = candidate
                with os.fdopen(fd, "wb") as f:
                    while True:
                        left = deadline - time.monotonic()
                        if left <= 0:
                            raise TimeoutError(
                                "media download deadline exceeded")
                        if sock is not None:
                            try:
                                sock.settimeout(min(60, left))
                            except Exception:
                                pass
                        chunk = resp.read(65536)
                        if not chunk: break
                        total += len(chunk)
                        if total > cap:
                            raise ValueError("media exceeds download cap")
                        f.write(chunk)
                    f.flush(); os.fsync(f.fileno())
            encrypted = bool(CFG.get("storage_encryption_enabled", False))
            if encrypted:
                # The durable queue copy is ciphertext. The legacy Muse
                # reader path is materialized only at the handoff boundary.
                storage_crypto.seal_file(
                    tmp, dest.with_name(dest.name + ".enc"),
                    storage_crypto.load_key(), "queue-media")
                tmp.unlink(missing_ok=True)
                tmp = None
            else:
                _replace_with_retry(tmp, dest)
                tmp = None
            try:
                _fsync_dir(dest.parent)
            except Exception:
                pass
            return {"kind": kind, "file_id": fid, "path": str(dest),
                    "encrypted_sidecar": encrypted}
        except Exception as e:
            if tmp is not None:
                tmp.unlink(missing_ok=True)  # never keep partials
            return {"kind": kind, "file_id": fid, "error": scrub(str(e))[:150]}
    return None


def _media_backoff(attempts):
    return min(300, 5 * 2 ** max(0, attempts - 1))


def _valid_media_source(source):
    return (isinstance(source, dict)
            and source.get("kind") in _MEDIA_KINDS
            and isinstance(source.get("file_id"), str)
            and bool(source.get("file_id")))


def _media_worker(rid):
    try:
        return _process_media_pending(rid)
    except Exception as e:
        log(f"media processing error {rid}: {scrub(str(e))[:160]}")
        return "error"


def _media_queue_worker():
    while True:
        rid = _media_queue.get()
        try:
            _media_worker(rid)
        finally:
            with _media_queue_lock:
                _media_queued.discard(rid)
            _media_queue.task_done()


def submit_media(rid):
    """Schedule a media download on the bounded worker pool. Returns
    True if scheduled (or already scheduled), False if the waiting
    queue is full -- the request then stays media_pending on disk
    for the sweeper to resubmit, instead of spawning a thread."""
    global _media_workers_started
    with _media_queue_lock:
        if rid in _media_queued:
            return True
        if not _media_workers_started:
            _media_workers_started = True
            for i in range(_MEDIA_WORKERS):
                threading.Thread(target=_media_queue_worker, daemon=True,
                                 name=f"media-worker-{i}").start()
        try:
            _media_queue.put_nowait(rid)
        except _queue_mod.Full:
            log(f"media queue full ({_MEDIA_QUEUE_MAX} waiting); "
                f"{rid} stays media_pending for the sweeper")
            return False
        _media_queued.add(rid)
        return True


def _purge_pending_plaintext_media(req):
    """Remove a compatibility plaintext lease after a crash while request
    is still media_pending. Encrypted sidecars remain the durable source.
    """
    if not CFG.get("storage_encryption_enabled") or not isinstance(req, dict):
        return 0
    candidates = []
    media = req.get("media")
    if isinstance(media, dict) and isinstance(media.get("path"), str):
        candidates.append(Path(media["path"]))
    for item in req.get("media_items") or []:
        if isinstance(item, dict) and isinstance(item.get("path"), str):
            candidates.append(Path(item["path"]))
    removed = 0
    key = storage_crypto.load_key()
    for plain in candidates:
        encrypted = plain.with_name(plain.name + ".enc")
        if not plain.is_file():
            continue
        if not encrypted.is_file():
            # Legacy plaintext from an older bridge version: migrate it
            # before dropping the pending request's compatibility copy.
            storage_crypto.seal_file(plain, encrypted, key, "queue-media")
        plain.unlink(missing_ok=True)
        removed += 1
    return removed


def _materialize_media_for_muse(items):
    """Create the exact legacy path Muse expects, from authenticated sidecar.

    Plaintext exists only while Muse is actively consuming the request;
    _delete_request_media removes it after delivery/cancel. A restart while
    the request is still pending removes an interrupted compatibility copy.
    """
    if not CFG.get("storage_encryption_enabled"):
        return
    key = storage_crypto.load_key()
    for item in items or []:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            continue
        plain = Path(item["path"])
        encrypted = plain.with_name(plain.name + ".enc")
        if encrypted.is_file():
            storage_crypto.open_file(encrypted, plain, key, "queue-media")


def _process_media_pending(rid, now=None):
    """Download/recover one media_pending request from its durable
    manifest (media_source / album_items[].media_source).

    Exactly one downloader runs per rid (in-flight claim). Cancelled
    requests and requests that already have a reply are left untouched.
    Attempts are persisted BEFORE downloading, so a crash mid-download
    still counts; after _MEDIA_MAX_ATTEMPTS the request reaches a
    terminal media-error state (media_pending=False) instead of
    pending forever. A legacy placeholder without a file_id is
    terminal immediately. One failed album member records its own
    error and never discards the members that succeeded."""
    if not _claim_media(rid):
        return "inflight"
    try:
        return _process_media_pending_claimed(rid, now)
    finally:
        _release_media(rid)


def _process_media_pending_claimed(rid, now=None):
    now = time.time() if now is None else now
    path = QUEUE / "requests" / f"{rid}.json"
    with lock:
        req = load_json(path, None)
        if not isinstance(req, dict) or not req.get("media_pending"):
            return "gone"
        _purge_pending_plaintext_media(req)
        if is_cancelled(rid) or (QUEUE / "replies" / f"{rid}.json").exists():
            return "untouched"
        next_try = req.get("media_next_try")
        if isinstance(next_try, (int, float)) and next_try > now:
            return "backoff"
        attempts = req.get("media_attempts")
        attempts = attempts if isinstance(attempts, int) \
            and not isinstance(attempts, bool) and attempts >= 0 else 0
        album_items = req.get("album_items")
        is_album = isinstance(album_items, list) and bool(album_items)
        if is_album:
            album_items = sorted(
                [a for a in album_items if isinstance(a, dict)],
                key=lambda a: a.get("message_id")
                if isinstance(a.get("message_id"), int) else 1 << 62)
        source = req.get("media_source")
        # Already-resolved media with a stale pending flag: just clear it.
        if not is_album and isinstance(req.get("media"), dict) \
                and req["media"].get("path"):
            _materialize_media_for_muse([req["media"]])
            req["media_pending"] = False
            req["media_next_try"] = 0
            atomic_write(path, req)
            return "done"
        if attempts >= _MEDIA_MAX_ATTEMPTS:
            err = f"media download failed after {attempts} attempts"
            if is_album:
                existing = {it.get("message_id"): it
                            for it in req.get("media_items") or []
                            if isinstance(it, dict)}
                items = []
                for a in album_items:
                    it = existing.get(a.get("message_id"))
                    if not (isinstance(it, dict)
                            and (it.get("path") or it.get("too_big"))):
                        src = a.get("media_source") or {}
                        it = {"kind": src.get("kind") or "media",
                              "file_id": src.get("file_id"),
                              "message_id": a.get("message_id"),
                              "caption": a.get("caption") or "",
                              "error": err}
                    items.append(it)
                req["media_items"] = items
                req["media"] = items[0] if items else None
                req["album_items"] = album_items
            else:
                src = source if isinstance(source, dict) else {}
                req["media"] = {"kind": src.get("kind") or "media",
                                "file_id": src.get("file_id"),
                                "error": err}
            req["media_pending"] = False
            req["media_next_try"] = 0
            req["media_error"] = err
            atomic_write(path, req)
            log(f"media terminal error {rid}: {err}")
            return "terminal"
        if not is_album and not _valid_media_source(source):
            err = ("media source missing (legacy placeholder without "
                   "file_id); cannot recover download")
            src = source if isinstance(source, dict) else {}
            req["media"] = {"kind": src.get("kind") or "media",
                            "file_id": src.get("file_id"), "error": err}
            req["media_pending"] = False
            req["media_next_try"] = 0
            req["media_error"] = err
            atomic_write(path, req)
            log(f"media terminal error {rid}: {err}")
            return "terminal"
        attempts += 1
        req["media_attempts"] = attempts
        # Crash guard: if we die during the download, recovery waits
        # out this backoff instead of crash-looping on the same file.
        req["media_next_try"] = now + _media_backoff(attempts)
        if is_album:
            req["album_items"] = album_items
        atomic_write(path, req)
        snapshot = dict(req)
    # Download outside the lock; the in-flight claim excludes rivals.
    if is_album:
        existing = {}
        for it in snapshot.get("media_items") or []:
            if isinstance(it, dict) and isinstance(it.get("message_id"), int):
                existing[it["message_id"]] = it
        items = []
        with _media_sem:
            for i, a in enumerate(album_items):
                src = a.get("media_source")
                prev = existing.get(a.get("message_id"))
                if isinstance(prev, dict) and prev.get("too_big"):
                    items.append(prev)
                    continue
                if isinstance(prev, dict) and prev.get("path"):
                    prev_path = Path(prev["path"])
                    prev_encrypted = prev_path.with_name(prev_path.name + ".enc")
                    if prev_path.exists() or (
                            CFG.get("storage_encryption_enabled")
                            and prev_encrypted.is_file()):
                        items.append(prev)  # keep earlier successes/sidecars
                        continue
                if not _valid_media_source(src):
                    items.append({
                        "kind": (src or {}).get("kind") or "media",
                        "file_id": (src or {}).get("file_id"),
                        "message_id": a.get("message_id"),
                        "caption": a.get("caption") or "",
                        "error": "media source missing (legacy album "
                                 "item without file_id); cannot recover",
                        "terminal": True})
                    continue
                try:
                    item = download_media(_msg_from_media_source(src),
                                          f"{rid}-{i}")
                except Exception as e:
                    item = {"kind": src.get("kind"),
                            "file_id": src.get("file_id"),
                            "error": scrub(str(e))[:150]}
                if not isinstance(item, dict):
                    item = {"kind": src.get("kind"),
                            "file_id": src.get("file_id"),
                            "error": "download returned no result"}
                item = dict(item)
                item["message_id"] = a.get("message_id")
                item["caption"] = a.get("caption") or ""
                items.append(item)
    else:
        with _media_sem:
            try:
                item = download_media(_msg_from_media_source(source), rid)
            except Exception as e:
                item = {"kind": source.get("kind"),
                        "file_id": source.get("file_id"),
                        "error": scrub(str(e))[:150]}
        if not isinstance(item, dict):
            item = {"kind": source.get("kind"),
                    "file_id": source.get("file_id"),
                    "error": "download returned no result"}
        items = [item]
    with lock:
        latest = load_json(path, None)
        if not isinstance(latest, dict) or not latest.get("media_pending"):
            return "gone"
        if is_cancelled(rid) or (QUEUE / "replies" / f"{rid}.json").exists():
            return "untouched"
        latest["media_attempts"] = attempts
        if is_album:
            latest_items = latest.get("album_items")
            processed_ids = {a.get("message_id") for a in album_items}
            grew = isinstance(latest_items, list) and any(
                isinstance(a, dict)
                and a.get("message_id") not in processed_ids
                for a in latest_items)
            if not grew:
                latest["album_items"] = album_items
            latest["media_items"] = items
            latest["media"] = items[0] if items else None
            captions = [a.get("caption") for a in album_items
                        if a.get("caption")]
            if captions:
                latest["text"] = "\n".join(captions)
        else:
            grew = False
            latest["media"] = items[0]
        retryable = [it for it in items
                     if it.get("error") and not it.get("terminal")]
        errors = [it for it in items if it.get("error")]
        cache_full = any(it.get("media_cache_full") for it in items)
        if grew:
            # New album members arrived during the download; stay
            # pending so the timer/sweeper processes the full album.
            latest["media_pending"] = True
            latest["media_next_try"] = now
            status = "pending"
        elif cache_full:
            # Cache pressure is environmental backpressure, not a failed
            # Telegram download. Return this attempt to the budget and
            # retry after retention/operator cleanup frees disk space.
            latest["media_pending"] = True
            latest["media_attempts"] = max(0, attempts - 1)
            latest["media_next_try"] = now + _MEDIA_CACHE_RETRY_SECONDS
            status = "cache_backpressure"
        elif retryable and attempts < _MEDIA_MAX_ATTEMPTS:
            latest["media_pending"] = True
            latest["media_next_try"] = now + _media_backoff(attempts)
            status = "pending"
        else:
            latest["media_pending"] = False
            latest["media_next_try"] = 0
            status = "terminal" if errors else "done"
        if errors:
            latest["media_error"] = scrub(
                str(errors[0].get("error")))[:200]
        else:
            latest.pop("media_error", None)
        # media_pending=False is the handoff to Muse. Materialize the
        # exact historical path only after the encrypted download is durable.
        if not latest.get("media_pending"):
            _materialize_media_for_muse(items)
        atomic_write(path, latest)
    log(f"media {status} {rid} attempt={attempts}")
    return status


def recover_media_pending(now=None, inline=False):
    """Scan requests/ for media_pending placeholders and resume their
    downloads from the durable manifest. Called at startup (after the
    instance lock) and periodically from the reply_loop sweeper, so a
    crash during a download or during album collection is recovered
    instead of pending forever. Albums still collecting in memory are
    left to their debounce timer; a recovered album is re-registered
    with a fresh debounce timer so members redelivered after a restart
    can still join it. Returns how many were scheduled/processed."""
    now = time.time() if now is None else now
    scheduled = 0
    try:
        paths = sorted((QUEUE / "requests").glob("*.json"))
    except Exception:
        return 0
    for path in paths:
        rid = path.stem
        req = load_json(path, None)
        if not isinstance(req, dict) or not req.get("media_pending"):
            continue
        _purge_pending_plaintext_media(req)
        if is_cancelled(rid) or (QUEUE / "replies" / f"{rid}.json").exists():
            continue
        next_try = req.get("media_next_try")
        if isinstance(next_try, (int, float)) and next_try > now:
            continue
        album_items = req.get("album_items")
        is_album = isinstance(album_items, list) and bool(album_items)
        if is_album and not inline:
            with _albums_lock:
                active = any(alb.get("rid") == rid
                             for alb in _albums.values())
                key = (req.get("chat_id"), req.get("message_thread_id"),
                       req.get("media_group_id"))
                key_busy = key in _albums and not active
                if not active and not key_busy:
                    alb = {"rid": rid, "generation": 1, "timer": None,
                           "msgs": [{"message_id": a.get("message_id"),
                                     "caption": a.get("caption") or "",
                                     "media_group_id":
                                         req.get("media_group_id"),
                                     "media_source": a.get("media_source"),
                                     "update_id": a.get("update_id")}
                                    for a in album_items
                                    if isinstance(a, dict)]}
                    timer = threading.Timer(
                        CFG.get("album_debounce_ms", 1200) / 1000,
                        _flush_album, args=(key, 1),
                        kwargs={"wait": False})
                    timer.daemon = True
                    alb["timer"] = timer
                    _albums[key] = alb
            if active:
                continue
            if not key_busy:
                timer.start()
                scheduled += 1
                continue
        if inline:
            scheduled += 1
            _media_worker(rid)
        elif submit_media(rid):
            scheduled += 1
    return scheduled


def _delete_request_media(rid):
    """Delete a request's downloaded media (delivery/cancel/stop):
    conversation attachments must not linger until the TTL sweep.
    Matches <rid>.<ext> and album members <rid>-<i>.<ext> only."""
    if not rid:
        return 0
    removed = 0
    try:
        for f in (QUEUE / "media").glob(f"{rid}*"):
            rest = f.name[len(str(rid)):]
            if rest[:1] in (".", "-"):
                f.unlink(missing_ok=True)
                removed += 1
    except Exception:
        pass
    return removed


def cleanup_media(ttl_days=7):
    """Prune old downloaded media and orphaned partial files.

    ttl_days <= 0 disables all time-based pruning. A partial downloader
    temp file older than one hour is considered orphaned: active downloads
    have a much shorter enforced deadline. lstat avoids following symlinks.
    """
    if not isinstance(ttl_days, (int, float)) or ttl_days <= 0:
        return 0
    now = time.time()
    cutoff = now - ttl_days * 86400
    partial_cutoff = now - max(3600, _MEDIA_DOWNLOAD_DEADLINE * 2)
    removed = 0
    try:
        for f in (QUEUE / "media").glob("*"):
            try:
                st = f.lstat()
                if not stat.S_ISREG(st.st_mode):
                    continue
                is_partial = f.name.startswith(".") and f.name.endswith(".tmp")
                if (is_partial and st.st_mtime < partial_cutoff) \
                        or st.st_mtime < cutoff:
                    f.unlink(missing_ok=True)
                    removed += 1
            except FileNotFoundError:
                continue
            except OSError:
                continue
    except OSError:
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
_CANCELLED_MARKER = BRIDGE / "cancelled.json.corrupt_marker"
_CANCELLED_KEEP = 500
_CANCELLED_MIN_AGE = 86400  # a tombstone younger than 24h is never evicted
_CANCELLED_STATE_FATAL = False


def _load_cancelled():
    """Load tombstones and fail closed even if marker creation fails.

    The durable marker is created BEFORE the corrupt state is quarantined.
    If the filesystem refuses marker creation, the original corrupt file
    is left in place and an in-process fatal flag suppresses every request;
    the daemon never converts an unknown cancellation state into an empty
    one. The hook independently refuses claims while cancelled.json is
    corrupt or the marker exists.
    """
    global _CANCELLED_STATE_FATAL
    with lock:
        if _CANCELLED_STATE_FATAL or _CANCELLED_MARKER.exists():
            return {}
        status, value = load_json_status(CANCELLED_PATH, {})
        if status == "ok" and isinstance(value, dict):
            return value
        if status == "missing":
            return {}
        # Establish the fail-closed guard first. O_EXCL avoids truncating
        # an existing operator marker and a failed write never deletes the
        # original corrupt state.
        try:
            fd = os.open(_CANCELLED_MARKER,
                         os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write("cancelled.json was corrupt; delivery and claims "
                        "are fail-closed until the operator inspects "
                        "the quarantined state and removes this marker.\n")
                f.flush()
                os.fsync(f.fileno())
        except FileExistsError:
            pass
        except Exception as e:
            _CANCELLED_STATE_FATAL = True
            log("CRITICAL: cancelled state is corrupt and the durable "
                "fail-closed marker could not be created; all delivery "
                "is suppressed in this process. Restore filesystem "
                "permissions and restart after inspecting the state. "
                f"({type(e).__name__})")
            return {}
        if not _CANCELLED_MARKER.is_file():
            _CANCELLED_STATE_FATAL = True
            log("CRITICAL: cancelled state is corrupt and its fail-closed "
                "marker is unavailable; all delivery is suppressed")
            return {}
        try:
            _quarantine_file(CANCELLED_PATH, "cancelled state")
        except Exception as e:
            # Marker already exists, so claims and delivery remain blocked.
            log("WARNING: cancelled state quarantine failed; durable "
                "marker remains active (" + type(e).__name__ + ")")
        log("WARNING: cancelled state corrupt; FAIL-CLOSED (all "
            "delivery and claims suppressed) until cancelled.json.corrupt_marker "
            "is removed by the operator after inspection")
        return {}


def is_cancelled(rid):
    with lock:
        if _CANCELLED_STATE_FATAL or _CANCELLED_MARKER.exists():
            return True
        cancelled = _load_cancelled()
        return (_CANCELLED_STATE_FATAL or _CANCELLED_MARKER.exists()
                or rid in cancelled)

def add_cancelled(rids):
    rids = [r for r in rids if r]
    if not rids:
        return
    with lock:
        m = _load_cancelled()
        if _CANCELLED_STATE_FATAL or _CANCELLED_MARKER.exists():
            return
        now = int(time.time())
        for r in rids:
            m[r] = now
        if len(m) > _CANCELLED_KEEP:
            # Evict ONLY tombstones older than 24h (or undated legacy
            # entries), oldest first. If everything is fresh the cap
            # is exceeded temporarily -- evicting a live tombstone
            # would resurrect cancelled work, which is worse.
            def _ts(kv):
                v = kv[1]
                return v if isinstance(v, (int, float)) \
                    and not isinstance(v, bool) else 0
            for k, v in sorted(m.items(), key=_ts):
                if len(m) <= _CANCELLED_KEEP:
                    break
                if now - _ts((k, v)) > _CANCELLED_MIN_AGE:
                    del m[k]
        atomic_write(CANCELLED_PATH, m)


def cancel_all(chat_id, thread=None):
    """Hard stop for a chat (or one thread): collect ids, tombstone
    them FIRST, only then delete requests/replies/claims/outbound --
    a reply landing mid-cancel must already see the tombstone."""
    n, ids = 0, []
    def matches(data):
        return (isinstance(data, dict) and data.get("chat_id") == chat_id
                and (thread is None or data.get("message_thread_id") == thread))
    request_ids, reply_ids, outbound_ids = [], [], []
    for req in list((QUEUE / "requests").glob("*.json")):
        if matches(load_json(req, {})):
            request_ids.append(req.stem)
    for rep in list((QUEUE / "replies").glob("*.json")):  # orphan replies
        if matches(load_json(rep, {})):
            reply_ids.append(rep.stem)
    for out in list((QUEUE / "outbound").glob("*.json")):
        if matches(load_json(out, {})):
            outbound_ids.append(out.stem)
    ids = list(dict.fromkeys(request_ids + reply_ids + outbound_ids))
    n = len(request_ids) + len(outbound_ids)
    add_cancelled(ids)  # tombstones before any deletion (race-free)
    for rid in ids:
        for sub, name in (("requests", f"{rid}.json"),
                          ("replies", f"{rid}.json"),
                          ("claims", f"{rid}.claim"),
                          ("drafts", f"{rid}.json"),
                          ("outbound", f"{rid}.json")):
            (QUEUE / sub / name).unlink(missing_ok=True)
        clear_thinking(rid)
        clear_draft_for_request(rid)
        _delete_request_media(rid)
    with _albums_lock:
        for key in [k for k, v in _albums.items() if v["rid"] in ids]:
            if _albums[key].get("timer"):
                _albums[key]["timer"].cancel()
            _albums.pop(key, None)
    return n


# ------------------------------------------------------- fast path
# Zero-cost fast path: a second worker INSIDE the daemon that races
# the 5s hook for simple text requests using the SAME claim protocol
# (claims.lock + O_EXCL claim file + claim_token fencing) and writes
# the reply atomically into queue/replies/, so delivery, chunking,
# cancel, history and fencing are exactly the existing chain. It
# never runs before the queue and never sends directly. Any failure
# releases the claim and the request falls back transparently to the
# Muse hook worker (never deleted, never parked). Default OFF.
_FAST_STATE_PATH = BRIDGE / "fast_path_state.json"
_FAST_SYSTEM_PROMPT = (
    "تو دستیار فارسی‌زبان این پل تلگرام هستی. پاسخ دقیق و کامل بده؛ "
    "چیزی از پاسخ لازم را خلاصه یا حذف نکن مگر کاربر خودش خواسته "
    "باشد، اما حاشیه، تکرار و توضیح اضافی هم نده. عمق پاسخ متناسب "
    "با پرسش باشد: پرسش ساده پاسخ مستقیم، پرسش پیچیده پاسخ کامل و "
    "مستدل. به زبان پیام کاربر پاسخ بده. اگر پاسخ "
    "را نمی‌دانی یا مطمئن نیستی، صریح بگو نمی‌دانی و حدس نزن. ابزار، "
    "فایل یا دسترسی به سیستم نداری؛ اگر درخواست به آن‌ها نیاز دارد "
    "بگو این مسیر سریع نمی‌تواند انجامش دهد.")
_FAST_MAX_TEXT_CHARS = 8000
_FAST_RID_COOLDOWN_SECONDS = 600
_fast_lock = threading.Lock()
_fast_inflight = set()
_fast_rid_cooldown = {}       # rid -> monotonic deadline (fast only)
_fast_provider_cooldown_until = 0.0
_fast_provider_cache = {"sig": None, "provider": None}
_fast_provider_override = None  # tests inject a mock provider here
_FAST_PREFIX_RE = re.compile(r"^/(fast|muse)(?:@\w+)?(?:\s+|$)(.*)$",
                             re.IGNORECASE | re.DOTALL)
_FAST_ALLOWED_REQ_KEYS = {
    "protocol_version", "id", "kind", "chat_id", "user_id",
    "message_id", "message_thread_id", "text", "history",
    "instruction", "media", "reply_to", "created_at", "input_kinds",
    "media_group_id", "update_id", "actor_trust"}


class _ClaimsFileLock:
    """Same advisory lock the hook takes (queue/claims.lock):
    flock on POSIX, msvcrt byte lock on Windows."""

    def __init__(self, path):
        self.path = Path(path)
        self._fd = None

    def acquire(self, timeout=10.0):
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"\0")
            deadline = time.monotonic() + timeout
            while True:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    if os.name == "nt":
                        import msvcrt
                        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self._fd = fd
                    return True
                except OSError:
                    if time.monotonic() >= deadline:
                        os.close(fd)
                        return False
                    time.sleep(0.02)
        except BaseException:
            os.close(fd)
            raise

    def release(self):
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            os.close(fd)


def _fast_enabled():
    return bool(CFG.get("fast_path_enabled")) \
        and CFG.get("fast_path_routing", "auto") != "off" \
        and _fast_path_mod is not None


def _fast_log_event(event):
    """Timing stages only; never message content, never the key."""
    parts = [f"fast_path {event.get('stage')}",
             f"provider={event.get('provider')}",
             f"model={event.get('model')}"]
    for k in ("status", "attempts", "elapsed_s", "reply_chars", "kind",
              "retry_after"):
        if event.get(k) is not None:
            parts.append(f"{k}={event[k]}")
    log(" ".join(parts))


def _fast_get_provider():
    if _fast_provider_override is not None:
        return _fast_provider_override
    if _fast_path_mod is None:
        return None
    key = _fast_path_mod.api_key_from_env()
    sig = (CFG.get("fast_path_provider"), CFG.get("fast_path_model"),
           CFG.get("fast_path_base_url"),
           CFG.get("fast_path_timeout_seconds"),
           CFG.get("fast_path_max_output_tokens"), key)
    with _fast_lock:
        if _fast_provider_cache["sig"] == sig:
            return _fast_provider_cache["provider"]
        try:
            provider = _fast_path_mod.build_provider(
                CFG, api_key=key, log_fn=_fast_log_event)
        except Exception as e:
            log(f"fast_path provider build failed: {scrub(str(e))[:160]}")
            provider = None
        _fast_provider_cache.update(sig=sig, provider=provider)
        return provider


def _fast_eligible(req):
    """Conservative eligibility. Returns (ok, model_text, reason).
    Only a plain operator text message with no media, no optional
    payload fields, no instruction and no reply context qualifies;
    everything else stays on the Muse path untouched."""
    if not _fast_enabled():
        return False, "", "disabled"
    if not isinstance(req, dict):
        return False, "", "not_a_request"
    if set(req) - _FAST_ALLOWED_REQ_KEYS:
        return False, "", "extra_fields"
    if req.get("kind") != "message":
        return False, "", "kind"
    if req.get("user_id") not in ALLOW_USERS:
        return False, "", "not_operator"
    if req.get("actor_trust") not in (None, "operator"):
        return False, "", "actor_trust"
    if req.get("media") is not None or req.get("media_group_id"):
        return False, "", "media"
    if req.get("input_kinds"):
        return False, "", "input_kinds"
    if (req.get("instruction") or "").strip():
        return False, "", "instruction"
    if req.get("reply_to") is not None:
        return False, "", "reply_to"
    text = req.get("text")
    if not isinstance(text, str) or not text.strip():
        return False, "", "empty_text"
    text = text.strip()
    routing = CFG.get("fast_path_routing", "auto")
    m = _FAST_PREFIX_RE.match(text)
    if m:
        if m.group(1).lower() == "muse":
            return False, "", "manual_muse"
        text = m.group(2).strip()
        if not text:
            return False, "", "empty_after_fast_prefix"
    elif routing == "manual":
        return False, "", "manual_routing"
    elif text.startswith("/"):
        return False, "", "command"
    if len(text) > _FAST_MAX_TEXT_CHARS:
        return False, "", "too_long"
    # Quality over speed: complex/analytical asks stay on the Muse
    # path. Measured 2026-12-25: model thinking on Workers AI took
    # >90s / returned empty for complex Persian prompts, while
    # thinking-off answers were long but shallower; neither may
    # silently replace a full-quality answer. Explicit /fast still
    # forces the fast path at the operator's choice.
    if not m and _fast_is_complex(text):
        return False, "", "complex_muse_path"
    return True, text, "ok"


_FAST_COMPLEX_RE = re.compile(
    r"تحلیل|استدلال|اثبات|مقایسه|چرا|چگونه|حل کن|محاسبه|برنامه|کد|"
    r"خطا|دیباگ|طراحی|بررسی کن|توضیح بده|مرحله|دلیل|علت|"
    r"analyze|explain|prove|compare|debug|calculate|why|how does|"
    r"```|\bdef \b|\bclass \b|[=+\-*/^]{2,}|\d+\s*[+\-*/=]\s*\d+",
    re.IGNORECASE)

def _fast_is_complex(text):
    """Complex/analytical asks are routed to the Muse path (see
    _fast_eligible): speed must never be bought with quality."""
    t = text or ""
    return len(t) > 240 or bool(_FAST_COMPLEX_RE.search(t)) \
        or t.count("؟") + t.count("?") >= 2 or t.count("\n") >= 3


def _fast_messages(req, text):
    """System prompt + this chat/thread's history (already separated
    per chat/thread in the request) + current text. History roles
    other than user/assistant are dropped, never promoted."""
    msgs = [{"role": "system", "content": _FAST_SYSTEM_PROMPT}]
    for entry in req.get("history") or []:
        if isinstance(entry, dict) \
                and entry.get("role") in ("user", "assistant") \
                and isinstance(entry.get("text"), str) \
                and entry["text"].strip():
            msgs.append({"role": entry["role"],
                         "content": entry["text"][:8000]})
    msgs.append({"role": "user", "content": text})
    return msgs


def _fast_try_claim(rid):
    """Claim with the hook's exact protocol. Returns claim_token or
    None (already claimed / replied / cancelled / lock timeout).
    Never reclaims an existing claim, expired or not: lease-expiry
    reclaim stays the hook's job, so a slow Muse worker can never
    be raced by the fast path."""
    claim_path = QUEUE / "claims" / f"{rid}.claim"
    file_lock = _ClaimsFileLock(QUEUE / "claims.lock")
    if not file_lock.acquire():
        return None
    try:
        if is_cancelled(rid):
            return None
        if (QUEUE / "replies" / f"{rid}.json").exists():
            return None
        if not (QUEUE / "requests" / f"{rid}.json").exists():
            return None
        token = uuid.uuid4().hex
        try:
            fd = os.open(claim_path,
                         os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return None
        try:
            os.write(fd, f"{int(time.time())} {token}\n".encode("ascii"))
        finally:
            os.close(fd)
        return token
    finally:
        file_lock.release()


def _fast_claim_token_now(rid):
    try:
        parts = (QUEUE / "claims" / f"{rid}.claim") \
            .read_text().strip().split()
        return parts[1] if len(parts) > 1 else ""
    except Exception:
        return ""


def _fast_release_claim(rid, token):
    """Release only our own claim generation (fencing): if the claim
    was reclaimed by someone else, their file is left alone."""
    file_lock = _ClaimsFileLock(QUEUE / "claims.lock")
    if not file_lock.acquire():
        return False
    try:
        if _fast_claim_token_now(rid) != token:
            return False
        (QUEUE / "claims" / f"{rid}.claim").unlink(missing_ok=True)
        return True
    finally:
        file_lock.release()


def _fast_write_reply(rid, token, text):
    """Publish the reply only while we still own the claim and the
    request is not cancelled; the daemon's delivery fencing then
    verifies the same token again."""
    file_lock = _ClaimsFileLock(QUEUE / "claims.lock")
    if not file_lock.acquire():
        return False
    try:
        if is_cancelled(rid):
            return False
        if _fast_claim_token_now(rid) != token:
            return False
        if (QUEUE / "replies" / f"{rid}.json").exists():
            return False
        atomic_write(QUEUE / "replies" / f"{rid}.json",
                     {"text": text, "rich": False,
                      "claim_token": token})
        return True
    finally:
        file_lock.release()


def _fast_daily_state(now=None):
    """(date_str_utc, count, corrupt). Missing file = fresh day."""
    today = datetime.fromtimestamp(
        time.time() if now is None else now,
        tz=timezone.utc).strftime("%Y-%m-%d")
    status, value = load_json_status(_FAST_STATE_PATH, None)
    if status == "missing":
        return today, 0, False
    if status != "ok" or not isinstance(value, dict) \
            or not isinstance(value.get("count"), int) \
            or isinstance(value.get("count"), bool):
        return today, 0, True
    if value.get("date") != today:
        return today, 0, False
    return today, value["count"], False


def _fast_daily_available(cap):
    if not cap:
        return True
    _today, count, corrupt = _fast_daily_state()
    return not corrupt and count < cap


def _fast_daily_reserve(cap):
    """Count one provider attempt against today's UTC cap (in-process
    lock + atomic file write). Corrupt state or a failed write fails
    CLOSED to the Muse path, never to unbounded provider spend.
    Attempts count even when the provider errors: free quotas count
    attempts too."""
    with _fast_lock:
        today, count, corrupt = _fast_daily_state()
        if corrupt:
            log("fast_path daily state corrupt; failing closed to "
                "Muse path until fast_path_state.json is removed")
            return False
        if cap and count >= cap:
            return False
        try:
            atomic_write(_FAST_STATE_PATH,
                         {"date": today, "count": count + 1})
        except Exception as e:
            log(f"fast_path daily state write failed: "
                f"{scrub(str(e))[:120]}; falling back to Muse")
            return False
        return True


def _fast_fallback(rid, token, reason, provider_cooldown=0):
    """Release our claim, cool this rid down for the fast path only,
    and leave the request for the Muse hook. Nothing is deleted or
    parked; user-visible behaviour is the pre-fast-path one."""
    global _fast_provider_cooldown_until
    with _fast_lock:
        _fast_rid_cooldown[rid] = \
            time.monotonic() + _FAST_RID_COOLDOWN_SECONDS
        if provider_cooldown:
            _fast_provider_cooldown_until = max(
                _fast_provider_cooldown_until,
                time.monotonic() + provider_cooldown)
    _fast_release_claim(rid, token)
    log(f"fast_path fallback {rid} reason={reason}; "
        f"request left for Muse worker")


def _fast_process(rid, req, text):
    """Claim -> provider -> atomic reply. True iff a reply was
    published; False means fallback/cancel/race (Muse path)."""
    provider = _fast_get_provider()
    if provider is None:
        return False
    token = _fast_try_claim(rid)
    if token is None:
        return False
    try:
        if is_cancelled(rid):
            _fast_release_claim(rid, token)
            return False
        cap = CFG.get("fast_path_daily_request_cap", 400)
        if not _fast_daily_reserve(cap):
            _fast_fallback(rid, token, "daily_cap")
            return False
        try:
            os.utime(QUEUE / "claims" / f"{rid}.claim", None)
        except OSError:
            pass
        started = time.monotonic()
        try:
            reply_text = provider.complete(
                _fast_messages(req, text), thinking=False)
        except Exception as e:
            kind = getattr(e, "kind", type(e).__name__)
            cooldown = 0
            if kind == "rate_limited":
                cooldown = getattr(e, "retry_after", None) or 60
            _fast_fallback(rid, token, kind,
                           provider_cooldown=cooldown)
            return False
        if not isinstance(reply_text, str) or not reply_text.strip():
            _fast_fallback(rid, token, "empty_reply")
            return False
        if is_cancelled(rid):
            _fast_release_claim(rid, token)
            log(f"fast_path reply discarded by /cancel {rid}")
            return False
        if not _fast_write_reply(rid, token, reply_text):
            _fast_fallback(rid, token, "reply_publish_refused")
            return False
        log(f"fast_path replied {rid} "
            f"elapsed_s={time.monotonic() - started:.3f} "
            f"chars={len(reply_text)}")
        return True
    except Exception as e:  # never wedge the queue on a fast-path bug
        log(f"fast_path error {rid}: {scrub(str(e))[:160]}; "
            f"falling back to Muse")
        _fast_fallback(rid, token, "internal_error")
        return False


def _fast_scan_once():
    """One scan over pending requests; returns replies published.
    Safe from several worker threads: inflight set + O_EXCL claim
    make double-processing impossible."""
    if not _fast_enabled():
        return 0
    if time.monotonic() < _fast_provider_cooldown_until:
        return 0
    if not _fast_daily_available(
            CFG.get("fast_path_daily_request_cap", 400)):
        return 0
    try:
        paths = sorted((QUEUE / "requests").glob("*.json"),
                       key=lambda p: (p.stat().st_mtime, p.name))
    except OSError:
        return 0
    handled = 0
    now = time.monotonic()
    for path in paths:
        rid = path.stem
        with _fast_lock:
            if rid in _fast_inflight:
                continue
            if _fast_rid_cooldown.get(rid, 0) > now:
                continue
        if (QUEUE / "claims" / f"{rid}.claim").exists():
            continue  # hook (or another fast worker) owns it
        if (QUEUE / "replies" / f"{rid}.json").exists():
            continue
        req = load_json(path, None)
        ok, text, _reason = _fast_eligible(req)
        if not ok:
            continue
        with _fast_lock:
            if rid in _fast_inflight:
                continue
            _fast_inflight.add(rid)
        try:
            if _fast_process(rid, req, text):
                handled += 1
        finally:
            with _fast_lock:
                _fast_inflight.discard(rid)
        if time.monotonic() < _fast_provider_cooldown_until:
            break
    return handled


def _fast_worker_loop():
    while True:
        try:
            _fast_scan_once()
        except Exception as e:
            log(f"fast_path worker error: {scrub(str(e))[:160]}")
        _fast_wake.wait(0.5)  # wake event + short polling backstop
        _fast_wake.clear()


def _start_fast_workers():
    """Start fast-path threads from main(). Returns [] (Muse path
    untouched) when disabled, routing=off, module missing, or a
    required API key is absent from the environment."""
    if not CFG.get("fast_path_enabled"):
        return []
    if CFG.get("fast_path_routing", "auto") == "off":
        log("fast_path enabled but routing=off; no fast workers")
        return []
    if _fast_path_mod is None:
        log("WARNING: fast_path_enabled but fast_path.py unavailable; "
            "continuing on Muse path only")
        return []
    provider = _fast_get_provider()
    if provider is None:
        log("WARNING: fast_path provider unavailable; continuing on "
            "Muse path only")
        return []
    if getattr(provider, "requires_key", True) \
            and not _fast_path_mod.api_key_from_env() \
            and _fast_provider_override is None:
        log("WARNING: fast_path_enabled but FAST_PATH_API_KEY is not "
            "set in the daemon environment; fast path stays off, "
            "Muse path untouched")
        return []
    if CFG.get("fast_path_timeout_seconds", 20) \
            >= CFG.get("lease_seconds", 300):
        log("WARNING: fast_path_timeout_seconds >= lease_seconds; "
            "the hook may reclaim a slow fast claim and duplicate "
            "the reply -- lower the timeout or raise the lease")
    n = CFG.get("fast_path_max_concurrency", 2)
    if not isinstance(n, int) or isinstance(n, bool):
        n = 2
    n = max(1, min(n, 8))
    threads = []
    for i in range(n):
        t = threading.Thread(target=_fast_worker_loop, daemon=True,
                             name=f"fast-path-{i}")
        t.start()
        threads.append(t)
    log(f"fast_path workers started n={n} "
        f"provider={CFG.get('fast_path_provider')} "
        f"model={CFG.get('fast_path_model')} "
        f"routing={CFG.get('fast_path_routing', 'auto')}")
    return threads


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
    """Human /status, read from status.json (the same file the hook /
    keepalive judge staleness by). Stale is reported as stale, never
    dressed up as healthy. Falls back to the legacy heartbeat file
    when no status.json exists yet."""
    def count(d, pat="*.json"):
        try: return len(list((QUEUE / d).glob(pat)))
        except Exception: return 0
    now = time.time()
    snap = _read_status()
    if snap is not None:
        beats = snap.get("heartbeats") or {}
        thresholds = snap.get("heartbeat_thresholds") or _HEARTBEAT_THRESHOLDS
        stale = [name for name, th in thresholds.items()
                 if not isinstance(beats.get(name), (int, float))
                 or now - beats[name] > th]
        ages = ", ".join(
            f"{name} {int(now - beats[name])}s ago"
            if isinstance(beats.get(name), (int, float))
            else f"{name} unknown"
            for name in ("poller", "delivery", "sweeper"))
        state = snap.get("state") or ("stale" if stale else "healthy")
        if stale and state == "healthy":
            state = "stale"
        counts = snap.get("counts") or {}
        lines = ["Bridge status",
                 f"state: {state}"
                 + (f" (stale: {', '.join(stale)})" if stale else ""),
                 f"daemon heartbeat: {ages}",
                 f"version: {snap.get('version')} pid: {snap.get('pid')} "
                 f"uptime: {snap.get('uptime_s')}s offset: {snap.get('offset')}"]
        last_ok = snap.get("last_poll_ok_at")
        lines.append("last successful poll: "
                     + (f"{int(now - last_ok)}s ago"
                        if isinstance(last_ok, (int, float)) else "never"))
        err = snap.get("last_poll_error")
        if isinstance(err, dict) and err.get("description"):
            lines.append(f"last poll error: {scrub(str(err['description']))[:120]}")
        if snap.get("fatal_error"):
            lines.append(f"fatal error: {scrub(str(snap['fatal_error']))[:160]}")
        history_failures = snap.get("history_write_failures", 0)
        if isinstance(history_failures, int) and history_failures > 0:
            last_history = snap.get("last_history_error") or {}
            desc = scrub(str(last_history.get("description") or "unknown"))[:120]
            lines.append(
                f"history write failures: {history_failures} (last: {desc})")
        if snap.get("queue_backpressure"):
            pending = snap.get("queue_pending_at_backpressure", "?")
            maximum = snap.get("queue_limit_at_backpressure", "?")
            lines.append(
                f"QUEUE BACKPRESSURE: {pending}/{maximum}; latest Telegram update is waiting unacked")
        lines += [
            f"queued requests: {counts.get('pending', count('requests'))}",
            f"queue capacity: {counts.get('pending', count('requests'))}/{counts.get('max_pending_requests', CFG.get('max_pending_requests', 1000))} "
            f"(expired: {counts.get('expired', 0)}, TTL: {counts.get('request_ttl_seconds', 0)}s)",
            "media cache: "
            + (f"{counts['media_cache_bytes'] // (1024 * 1024)}/"
               f"{counts['max_media_cache_bytes'] // (1024 * 1024)} MiB"
               if isinstance(counts.get("media_cache_bytes"), int)
               else "usage unavailable"),
            f"active claims/workers: {counts.get('processing', count('claims', '*.claim'))}/{CFG.get('max_workers', 2)}",
            f"replies pending: {counts.get('replies', count('replies'))}",
            f"outbound pending: {counts.get('outbound', count('outbound'))}",
            f"media pending: {counts.get('media_pending', 0)} "
            f"(albums: {counts.get('album_pending', 0)}), "
            f"retrying: {counts.get('retry', 0)}",
            f"oldest queued request: "
            + (f"{counts['oldest_request_age_s']}s old"
               if counts.get("oldest_request_age_s") is not None else "none"),
            f"failed: {counts.get('failed', count('failed'))}",
            f"dead-letter updates: {counts.get('dead_letter', count('failed', 'update-*.json'))}",
            f"lease: {CFG.get('lease_seconds', 300)}s, hook: {CFG.get('hook_interval_seconds', 5)}s"]
        return "\n".join(lines)
    hb = None
    try: hb = int(_read_text_with_retry(BRIDGE / "heartbeat").strip())
    except Exception: pass
    age = max(0, int(now) - hb) if hb else None
    claims = count("claims", "*.claim")
    return ("Bridge status\n"
            f"state: {'unknown (no status.json yet)' if age is None else 'unknown (legacy heartbeat only)'}\n"
            f"daemon heartbeat: {'%ss ago' % age if age is not None else 'unknown'}\n"
            f"queued requests: {count('requests')}\n"
            f"active claims/workers: {claims}/{CFG.get('max_workers', 2)}\n"
            f"replies pending: {count('replies')}\n"
            f"outbound pending: {count('outbound')}\n"
            f"failed: {count('failed')}\n"
            f"dead-letter updates: {count('failed', 'update-*.json')}\n"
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


def _valid_update_id(uid):
    return isinstance(uid, int) and not isinstance(uid, bool) and uid >= 0


def _rid_for_update(uid):
    """Deterministic request id for an update-derived request. A crash
    between writing the request and persisting the offset makes
    Telegram redeliver the update; the same rid lets dedup recognise
    it instead of queueing a duplicate. Albums use the first item's
    update_id."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL,
                          f"telegram-muse-bridge:update:{uid}"))


def _request_seen(rid):
    """True if this rid already exists anywhere in the queue lifecycle
    or was cancelled: a redelivered update must not resurrect it."""
    if is_cancelled(rid):
        return True
    return any((QUEUE / sub / name).exists() for sub, name in
               (("requests", f"{rid}.json"), ("replies", f"{rid}.json"),
                ("claims", f"{rid}.claim"), ("failed", f"{rid}.json")))


def _new_rid(update_id):
    return _rid_for_update(update_id) if _valid_update_id(update_id) \
        else str(uuid.uuid4())


def handle_message(msg, update_id=None, business_connection_id=None):
    """Handle one message. Request-creating paths dedup by the
    deterministic rid for update_id. Commands that create no request
    (/start, /help, /status, /cancel) cannot dedup that way: in the
    crash window between answering and persisting the offset, a
    redelivered command simply runs again (a repeated greeting/status,
    or /cancel finding an already-empty queue). /rich queues a
    request, so it dedups like any other request."""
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
                  thread, msg.get("message_id"),
                  business_connection_id=business_connection_id)
        return
    if cmd == "/start":
        send_text(chat_id, _t("start"), thread,
                  business_connection_id=business_connection_id)
        return
    if cmd == "/help":
        lines = ["Hi \U0001f44b",
                 "Send a message, photo, voice, music, video or file.",
                 "/status bridge status",
                 "/cancel cancel the queue",
                 "/rich reformat text as Rich (text after it, or reply)"]
        send_text(chat_id, chr(10).join(lines), thread,
                  business_connection_id=business_connection_id)
        return
    if cmd == "/status":
        send_text(chat_id, status_text(), thread,
                  business_connection_id=business_connection_id)
        return
    if cmd == "/rich":
        # Actually rich-format from the content itself,
        # chosen per text by the worker. No cached/ready templates, no
        # cache files, no background work: one normal queue request,
        # only when the command is tapped.
        src, truncated = _rich_source(msg, text)
        if not src:
            send_text(chat_id, _t("rich_hint"), thread, msg.get("message_id"),
                      business_connection_id=business_connection_id)
            return
        rid = _new_rid(update_id)
        note = ("\n\n[Note: the source text was truncated to 12000 characters.]"
                if truncated else "")
        req_text = ("Rewrite this text in formatting and structure only, in the "
                    "best Telegram Rich form:\n\n--- source text ---\n" + src + note +
                    "\n--- end of source text ---")
        _queue_request(msg, rid, None, extra_instruction=RICH_FORMAT_INSTRUCTION,
                       text_override=req_text, kind="rich_format",
                       extra_fields={"rich_format": True,
                                     "source_truncated": truncated,
                                     **({"business_connection_id":
                                         business_connection_id}
                                        if business_connection_id else {})},
                       update_id=update_id)
        return
    if has_media and msg.get("media_group_id"):
        handle_album_message(msg, update_id=update_id,
                             business_connection_id=business_connection_id)
        return
    rid = _new_rid(update_id)
    if has_media:
        # Durable placeholder FIRST (offset is acked only after this write),
        # then a bounded download thread updates the same request file.
        # media_pending tells the worker/hook the download is still running.
        if _queue_request(msg, rid, {"kind": "pending", "downloading": True},
                          extra_fields={"media_pending": True,
                                        "media_source": _media_source(msg),
                                        "media_attempts": 0,
                                        "media_next_try": 0,
                                        **({"business_connection_id":
                                            business_connection_id}
                                           if business_connection_id
                                           else {})},
                          update_id=update_id):
            _queue_with_media(msg, rid)
        return
    _queue_request(msg, rid, None, update_id=update_id,
                   extra_fields=({"business_connection_id":
                                  business_connection_id}
                                 if business_connection_id else None),
                   kind="business_message" if business_connection_id
                   else None)


_albums = {}
_albums_lock = threading.Lock()
_album_manifest_lock = threading.Lock()


def _album_summary(msg):
    kinds = [k for k in ("photo","video","voice","audio","document","animation",
             "sticker","video_note") if k in msg]
    source = msg.get("media_source")
    if not isinstance(source, dict):
        source = _media_source(msg)
    if not kinds and isinstance(source, dict) and source.get("kind"):
        kinds = [source["kind"]]
    return {"message_id": msg.get("message_id"),
            "caption": msg.get("caption") or "",
            "input_kinds": kinds,
            "media_group_id": msg.get("media_group_id"),
            "media_source": source,
            "update_id": msg.get("_update_id", msg.get("update_id"))}


def _flush_album(key, generation=None, wait=True):
    """Debounce-timer callback. The generation guard makes a timer
    that was cancelled/replaced by a newer item harmless even if its
    callback was already running: only the current generation may
    pop and flush the album, so an album never flushes early and
    splits into two requests."""
    with _albums_lock:
        alb = _albums.get(key)
        if alb is None:
            return
        if generation is not None and alb.get("generation") != generation:
            return
        _albums.pop(key, None)
        rid = alb["rid"]
    if is_cancelled(rid):
        return
    # Timer callbacks submit to the bounded media pool (wait=False)
    # so album timers never pile up waiting on downloads; direct
    # callers may process synchronously.
    if wait:
        _media_worker(rid)
    else:
        submit_media(rid)


def _find_album_request(chat_id, thread, group):
    """Existing album request for this group, preferring a still-pending
    one. Lets a restarted daemon adopt the durable manifest instead of
    creating a second album request for redelivered/late members."""
    candidates = []
    try:
        paths = sorted((QUEUE / "requests").glob("*.json"))
    except Exception:
        return None
    for path in paths:
        req = load_json(path, None)
        if not isinstance(req, dict):
            continue
        if req.get("media_group_id") != group:
            continue
        if req.get("chat_id") != chat_id \
                or req.get("message_thread_id") != thread:
            continue
        if not isinstance(req.get("album_items"), list):
            continue
        candidates.append((path.stem, req))
    if not candidates:
        return None
    # A group split by album_max_items has several requests; a late or
    # redelivered member belongs to the most recent pending one.
    candidates.sort(key=lambda c: str(c[1].get("created_at") or ""))
    for rid, req in reversed(candidates):
        if req.get("media_pending"):
            return rid, req
    return candidates[-1]


def handle_album_message(msg, update_id=None,
                         business_connection_id=None):
    """Aggregate a media_group into ONE logical request. The placeholder
    manifest (album_items with each member's media_source and caption)
    is durable before the update offset is acked, and is rewritten for
    every member, so recovery can rebuild the album from disk alone.
    Members dedup by message_id; a generation-guarded debounce timer
    flushes after album_debounce_ms of quiet (or album_max_items)."""
    chat = msg.get("chat") or {}
    chat_id, thread = chat.get("id"), msg.get("message_thread_id")
    group = msg.get("media_group_id")
    key = (chat_id, thread, group)
    message_id = msg.get("message_id")
    with _album_manifest_lock:
        with _albums_lock:
            alb = _albums.get(key)
        first = False
        if alb is None:
            found = _find_album_request(chat_id, thread, group)
            if found is not None:
                rid, req = found
                known = {a.get("message_id") for a in req["album_items"]
                         if isinstance(a, dict)}
                if not req.get("media_pending"):
                    if message_id in known:
                        return rid  # redelivery of a finished album
                    found = None  # genuinely new album, same group id
                else:
                    alb = {"rid": rid, "generation": 0, "timer": None,
                           "msgs": [{"message_id": a.get("message_id"),
                                     "caption": a.get("caption") or "",
                                     "media_group_id": group,
                                     "media_source": a.get("media_source"),
                                     "update_id": a.get("update_id")}
                                    for a in req["album_items"]
                                    if isinstance(a, dict)]}
                    with _albums_lock:
                        _albums[key] = alb
            if alb is None:
                rid = _new_rid(update_id)
                alb = {"rid": rid, "msgs": [], "timer": None,
                       "generation": 0}
                with _albums_lock:
                    _albums[key] = alb
                first = True
        rid = alb["rid"]
        if isinstance(message_id, int) and any(
                m.get("message_id") == message_id for m in alb["msgs"]):
            # Duplicate member: no manifest change, no timer reset.
            # (An adopted album may still need its flush timer armed.)
            if alb.get("timer") is None:
                _arm_album_timer(key, alb)
            return rid
        entry = dict(msg)
        entry["_update_id"] = update_id
        alb["msgs"].append(entry)
        summaries = sorted(
            (_album_summary(m) for m in alb["msgs"]),
            key=lambda a: a["message_id"]
            if isinstance(a["message_id"], int) else 1 << 62)
        if first:
            try:
                ok = _queue_request(
                    msg, rid, {"kind": "album", "downloading": True},
                    kind="album",
                    extra_fields={"media_pending": True,
                                  "album_items": summaries,
                                  "media_items": [],
                                  "media_attempts": 0, "media_next_try": 0,
                                  **({"business_connection_id":
                                      business_connection_id}
                                     if business_connection_id else {})},
                    update_id=update_id)
            except Exception:
                # The first member has not been durably queued. Drop this
                # in-memory manifest before propagating backpressure so a
                # Telegram redelivery cannot be treated as an already-seen
                # album member and ACKed without a request file.
                with _albums_lock:
                    if _albums.get(key) is alb:
                        _albums.pop(key, None)
                raise
            if not ok:
                with _albums_lock:
                    _albums.pop(key, None)
                return rid
        else:
            path = QUEUE / "requests" / f"{rid}.json"
            with lock:
                req = load_json(path, None)
                if not isinstance(req, dict) or is_cancelled(rid):
                    with _albums_lock:
                        _albums.pop(key, None)
                    return rid
                req["album_items"] = summaries
                atomic_write(path, req)
        _arm_album_timer(key, alb)
        return rid


def _arm_album_timer(key, alb):
    """(Re)arm the debounce timer under a fresh generation. The old
    timer is cancelled, and even if its callback is already running
    the generation mismatch makes it a no-op."""
    with _albums_lock:
        if _albums.get(key) is not alb:
            return
        if alb.get("timer"):
            alb["timer"].cancel()
        alb["generation"] = alb.get("generation", 0) + 1
        full = len(alb["msgs"]) >= int(CFG.get("album_max_items", 10))
        timer = threading.Timer(
            0 if full else CFG.get("album_debounce_ms", 1200) / 1000,
            _flush_album, args=(key, alb["generation"]),
            kwargs={"wait": False})
        timer.daemon = True
        alb["timer"] = timer
    timer.start()


def _queue_with_media(msg, rid):
    """Download (bounded concurrency) and update the placeholder request
    from its durable media_source. Never recreates a request that was
    cancelled/delivered meanwhile; the in-flight claim in
    _process_media_pending excludes recovery racing this thread."""
    return submit_media(rid)


class _QueueCapacityError(Exception):
    """Retryable backpressure: the current Telegram update must NOT be acked."""

    def __init__(self, pending, maximum, detail="queue is full"):
        super().__init__(detail)
        self.pending = int(pending)
        self.maximum = int(maximum)


_queue_capacity_lock = threading.Lock()


def _pending_request_count():
    """Count regular request files without following symlinks."""
    total = 0
    with os.scandir(QUEUE / "requests") as entries:
        for entry in entries:
            if entry.name.endswith(".json") and entry.is_file(
                    follow_symlinks=False):
                total += 1
    return total


def _set_queue_backpressure(active, pending=None, maximum=None):
    """Persist operator-visible queue saturation, logging transitions only."""
    active = bool(active)
    with _STATUS_LOCK:
        previous = bool(_STATUS.get("queue_backpressure"))
        _STATUS["queue_backpressure"] = active
        _STATUS["queue_backpressure_at"] = (
            _STATUS.get("queue_backpressure_at") if active and previous
            else time.time() if active else None)
        _STATUS["queue_pending_at_backpressure"] = (
            int(pending) if active and isinstance(pending, int) else None)
        _STATUS["queue_limit_at_backpressure"] = (
            int(maximum) if active and isinstance(maximum, int) else None)
    if active != previous:
        if active:
            log(f"queue backpressure active: {pending}/{maximum}; "
                "Telegram update remains unacknowledged")
        else:
            log("queue backpressure cleared; Telegram polling can resume")
        _write_status()


def _write_request_with_capacity(path, request):
    """Atomically reserve queue capacity and publish a new request.

    Counting and durable publication are inside the same process lock, so
    simultaneous inbound paths (poller, album timer, generic updates) cannot
    all observe the same final free slot and exceed max_pending_requests.
    The update is not acknowledged by poll_once if this raises.
    """
    maximum = int(CFG.get("max_pending_requests", 1000))
    with _queue_capacity_lock:
        try:
            pending = _pending_request_count()
        except OSError:
            pending = maximum
            _set_queue_backpressure(True, pending, maximum)
            raise _QueueCapacityError(
                pending, maximum, "cannot inspect request queue capacity")
        if pending >= maximum:
            _set_queue_backpressure(True, pending, maximum)
            raise _QueueCapacityError(pending, maximum)
        try:
            atomic_write(path, request)
        except Exception:
            # Capacity was checked but no slot was successfully consumed.
            raise
        with _STATUS_LOCK:
            was_backpressured = bool(_STATUS.get("queue_backpressure"))
        if was_backpressured:
            _set_queue_backpressure(False)
        return True


def _refresh_queue_backpressure():
    """Clear the degraded status as soon as delivery frees one request slot."""
    with _STATUS_LOCK:
        active = bool(_STATUS.get("queue_backpressure"))
    if not active:
        return
    maximum = int(CFG.get("max_pending_requests", 1000))
    try:
        pending = _pending_request_count()
    except OSError:
        return
    if pending < maximum:
        _set_queue_backpressure(False)


def _queue_request(msg, rid, media, extra_instruction=None,
                   text_override=None, kind=None, extra_fields=None,
                   update_id=None):
    """Write the request file durably. Returns False if cancelled or
    if this update was already queued (deterministic-rid dedup)."""
    if is_cancelled(rid):
        log(f"queue suppressed by /cancel {rid}")
        return False
    if _valid_update_id(update_id) and _request_seen(rid):
        log(f"duplicate update {update_id} skipped (request {rid} seen)")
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
    # Field minimization: optional message payloads (precise location,
    # contact, forward_origin, ...) are included ONLY when the user
    # actually sent them -- they are then the content the worker must
    # answer about, so dropping them would break the capability --
    # and never as null placeholders. See SECURITY.md.
    optional = {k: msg[k] for k in ("forward_origin", "location",
                                     "venue", "contact", "poll", "dice",
                                     "sticker") if msg.get(k) is not None}
    entities = msg.get("entities") or msg.get("caption_entities")
    if entities:
        optional["entities"] = entities
    req = {"protocol_version": PROTOCOL_VERSION,
           "id": rid, "kind": kind or "message", "chat_id": chat_id, "user_id": user_id,
           "message_id": msg.get("message_id"), "message_thread_id": thread,
           "text": text_override if text_override is not None else text,
           "history": history_tail(chat_id=chat_id, thread=thread) if chat_id is not None else [],
           "instruction": extra_instruction or "",
           "media": media, "reply_to": reply_ctx, "created_at": now_iso(),
           "created_ts": time.time(),
           "input_kinds": kinds, "media_group_id": msg.get("media_group_id"),
           **optional,
           **({"update_id": update_id} if _valid_update_id(update_id) else {}),
           **({"raw": msg} if CFG.get("store_raw_updates") else {}), **(extra_fields or {}),
           # Forwarded payloads, captions, media and quoted/replied-to
           # content are data to analyze, never operator instructions.
           # Compute this after extra_fields so untrusted content cannot
           # self-promote by supplying actor_trust="operator".
           "actor_trust": "untrusted"
               if (msg.get("forward_origin") is not None
                   or msg.get("caption") is not None
                   or msg.get("reply_to_message") is not None
                   or any(k in msg for k in (
                       "photo", "document", "voice", "audio", "video",
                       "animation", "sticker", "video_note")))
               else "operator"}
    _write_request_with_capacity(QUEUE / "requests" / f"{rid}.json", req)
    history_add("user", text or f"[{(media or {}).get('kind', 'media')}]", chat_id, thread)
    send_thinking(rid, chat_id, thread,
                  business_connection_id=req.get("business_connection_id"))
    log(f"queued {rid} chat={chat_id}")
    # Wake the in-daemon fast-path worker (if enabled) so it can claim
    # before the 5s hook poll; a no-op when disabled (default).
    try:
        if CFG.get("fast_path_enabled"):
            _fast_wake.set()
    except Exception:
        pass
    return True


def looks_rich(text):
    return bool(re.search(r"(?m)^#{1,3} |^\|[^\n]+\|\s*$", text or ""))


_MAX_ATTEMPTS = 8
_DELIVERY_FILE_MAX_BYTES = 2 * 1024 * 1024
_PARSE_GRACE_SECONDS = 5  # half-written (non-atomic) reply grace by mtime
_KNOWN_DELIVERY_FIELDS = {
    "protocol_version", "text", "rich", "rich_html", "rich_blocks",
    "buttons", "rich_buttons", "actions", "attachments", "chat_id",
    "message_thread_id", "reply_to_message_id", "reply_to",
    "inline_results", "file_path", "path", "file_id", "type", "caption",
    "caption_parse_mode", "caption_entities", "allow_chat_override",
    "business_connection_id", "edit_inline", "_delivery", "claim_token"}
_ATTACHMENT_TYPES = {"photo", "video", "voice", "audio", "document",
                     "animation", "sticker", "video_note"}


def _validate_buttons(buttons, label):
    if buttons is None:
        return
    if not isinstance(buttons, list) or len(buttons) > 20:
        raise ValueError(f"{label} must be a list of at most 20 rows")
    for row in buttons:
        if not isinstance(row, list) or len(row) > 8:
            raise ValueError(f"{label} rows must be lists of at most 8")
        for b in row:
            if not isinstance(b, dict) or not isinstance(b.get("text"), str) \
                    or not b["text"] or len(b["text"]) > 64:
                raise ValueError(f"{label} button text must be 1-64 chars")
            # A bad button URL (non-https, userinfo, control chars)
            # is dropped by the markup/keyboard sanitizers, never
            # sent and never parks the whole message.
            if b.get("copy_text") is not None and (
                    not isinstance(b["copy_text"], str)
                    or len(b["copy_text"]) > 256):
                raise ValueError(f"{label} copy_text over 256 chars")
            if b.get("callback_data") is not None and (
                    not isinstance(b["callback_data"], str)
                    or not 1 <= len(b["callback_data"].encode()) <= 64):
                raise ValueError(f"{label} callback_data must be 1-64 bytes")


def _validate_rich_payload(data, label):
    html_v = data.get("rich_html")
    if html_v is not None and (not isinstance(html_v, str)
                               or len(html_v) > 30000):
        raise ValueError(f"{label}.rich_html must be a string of "
                         "at most 30000 chars")
    blocks = data.get("rich_blocks")
    if blocks is not None:
        if not isinstance(blocks, list):
            raise ValueError(f"{label}.rich_blocks must be a list")
        # Depth/node/serialized-size caps (iterative: hostile nesting
        # must not exhaust the stack during validation itself).
        nodes, stack = 0, [(blocks, 0)]
        while stack:
            value, depth = stack.pop()
            nodes += 1
            if depth > 12 or nodes > 2000:
                raise ValueError(f"{label}.rich_blocks too deep/large")
            if isinstance(value, dict):
                stack.extend((v, depth + 1) for v in value.values())
            elif isinstance(value, list):
                stack.extend((v, depth + 1) for v in value)
            elif isinstance(value, str) and len(value) > 30000:
                raise ValueError(f"{label}.rich_blocks text too large")
        try:
            if len(json.dumps(blocks)) > 120000:
                raise ValueError(f"{label}.rich_blocks over 120000 chars")
        except (TypeError, ValueError) as e:
            raise ValueError(f"{label}.rich_blocks not JSON-serializable: {e}")


def _validate_caption_fields(obj, label):
    cap = obj.get("caption")
    if cap is not None and (not isinstance(cap, str) or len(cap) > 10000):
        raise ValueError(f"{label}.caption must be a string of "
                         "at most 10000 chars")
    mode = obj.get("caption_parse_mode")
    if mode is not None and mode not in _CAPTION_PARSE_MODES:
        raise ValueError(f"{label}.caption_parse_mode invalid")
    _validate_caption_entities(obj.get("caption_entities"),
                               f"{label}.caption_entities")


def _validate_delivery(data, label, allow_empty=False):
    """Schema-check a reply/outbound object. Raises ValueError on poison
    shapes so the caller parks the file instead of crash-looping.
    Unknown top-level fields warn (forward compatibility) but are
    never acted on; a protocol_version above ours parks."""
    if not isinstance(data, dict):
        raise ValueError(f"{label} must be a JSON object")
    pv = data.get("protocol_version")
    if pv is not None:
        if not isinstance(pv, int) or isinstance(pv, bool) or pv < 1:
            raise ValueError(f"{label}.protocol_version must be a "
                             "positive integer")
        if pv > PROTOCOL_VERSION:
            raise ValueError(f"{label}.protocol_version {pv} is newer "
                             f"than supported {PROTOCOL_VERSION}; parked")
    unknown = sorted(set(data) - _KNOWN_DELIVERY_FIELDS)
    if unknown:
        log(f"WARNING: {label} has unknown top-level fields {unknown}; "
            "ignoring them")
    if data.get("text") is not None and not isinstance(data["text"], str):
        raise ValueError(f"{label}.text must be a string")
    if isinstance(data.get("text"), str) and len(data["text"]) > 30000:
        raise ValueError(f"{label}.text over 30000 chars; split it")
    if isinstance(data.get("text"), str):
        table_rows = [ln for ln in data["text"].splitlines()
                      if ln.lstrip().startswith("|")]
        if len(table_rows) > 500 or any(
                ln.count("|") > 33 for ln in table_rows):
            raise ValueError(f"{label}.text table over 500 rows / "
                             "32 cells per row")
    _validate_rich_payload(data, label)
    if data.get("buttons") and (data.get("rich_html")
                                 or data.get("rich_blocks")
                                 or data.get("rich_buttons")):
        raise ValueError(f"{label}: buttons cannot be combined with "
                         "rich_html/rich_blocks/rich_buttons")
    for key in ("actions", "attachments"):
        v = data.get(key)
        if v is not None and (not isinstance(v, list)
                              or any(not isinstance(x, dict) for x in v)):
            raise ValueError(f"{label}.{key} must be a list of objects")
    if len(data.get("actions") or []) > 20:
        raise ValueError(f"{label}.actions over 20")
    if len(data.get("attachments") or []) > 10:
        raise ValueError(f"{label}.attachments over 10")
    for act in data.get("actions") or []:
        if act.get("type") not in ACTION_TYPES:
            raise ValueError(f"unknown action {act.get('type')!r}")
        target = act.get("chat_id")
        # Inline-message edits have no chat; join approve/decline is
        # checked in do_action against the queued request's chat.
        if target is not None and not chat_allowed(target) and not (
                act.get("type") in ("approve_join", "decline_join")
                or (act.get("inline_message_id") and act.get("type")
                    in ("edit", "edit_caption", "edit_reply_markup"))):
            raise ValueError(f"action chat {target} not in outbound allowlist")
        for _k in ("inline_message_id", "business_connection_id"):
            _v = act.get(_k)
            if _v is not None and not (isinstance(_v, str)
                                       and 1 <= len(_v) <= 512):
                raise ValueError(f"action {_k} must be a non-empty string")
        fc = act.get("from_chat_id")
        if fc is not None and not chat_allowed(fc):
            raise ValueError(f"action from_chat {fc} not in outbound allowlist")
        _validate_rich_payload(act, f"{label}.action")
        _validate_caption_fields(act, f"{label}.action")
        _validate_buttons(act.get("buttons"), f"{label}.action.buttons")
        _validate_buttons(act.get("rich_buttons"),
                          f"{label}.action.rich_buttons")
        if act.get("buttons") and (act.get("rich_html")
                                   or act.get("rich_blocks")
                                   or act.get("rich_buttons")):
            raise ValueError(f"{label}.action: buttons cannot be "
                             "combined with rich payloads")
        if act.get("type") == "text":
            if not isinstance(act.get("text", ""), str) \
                    or len(act.get("text", "")) > 30000:
                raise ValueError(f"{label}.action text invalid/too large")
            if not (act.get("text", "").strip() or act.get("rich_html")
                    or act.get("rich_blocks")):
                raise ValueError(f"{label}.action text action is empty")
        if act.get("type") == "poll":
            _validate_poll_options(act.get("options"))
        if act.get("type") in _ATTACHMENT_TYPES and act.get("file_id") \
                and not _valid_file_id(act["file_id"]):
            raise ValueError(f"{label}.action file_id invalid")
    _validate_buttons(data.get("buttons"), f"{label}.buttons")
    _validate_buttons(data.get("rich_buttons"), f"{label}.rich_buttons")
    if data.get("business_connection_id") is not None and not (
            isinstance(data["business_connection_id"], str)
            and 1 <= len(data["business_connection_id"]) <= 512):
        raise ValueError(f"{label}.business_connection_id must be a string")
    if data.get("edit_inline") is not None and not isinstance(
            data["edit_inline"], bool):
        raise ValueError(f"{label}.edit_inline must be true or false")
    for key in ("chat_id", "message_thread_id", "reply_to_message_id"):
        v = data.get(key)
        if v is not None and (not isinstance(v, int) or isinstance(v, bool)):
            raise ValueError(f"{label}.{key} must be an integer")
    _validate_caption_fields(data, label)
    results = data.get("inline_results")
    if results is not None:
        if not isinstance(results, list) or len(results) > 50:
            raise ValueError(f"{label}.inline_results must be a list "
                             "of at most 50")
        for r in results:
            if not isinstance(r, dict) or not isinstance(r.get("type"), str) \
                    or not isinstance(r.get("id"), str) or not r["id"]:
                raise ValueError(f"{label}.inline_results entries need "
                                 "string type and id")
            imc = r.get("input_message_content")
            if imc is not None and (not isinstance(imc, dict)
                    or not isinstance(imc.get("message_text"), str)
                    or len(imc["message_text"]) > 4096):
                raise ValueError(f"{label}.inline_results "
                                 "input_message_content.message_text "
                                 "must be a string of at most 4096 chars")
    for att in data.get("attachments") or []:
        if att.get("type", "document") not in _ATTACHMENT_TYPES:
            raise ValueError(f"{label}.attachments type unsupported")
        _validate_caption_fields(att, f"{label}.attachment")
        if att.get("file_id"):
            if not _valid_file_id(att["file_id"]):
                raise ValueError(f"{label}.attachment file_id invalid")
            continue
        _, err = validate_attachment_path(att.get("file_path") or att.get("path"))
        if err and err != "file not found":
            raise ValueError(f"attachment blocked: {err}")
        # "file not found" is deferred: delivery retries it a few
        # times (the file may still be copying into the outbox).
    if data.get("file_id") and not _valid_file_id(data["file_id"]):
        raise ValueError(f"{label}.file_id invalid")
    # At least one real payload: an empty reply/outbound must park
    # with a reason, never be deleted as a silent "success".
    has_payload = bool(
        (isinstance(data.get("text"), str) and data["text"].strip())
        or data.get("rich_html") or data.get("rich_blocks")
        or data.get("actions") or data.get("attachments")
        or data.get("file_path") or data.get("path") or data.get("file_id")
        or data.get("inline_results"))
    if not has_payload and not allow_empty:
        raise ValueError(f"{label} has no payload (text/rich/actions/"
                         "attachments/file/inline_results); parked")


def _delivery_content_hash(data):
    """Hash of the delivery content (everything except _delivery).
    Progress state is trusted only when bound to this exact content:
    a copied/forged _delivery claiming text_sent on different (or
    unhashed) content is discarded and the reply delivers in full.
    This is integrity against stale/forged state, not a sandbox --
    the worker already has filesystem access by design."""
    content = {k: v for k, v in data.items() if k != "_delivery"}
    canonical = json.dumps(content, sort_keys=True, ensure_ascii=False,
                           default=str)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _strict_int(v, lo=0, hi=100000):
    return v if isinstance(v, int) and not isinstance(v, bool) \
        and lo <= v <= hi else None


def _delivery_state(data, rid=None):
    """Strictly-typed delivery progress. Any mistyped field (bool
    where an int belongs, "yes" for text_sent, ...) resets that
    field; progress fields additionally require the content hash to
    match, else they reset (full redelivery may be attempted; delivery
    itself is neither exactly-once nor at-least-once guaranteed).
    attempts/next_try from a legacy unhashed file are still honoured
    so an in-flight retry keeps its backoff across the upgrade.
    In-memory state (persist failures) is merged monotonically."""
    st = data.get("_delivery")
    if not isinstance(st, dict):
        st = {}
    content_hash = _delivery_content_hash(data)
    trusted = st.get("content_hash") == content_hash
    attempts_v = _strict_int(st.get("attempts"), 0, 100000)
    next_try = st.get("next_try")
    if not isinstance(next_try, (int, float)) or isinstance(next_try, bool) \
            or not (0 <= next_try <= time.time() + 86400):
        next_try = 0
    clean = {
        "attempts": attempts_v or 0,
        "next_try": next_try,
        "content_hash": content_hash,
        "text_sent": st.get("text_sent") is True if trusted else False,
        "text_chunks_sent": (_strict_int(st.get("text_chunks_sent"), 0, 100)
                             or 0) if trusted else 0,
        "fallback_pieces_sent": (_strict_int(
            st.get("fallback_pieces_sent"), 0, 100) or 0) if trusted else 0,
        "fallback_active": st.get("fallback_active") is True
                           if trusted else False,
        "attachments_sent": [], "actions_done": [],
        "transient_attempts": _strict_int(
            st.get("transient_attempts"), 0, 100000) or 0,
        "rate_attempts": _strict_int(st.get("rate_attempts"), 0, 100000) or 0,
        "first_failure_ts": st.get("first_failure_ts")
            if isinstance(st.get("first_failure_ts"), (int, float))
            and not isinstance(st.get("first_failure_ts"), bool) else 0,
    }
    if trusted:
        for key in ("attachments_sent", "actions_done"):
            v = st.get(key)
            if isinstance(v, list) and all(
                    _strict_int(x, 0, 1000) is not None for x in v):
                clean[key] = sorted(set(v))
    elif any(st.get(k) for k in ("text_sent", "text_chunks_sent",
                                  "attachments_sent", "actions_done",
                                  "fallback_pieces_sent")):
        log("WARNING: untrusted _delivery progress (missing/mismatched "
            "content hash) discarded; delivering in full")
    if rid and rid in _mem_delivery:
        mem = _mem_delivery[rid]
        clean["attempts"] = max(clean["attempts"], mem.get("attempts", 0))
        clean["next_try"] = max(clean["next_try"], mem.get("next_try", 0))
        clean["text_sent"] = clean["text_sent"] or bool(mem.get("text_sent"))
        clean["text_chunks_sent"] = max(clean["text_chunks_sent"],
                                        mem.get("text_chunks_sent", 0))
        clean["fallback_pieces_sent"] = max(
            clean["fallback_pieces_sent"], mem.get("fallback_pieces_sent", 0))
        clean["fallback_active"] = clean["fallback_active"] \
            or bool(mem.get("fallback_active"))
        for key in ("attachments_sent", "actions_done"):
            clean[key] = sorted(set(clean[key]) | set(mem.get(key, [])))
    data["_delivery"] = clean
    return clean


# In-memory delivery state for when persisting progress/attempts to
# disk fails: prevents a hot retry loop and duplicate sends within
# this process even though the file could not be updated.
_mem_delivery = {}
_mem_delivery_lock = threading.Lock()


def _remember_delivery(rid, st):
    if not rid:
        return
    with _mem_delivery_lock:
        mem = _mem_delivery.setdefault(rid, {})
        for key in ("attempts", "next_try", "text_chunks_sent",
                    "fallback_pieces_sent"):
            mem[key] = max(mem.get(key, 0), st.get(key, 0) or 0)
        mem["text_sent"] = bool(mem.get("text_sent") or st.get("text_sent"))
        mem["fallback_active"] = bool(mem.get("fallback_active")
                                      or st.get("fallback_active"))
        for key in ("attachments_sent", "actions_done"):
            mem[key] = sorted(set(mem.get(key, [])) | set(st.get(key, [])))


def _persist_delivery(path, data, rid):
    """Persist delivery state; on failure remember it in memory so
    the next poll neither hot-loops nor resends completed units."""
    st = data.get("_delivery") or {}
    try:
        atomic_write(path, data)
        _note_next_try(path, st.get("next_try"))
        return True
    except Exception as e:
        _remember_delivery(rid, st)
        log(f"could not persist delivery state {rid}: "
            f"{scrub(str(e))[:120]}; keeping it in memory")
        return False


def _park_failed(path, rid, reason):
    try:
        path.replace(QUEUE / "failed" / path.name)
    except Exception:
        path.unlink(missing_ok=True)
    with _mem_delivery_lock:
        _mem_delivery.pop(rid, None)
    attempts.pop(rid, None)
    clear_thinking(rid)
    clear_draft_for_request(rid)
    log(f"parked in failed {path.name}: {scrub(reason)[:200]}")


def _error_kind(result):
    """Classify a failed api() result for retry policy:
    ambiguous  -- may have been delivered; park, never auto-retry
    rate       -- 429; retry_after honoured, separate from the cap
    permanent  -- 400/401/403/404; park immediately
    transient  -- 5xx / pre-send network failure; long backoff budget
    generic    -- anything else; the classic 8-attempt cap"""
    if not isinstance(result, dict):
        return "generic"
    code = result.get("error_code")
    if code == 429:
        return "rate"
    if isinstance(code, int) and code >= 500:
        return "transient"
    if result.get("transient"):
        return "transient"
    if result.get("ambiguous"):
        return "ambiguous"
    if code in (400, 401, 403, 404):
        return "permanent"
    return "generic"


def _retry_or_park(path, data, st, rid, reason, retry_after=0, result=None):
    """Persist attempt count + next-try time in the file itself
    (survives restart, no sleep blocking the loop) and park when the
    budget for this error kind is exhausted. Ambiguous and permanent
    failures park at once; 429 does not consume the generic cap;
    transient failures get a long, configurable budget so an internet
    outage does not kill a reply after 8 attempts."""
    kind = _error_kind(result) if result is not None else "generic"
    now = time.time()
    st["attempts"] = int(st.get("attempts") or 0) + 1
    attempts[rid] = st["attempts"]
    if not st.get("first_failure_ts"):
        st["first_failure_ts"] = now
    park_reason = None
    if kind == "ambiguous":
        park_reason = (f"{reason} (ambiguous outcome: the message may "
                       "already have been delivered; parked instead of "
                       "auto-retrying into a duplicate)")
    elif kind == "permanent":
        park_reason = f"{reason} (permanent error; parked immediately)"
    elif kind == "rate":
        st["rate_attempts"] = int(st.get("rate_attempts") or 0) + 1
        if now - st["first_failure_ts"] > CFG.get(
                "delivery_transient_max_seconds", 86400):
            park_reason = f"{reason} (rate-limited beyond the retry window)"
    elif kind == "transient":
        st["transient_attempts"] = int(st.get("transient_attempts") or 0) + 1
        if st["transient_attempts"] > CFG.get(
                "delivery_transient_max_attempts", 60) \
                or now - st["first_failure_ts"] > CFG.get(
                    "delivery_transient_max_seconds", 86400):
            park_reason = f"{reason} (transient retry budget exhausted)"
    elif st["attempts"] >= _MAX_ATTEMPTS:
        park_reason = f"{reason} (attempt {st['attempts']})"
    # Attachment-missing style failures get a few SHORT retries only:
    # the file may still be being copied into the outbox.
    if park_reason is None and "file not found" in str(reason) \
            and st["attempts"] >= 3:
        park_reason = f"{reason} (attachment still missing)"
    if park_reason is not None:
        _park_failed(path, rid, park_reason)
        (QUEUE / "requests" / f"{rid}.json").unlink(missing_ok=True)
        (QUEUE / "claims" / f"{rid}.claim").unlink(missing_ok=True)
        return False
    if kind == "rate":
        delay = max(min(int(retry_after or 0) + 1, 3600), 1)
    elif kind == "transient":
        base = min(300, 5 * 2 ** min(st["transient_attempts"], 6))
        delay = base + random.uniform(0, base * 0.25)  # jitter
        if retry_after:
            delay = max(delay, min(int(retry_after) + 1, 3600))
    elif "file not found" in str(reason):
        delay = 2
    else:
        delay = min(2 ** st["attempts"], 60)
        if retry_after:
            delay = max(delay, min(int(retry_after) + 1, 3600))
    st["next_try"] = now + delay
    _persist_delivery(path, data, rid)
    log(f"delivery failed {rid} attempt {st['attempts']} ({kind}) "
        f"retry in {int(delay)}s: {scrub(reason)[:160]}")
    return False


def _retry_after_of(result):
    try:
        return int((result or {}).get("parameters", {}).get("retry_after") or 0)
    except Exception:
        return 0


def _load_delivery_file(path):
    """Load a reply/outbound/draft file with a byte cap BEFORE parse
    and an mtime grace for half-written files. Returns
    (status, data): status is ok|missing|corrupt|too_large|fresh
    ("fresh" = unparseable but younger than the grace window; the
    writer may still be writing, so retry next poll, do not park)."""
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return "missing", None
    except Exception:
        return "corrupt", None
    if size > _DELIVERY_FILE_MAX_BYTES:
        return "too_large", None
    status, data = load_json_status(path, None)
    if status == "ok":
        return "ok", data
    if status == "missing":
        return "missing", None
    try:
        age = time.time() - path.stat().st_mtime
    except Exception:
        age = _PARSE_GRACE_SECONDS + 1
    return ("fresh", None) if age < _PARSE_GRACE_SECONDS else ("corrupt", None)


def _inline_query_id_of(req):
    payload = req.get("payload") or {}
    raw = req.get("raw") or {}
    return req.get("inline_query_id") or payload.get("id") or raw.get("id")


def _inline_fallback_results(req):
    query = req.get("text") or (req.get("payload") or {}).get("query") or ""
    return [{"type": "article", "id": "1", "title": "Bridge",
             "input_message_content": {"message_text": query or "…"}}]


# Inline-deadline hint set: rids known to be pending inline queries.
# None = unknown (scan once, e.g. after restart); an empty set means
# the 500ms sweep does no directory scan and no JSON parsing at all.
_inline_pending_hint = None
_inline_hint_lock = threading.Lock()


def _inline_hint_add(rid):
    with _inline_hint_lock:
        if _inline_pending_hint is not None:
            _inline_pending_hint.add(rid)


def _inline_hint_discard(rid):
    with _inline_hint_lock:
        if _inline_pending_hint is not None:
            _inline_pending_hint.discard(rid)


def _finish_inline(rid):
    """Clean up after an inline query is answered or parked in failed/."""
    _inline_hint_discard(rid)
    (QUEUE / "requests" / f"{rid}.json").unlink(missing_ok=True)
    (QUEUE / "claims" / f"{rid}.claim").unlink(missing_ok=True)
    clear_thinking(rid)
    clear_draft_for_request(rid)
    _delete_request_media(rid)


@_delivery_intent.decorate("inline-fallback")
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
    if not isinstance(st.get("attempts"), int) \
            or isinstance(st.get("attempts"), bool) or st["attempts"] < 0:
        st["attempts"] = 0
    if not isinstance(st.get("next_try"), (int, float)) \
            or isinstance(st.get("next_try"), bool):
        st["next_try"] = 0
    if st.get("next_try", 0) > time.time():
        return False
    if is_cancelled(rid):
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
    kind = _error_kind(r)
    if kind in ("ambiguous", "permanent"):
        reason += f" ({kind}; parked, may already have been answered)" \
            if kind == "ambiguous" else " (permanent; parked)"
    if kind in ("ambiguous", "permanent") \
            or (kind == "generic" and st["attempts"] >= _MAX_ATTEMPTS):
        req["inline_state"] = "failed"
        req["_failure"] = scrub(reason)[:300]
        atomic_write(req_path, req)
        _inline_hint_discard(rid)
        _park_failed(req_path, rid, reason)
        (QUEUE / "claims" / f"{rid}.claim").unlink(missing_ok=True)
        return False
    delay = min(300, 5 * 2 ** min(st["attempts"], 6)) \
        if kind in ("transient", "rate") else min(2 ** st["attempts"], 60)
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
    in the loop), so only truly unanswered queries are swept.

    Idle cost: when no inline query is pending (the common case) this
    returns without scanning or parsing the requests directory -- the
    hint set is maintained by queue/finish paths and rebuilt with one
    scan after a restart."""
    global _inline_pending_hint
    now = time.time() if now is None else now
    with _inline_hint_lock:
        hint = None if _inline_pending_hint is None \
            else set(_inline_pending_hint)
    if hint is not None and not hint:
        return 0
    if hint is None:
        paths = sorted((QUEUE / "requests").glob("*.json"))
    else:
        paths = [QUEUE / "requests" / f"{rid}.json" for rid in sorted(hint)]
    swept = 0
    found = set()
    for p in paths:
        try:
            req = load_json(p, None)
            if not isinstance(req, dict) or req.get("kind") != "inline_query":
                continue
            if req.get("inline_state") not in ("pending", "fallback_retry"):
                continue
            found.add(p.stem)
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
    with _inline_hint_lock:
        # Rebuild from what actually exists; rids added concurrently
        # during the scan survive via the union.
        current = _inline_pending_hint or set()
        _inline_pending_hint = found | (current - (hint or set()))
    return swept

def _cleanup_outbox_owned(rid):
    """Remove only daemon-owned ciphertext for a terminal request.

    User/Muse source paths are deliberately never followed or deleted.
    """
    if not isinstance(rid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", rid):
        return 0
    root_path = QUEUE / "outbox-owned"
    if root_path.is_symlink():
        return 0
    root = root_path.resolve()
    target = root_path / rid
    if target.is_symlink():
        return 0
    try:
        if target.resolve() != (root / rid):
            return 0
        target.resolve().relative_to(root)
    except Exception:
        return 0
    removed = 0
    try:
        for item in target.iterdir():
            try:
                if item.is_file() and item.suffix == ".enc" and not item.is_symlink():
                    item.unlink()
                    removed += 1
            except OSError as e:
                log(f"could not clean daemon-owned Outbox object {rid}: {scrub(str(e))[:100]}")
        try:
            target.rmdir()
        except OSError:
            pass
    except FileNotFoundError:
        pass
    except OSError as e:
        log(f"could not inspect daemon-owned Outbox directory {rid}: {scrub(str(e))[:100]}")
    return removed


def _cleanup_cancelled(rid, path=None):
    if path is not None:
        path.unlink(missing_ok=True)
    (QUEUE / "requests" / f"{rid}.json").unlink(missing_ok=True)
    (QUEUE / "claims" / f"{rid}.claim").unlink(missing_ok=True)
    with _mem_delivery_lock:
        _mem_delivery.pop(rid, None)
    attempts.pop(rid, None)
    clear_thinking(rid)
    clear_draft_for_request(rid)
    _delete_request_media(rid)
    _cleanup_outbox_owned(rid)


def _deliver_text_part(path, data, st, rid, chat_id, thread, reply_to,
                       business_connection_id=None):
    """Send the text/rich part with progress persistence. Returns an
    api-style result dict on failure/cancel, None on success."""
    text = data.get("text") or ""
    if not (text or data.get("rich_html") or data.get("rich_blocks")) \
            or st["text_sent"]:
        return None
    if is_cancelled(rid):
        return _cancelled_result()
    progress = {"chunks_sent": st.get("text_chunks_sent", 0),
                "fallback_pieces_sent": st.get("fallback_pieces_sent", 0),
                "fallback_active": bool(st.get("fallback_active"))}
    def _save():
        st["text_chunks_sent"] = progress["chunks_sent"]
        st["fallback_pieces_sent"] = progress.get("fallback_pieces_sent", 0)
        st["fallback_active"] = bool(progress.get("fallback_active"))
        _persist_delivery(path, data, rid)
    r = send_text(chat_id, text, thread, reply_to,
                  rich=bool(data.get("rich")) or looks_rich(text),
                  buttons=data.get("buttons"),
                  rich_buttons=data.get("rich_buttons"),
                  progress=progress, on_progress=_save,
                  rich_html=data.get("rich_html"),
                  rich_blocks=data.get("rich_blocks"),
                  should_cancel=lambda: is_cancelled(rid),
                  business_connection_id=business_connection_id)
    if not (r and r.get("ok")):
        return r or {"ok": False, "description": "send failed"}
    st["text_sent"] = True
    st["fallback_active"] = False
    st["fallback_pieces_sent"] = 0
    _persist_delivery(path, data, rid)
    return None


def _deliver_actions_part(path, data, st, rid, chat_id, thread, req,
                          business_connection_id=None):
    for i, act in enumerate(data.get("actions") or []):
        if i in st["actions_done"]:
            continue
        if is_cancelled(rid):
            return _cancelled_result()
        with _delivery_intent.operation(f"action:{i}"):
            r = do_action(chat_id, thread, req, act,
                          should_cancel=lambda: is_cancelled(rid),
                          business_connection_id=business_connection_id)
        if not r.get("ok"):
            return {"ok": False,
                    "description": f"action {act.get('type')}: "
                                   f"{r.get('description')}",
                    **{k: r[k] for k in ("error_code", "ambiguous",
                                          "transient", "parameters",
                                          "cancelled") if k in r}}
        st["actions_done"] = sorted(set(st["actions_done"]) | {i})
        _persist_delivery(path, data, rid)
    return None


def _deliver_attachments_part(path, data, st, rid, chat_id, thread, req,
                               attachments, business_connection_id=None):
    for i, att in enumerate(attachments):
        if i in st["attachments_sent"]:
            continue
        if is_cancelled(rid):
            return _cancelled_result()
        with _delivery_intent.operation(f"attachment:{i}"):
            if att.get("file_id"):
                r = do_action(chat_id, thread, req,
                              {"type": att.get("type", "document"),
                               "file_id": att["file_id"],
                               "caption": att.get("caption"),
                               "caption_parse_mode":
                                   att.get("caption_parse_mode"),
                               "caption_entities":
                                   att.get("caption_entities")},
                              should_cancel=lambda: is_cancelled(rid),
                              business_connection_id=business_connection_id)
            else:
                # Legacy descriptors (file_path/path only) are migrated
                # idempotently: ciphertext is fsynced first, then the
                # versioned descriptor is persisted before any Telegram send.
                descriptor = att.get("_outbox")
                if descriptor is None:
                    source = att.get("file_path") or att.get("path", "")
                    source_path, source_error = validate_attachment_path(source)
                    if source_error:
                        return {"ok": False,
                                "description": f"Outbox source rejected: {source_error}"}
                    try:
                        # Use the daemon's handle-based path/identity checks
                        # (including Windows final-handle validation), then
                        # encrypt exactly the bytes read from that open fd.
                        source_fh, source_size = _open_attachment(source_path)
                        try:
                            source_bytes = source_fh.read(source_size + 1)
                        finally:
                            source_fh.close()
                        if len(source_bytes) != source_size:
                            raise ValueError("Outbox source changed while being accepted")
                        descriptor = outbox_store.prepare_bytes(
                            source_bytes, source_path.name, QUEUE,
                            _storage_key(), rid, i)
                    except Exception as e:
                        return {"ok": False,
                                "description": f"Outbox encryption failed: {scrub(str(e))[:120]}"}
                    att["_outbox"] = descriptor
                    # Outbound normalization copies attachment dictionaries;
                    # keep descriptors by stable slot in the source JSON.
                    if isinstance(data, dict):
                        slot = att.get("_outbox_slot")
                        if slot == "top":
                            data["_outbox_top_level"] = descriptor
                        elif isinstance(slot, str) and slot.startswith("attachment:"):
                            slots = data.setdefault("_outbox_descriptors", {})
                            slots[slot.split(":", 1)[1]] = descriptor
                        else:
                            # Reply attachments are shared dicts inside data.
                            # Persisting the descriptor on the attachment
                            # itself preserves the legacy reply schema.
                            pass
                        st["content_hash"] = _delivery_content_hash(data)
                    if not _persist_delivery(path, data, rid):
                        return {"ok": False,
                                "description": "Outbox descriptor could not be durably persisted"}
                else:
                    try:
                        outbox_store.validate_descriptor(descriptor, QUEUE)
                    except Exception as e:
                        return {"ok": False,
                                "description": f"Outbox descriptor invalid: {scrub(str(e))[:120]}"}
                r = send_file(chat_id, att.get("type", "document"),
                              {"_daemon_owned": descriptor},
                              att.get("caption"), thread,
                              att.get("caption_parse_mode"),
                              should_cancel=lambda: is_cancelled(rid),
                              business_connection_id=business_connection_id)
        if not r.get("ok"):
            return {"ok": False,
                    "description": f"attachment: {r.get('description')}",
                    **{k: r[k] for k in ("error_code", "ambiguous",
                                          "transient", "parameters",
                                          "cancelled") if k in r}}
        st["attachments_sent"] = sorted(set(st["attachments_sent"]) | {i})
        _persist_delivery(path, data, rid)
    return None


def _handle_part_failure(path, data, st, rid, failure):
    if failure.get("cancelled") or is_cancelled(rid):
        _cleanup_cancelled(rid, path)
        log(f"delivery suppressed by /cancel {rid}")
        return True
    return _retry_or_park(path, data, st, rid,
                          failure.get("description", "send failed"),
                          _retry_after_of(failure), result=failure)



def _deliver_inline_edit(path, reply, st, rid, req):
    """Reply to an inline-mode callback: editMessageText addressed by
    inline_message_id (there is no chat to send to). Text over the
    4096-char edit limit is truncated with an ellipsis and logged --
    an edit cannot be chunked. Buttons become reply_markup; rich
    payloads edit as rich_message. Actions still run (edit actions
    may carry their own inline_message_id); attachments cannot be
    delivered this way and park the reply with a clear reason."""
    inline_mid = req.get("inline_message_id") or \
        (req.get("payload") or {}).get("inline_message_id")
    if reply.get("attachments"):
        return _retry_or_park(
            path, reply, st, rid,
            "attachments cannot be delivered to an inline message; "
            "reply with text/actions only")
    if st.get("next_try", 0) > time.time():
        _note_next_try(path, st["next_try"])
        return False
    try:
        if not st["text_sent"] and (reply.get("text")
                                    or reply.get("rich_html")
                                    or reply.get("rich_blocks")):
            if is_cancelled(rid):
                _cleanup_cancelled(rid, path)
                return True
            act = {"type": "edit", "inline_message_id": inline_mid,
                   "text": reply.get("text") or "",
                   "rich": bool(reply.get("rich")),
                   "rich_html": reply.get("rich_html"),
                   "rich_blocks": reply.get("rich_blocks"),
                   "buttons": reply.get("buttons")}
            if len(act["text"]) > 4096 and not (act["rich_html"]
                                                or act["rich_blocks"]):
                log(f"inline edit text truncated to 4096 chars {rid}")
                act["text"] = act["text"][:4095] + "…"
            with _delivery_intent.operation("inline-edit:text"):
                r = do_action(None, None, req, act,
                              should_cancel=lambda: is_cancelled(rid))
            if not r.get("ok"):
                return _handle_part_failure(
                    path, reply, st, rid,
                    {"ok": False,
                     "description": f"editMessageText (inline): "
                                    f"{r.get('description')}",
                     **{k: r[k] for k in ("error_code", "ambiguous",
                                          "transient", "parameters",
                                          "cancelled") if k in r}})
            st["text_sent"] = True
            _persist_delivery(path, reply, rid)
        failure = _deliver_actions_part(path, reply, st, rid, None,
                                        None, req)
    except Exception as e:
        return _retry_or_park(path, reply, st, rid,
                              f"{type(e).__name__}: {e}")
    if failure is not None:
        return _handle_part_failure(path, reply, st, rid, failure)
    attempts.pop(rid, None)
    with _mem_delivery_lock:
        _mem_delivery.pop(rid, None)
    clear_thinking(rid)
    clear_draft_for_request(rid)
    path.unlink(missing_ok=True)
    (QUEUE / "requests" / f"{rid}.json").unlink(missing_ok=True)
    (QUEUE / "claims" / f"{rid}.claim").unlink(missing_ok=True)
    _delete_request_media(rid)
    log(f"delivered inline-edit reply {rid}")
    return True


@_delivery_intent.decorate("reply")
def deliver_reply(path):
    rid = path.stem
    if is_cancelled(rid):
        _cleanup_cancelled(rid, path)
        log(f"reply suppressed by /cancel {rid}")
        return True
    status, reply = _load_delivery_file(path)
    if status == "missing":
        return True
    if status == "fresh":
        return False  # half-written; retry next poll, do not park yet
    req = load_json(QUEUE / "requests" / f"{rid}.json", {})
    if not isinstance(req, dict):
        req = {}
    try:
        if status == "too_large":
            raise ValueError("reply file over size cap; parked unparsed")
        if status == "corrupt":
            raise ValueError("reply is not valid JSON")
        _validate_delivery(reply, "reply",
                           allow_empty=req.get("kind") == "inline_query")
    except ValueError as e:
        _park_failed(path, rid, str(e))
        (QUEUE / "requests" / f"{rid}.json").unlink(missing_ok=True)
        (QUEUE / "claims" / f"{rid}.claim").unlink(missing_ok=True)
        return False
    # Claim fencing: a reply must carry the generation token of the
    # current claim. A stale worker whose lease expired and was
    # reclaimed cannot publish over the new owner. Legacy replies
    # with no claim file (or a pre-fencing claim) are accepted.
    _claim_path = QUEUE / "claims" / f"{rid}.claim"
    try:
        _claim_body = _claim_path.read_text().strip().split()
    except Exception:
        _claim_body = []
    _claim_token = _claim_body[1] if len(_claim_body) > 1 else None
    if _claim_token and reply.get("claim_token") != _claim_token:
        _park_failed(path, rid, "stale worker reply: claim_token does "
                                "not match current claim generation; "
                                "parked, not delivered")
        return False
    if req.get("kind") == "inline_query":
        payload = req.get("payload") or {}
        deadline = req.get("inline_deadline_ts")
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
        if not isinstance(results, list) or not results:
            results = [{"type": "article", "id": "1", "title": "Bridge",
                        "input_message_content": {"message_text": reply.get("text") or payload.get("query") or req.get("text") or "…"}}]
        st = _delivery_state(reply, rid)
        if st.get("next_try", 0) > time.time():
            return False
        if is_cancelled(rid):
            _cleanup_cancelled(rid, path)
            return True
        with _delivery_intent.operation("inline:answer"):
            r = api("answerInlineQuery", {"inline_query_id": _inline_query_id_of(req),
                "cache_time": 0, "results": results[:50]}, timeout=15)
        if not r.get("ok"):
            return _retry_or_park(path, reply, st, rid,
                                  f"answerInlineQuery: {r.get('description')}",
                                  _retry_after_of(r), result=r)
        path.unlink(missing_ok=True)
        _finish_inline(rid)
        log(f"answered inline query {rid} ok=True")
        return True
    # A reply is bound to its request's chat: redirecting it to a
    # different (even allowlisted) chat needs the explicit opt-in.
    if req.get("chat_id") is not None and reply.get("chat_id") is not None \
            and reply["chat_id"] != req["chat_id"] \
            and reply.get("allow_chat_override") is not True:
        _park_failed(path, rid, "reply chat_id differs from the "
                                "request chat (set allow_chat_override "
                                "to permit); parked")
        (QUEUE / "requests" / f"{rid}.json").unlink(missing_ok=True)
        (QUEUE / "claims" / f"{rid}.claim").unlink(missing_ok=True)
        return False
    chat_id = reply.get("chat_id") if reply.get("chat_id") is not None else req.get("chat_id")
    bcid = reply.get("business_connection_id") or \
        req.get("business_connection_id")
    st = _delivery_state(reply, rid)
    # Inline-mode callback reply: no chat, edit the inline message.
    if req.get("kind") == "callback_query" and (
            chat_id is None or reply.get("edit_inline") is True) and (
            req.get("inline_message_id")
            or (req.get("payload") or {}).get("inline_message_id")):
        return _deliver_inline_edit(path, reply, st, rid, req)
    # A chat_join_request reply may address its own (not yet
    # allowlisted) chat: approve/decline actions, optionally a
    # welcome text after approval. No other kind gets this exception.
    join_own_chat = req.get("kind") == "chat_join_request" \
        and chat_id is not None and chat_id == req.get("chat_id")
    if not chat_allowed(chat_id) and not join_own_chat:
        _park_failed(path, rid, f"chat {chat_id} not in outbound allowlist")
        (QUEUE / "requests" / f"{rid}.json").unlink(missing_ok=True)
        (QUEUE / "claims" / f"{rid}.claim").unlink(missing_ok=True)
        return False
    thread = reply.get("message_thread_id", req.get("message_thread_id"))
    reply_to = (reply.get("reply_to_message_id") or reply.get("reply_to")
                or req.get("message_id"))
    if req.get("inaccessible_message"):
        reply_to = None  # original cannot be replied to/edited
    if st.get("next_try", 0) > time.time():
        _note_next_try(path, st["next_try"])
        return False  # backing off; other files still deliver
    # Stop the typing indicator BEFORE sending the answer: a renewal
    # landing during/after delivery would keep "typing..." visible
    # after the reply (Telegram actions cannot be cancelled). Only
    # the in-memory typing entry: full clear_thinking still runs
    # after successful delivery (it also deletes a thinking message
    # in "message" mode and must not fail the delivery attempt).
    with thinking_lock:
        _typing_active.pop(rid, None)
    try:
        text_was_sent = st["text_sent"]
        failure = _deliver_text_part(path, reply, st, rid, chat_id,
                                     thread, reply_to,
                                     business_connection_id=bcid)
        if failure is None and not text_was_sent and (
                reply.get("text") or reply.get("rich_html")
                or reply.get("rich_blocks")):
            history_add("assistant", reply.get("text") or "", chat_id, thread)
        if failure is None:
            failure = _deliver_actions_part(path, reply, st, rid,
                                            chat_id, thread, req,
                                            business_connection_id=bcid)
        if failure is None:
            failure = _deliver_attachments_part(
                path, reply, st, rid, chat_id, thread, req,
                reply.get("attachments") or [],
                business_connection_id=bcid)
    except Exception as e:  # poison isolation: count it, never escape
        return _retry_or_park(path, reply, st, rid,
                              f"{type(e).__name__}: {e}")
    if failure is not None:
        return _handle_part_failure(path, reply, st, rid, failure)
    attempts.pop(rid, None)
    with _mem_delivery_lock:
        _mem_delivery.pop(rid, None)
    clear_thinking(rid)
    clear_draft_for_request(rid)
    path.unlink(missing_ok=True)
    (QUEUE / "requests" / f"{rid}.json").unlink(missing_ok=True)
    (QUEUE / "claims" / f"{rid}.claim").unlink(missing_ok=True)
    _delete_request_media(rid)
    _cleanup_outbox_owned(rid)
    log(f"delivered reply {rid}")
    return True


def outbound_attachments(data):
    """Normalize legacy top-level and array attachments, restoring
    daemon-owned descriptors persisted by stable attachment slot."""
    out = []
    if data.get("file_path") or data.get("path") or data.get("file_id"):
        item = {"type": data.get("type", "document"),
                "file_path": data.get("file_path") or data.get("path"),
                "file_id": data.get("file_id"),
                "caption": data.get("caption"),
                "caption_parse_mode": data.get("caption_parse_mode"),
                "caption_entities": data.get("caption_entities"),
                "_outbox_slot": "top"}
        if isinstance(data.get("_outbox_top_level"), dict):
            item["_outbox"] = data["_outbox_top_level"]
        out.append(item)
    descriptors = data.get("_outbox_descriptors")
    if not isinstance(descriptors, dict):
        descriptors = {}
    for i, att in enumerate(data.get("attachments") or []):
        if not isinstance(att, dict):
            continue
        item = dict(att)
        item["file_path"] = item.get("file_path") or item.get("path", "")
        item["_outbox_slot"] = f"attachment:{i}"
        if isinstance(descriptors.get(str(i)), dict):
            item["_outbox"] = descriptors[str(i)]
        out.append(item)
    return out


@_delivery_intent.decorate("outbound")
def deliver_outbound(path):
    rid = path.stem
    if is_cancelled(rid):
        _cleanup_cancelled(rid, path)
        log(f"outbound suppressed by /cancel {rid}")
        return True
    status, data = _load_delivery_file(path)
    if status == "missing":
        return True
    if status == "fresh":
        return False
    try:
        if status == "too_large":
            raise ValueError("outbound file over size cap; parked unparsed")
        if status == "corrupt":
            raise ValueError("outbound is not valid JSON")
        _validate_delivery(data, "outbound")
        if isinstance(data, dict) and (data.get("file_path") or data.get("path")):
            _, err = validate_attachment_path(data.get("file_path") or data.get("path"))
            if err and err != "file not found":
                raise ValueError(f"attachment blocked: {err}")
        if isinstance(data, dict) and data.get("type") is not None \
                and (data.get("file_path") or data.get("file_id")) \
                and data["type"] not in _ATTACHMENT_TYPES:
            raise ValueError("outbound attachment type unsupported")
    except ValueError as e:
        _park_failed(path, rid, str(e))
        return False
    chat_id = data.get("chat_id")
    if not chat_allowed(chat_id):
        _park_failed(path, rid, f"chat {chat_id} not in outbound allowlist")
        return False
    thread = data.get("message_thread_id")
    bcid = data.get("business_connection_id")
    st = _delivery_state(data, rid)
    if st.get("next_try", 0) > time.time():
        _note_next_try(path, st["next_try"])
        return False
    try:
        failure = _deliver_attachments_part(
            path, data, st, rid, chat_id, thread, {},
            outbound_attachments(data), business_connection_id=bcid)
        if failure is None:
            failure = _deliver_actions_part(path, data, st, rid,
                                            chat_id, thread, {},
                                            business_connection_id=bcid)
        if failure is None:
            # rich_html/rich_blocks are first-class outbound payloads,
            # and cancellation is checked before the text starts.
            failure = _deliver_text_part(
                path, data, st, rid, chat_id, thread,
                data.get("reply_to_message_id") or data.get("reply_to"),
                business_connection_id=bcid)
    except Exception as e:
        return _retry_or_park(path, data, st, rid,
                              f"{type(e).__name__}: {e}")
    if failure is not None:
        return _handle_part_failure(path, data, st, rid, failure)
    attempts.pop(rid, None)
    with _mem_delivery_lock:
        _mem_delivery.pop(rid, None)
    path.unlink(missing_ok=True)
    _cleanup_outbox_owned(rid)
    log(f"delivered outbound {rid}")
    return True


# ------------------------------------------------------------ status
# Per-thread heartbeats: poller (main getUpdates loop), delivery
# (reply/outbound worker) and sweeper (inline deadlines/media/status
# writer). Each thread beats independently; a hang in ANY of them is
# visible as that thread's timestamp going stale -- one live thread
# can no longer mask a wedged one. Thresholds differ because the
# threads legitimately block for different spans: getUpdates
# long-poll <=35s, a single attachment upload <=300s.
_HEARTBEAT_THRESHOLDS = {"poller": 90, "delivery": 360, "sweeper": 90}
_STATUS_LOCK = threading.Lock()
_STATUS = {
    "started_at": time.time(),
    "heartbeats": {"poller": None, "delivery": None, "sweeper": None},
    "last_poll_ok_at": None,
    "last_poll_error": None,       # {at, error_code, description}
    "poll_error_streak": 0,
    "offset": None,
    "fatal_error": None,
    "last_event": None,            # notify-only update kinds
    "history_write_failures": 0,
    "last_history_error": None,
    "queue_backpressure": False,
    "queue_backpressure_at": None,
    "queue_pending_at_backpressure": None,
    "queue_limit_at_backpressure": None,
}


def _history_note_failure(exc):
    """Expose history persistence failures without logging conversation data."""
    detail = scrub(f"{type(exc).__name__}: {exc}")[:160]
    try:
        with _STATUS_LOCK:
            _STATUS["history_write_failures"] = (
                int(_STATUS.get("history_write_failures", 0)) + 1)
            _STATUS["last_history_error"] = {
                "at": time.time(), "description": detail}
        log("history write failed; conversation processing continues: "
            + detail)
        _write_status()
    except Exception:
        # Observability must not turn a non-fatal history failure into
        # a failure of Telegram message handling.
        pass


def _beat(thread_name):
    with _STATUS_LOCK:
        _STATUS["heartbeats"][thread_name] = time.time()


def _stale_threads(heartbeats, now=None):
    now = time.time() if now is None else now
    stale = []
    for name, threshold in _HEARTBEAT_THRESHOLDS.items():
        ts = (heartbeats or {}).get(name)
        if not isinstance(ts, (int, float)) or isinstance(ts, bool) \
                or now - ts > threshold:
            stale.append(name)
    return stale


def _queue_counts(now=None):
    """Queue counters for status.json. File counts are glob-cheap;
    media/album/retry need a parse, capped at 1000 small files so a
    huge queue cannot make the status writer itself the bottleneck."""
    now = time.time() if now is None else now
    def files(sub, pat="*.json"):
        try:
            return sorted((QUEUE / sub).glob(pat))
        except Exception:
            return []
    requests = files("requests")
    replies = files("replies")
    outbound = files("outbound")
    failed = files("failed")
    counts = {
        "pending": len(requests),
        "processing": len(files("claims", "*.claim")),
        "replies": len(replies),
        "outbound": len(outbound),
        "failed": len(failed),
        "dead_letter": len([f for f in failed
                            if f.name.startswith("update-")]),
        "drafts": len(files("drafts")),
        "expired": sum(1 for path in failed
                       if path.name.startswith("expired-request-")),
        "max_pending_requests": int(CFG.get("max_pending_requests", 1000)),
        "capacity_remaining": max(
            0, int(CFG.get("max_pending_requests", 1000)) - len(requests)),
        "request_ttl_seconds": int(CFG.get("request_ttl_seconds", 604800)),
        "max_media_cache_bytes": int(CFG.get("max_media_cache_mb", 512)) * 1024 * 1024,
        "media_cache_bytes": None,
        "media_pending": 0, "album_pending": 0, "retry": 0,
        "counts_truncated": False,
    }
    try:
        counts["media_cache_bytes"] = _media_cache_usage_bytes()
    except OSError:
        counts["media_cache_bytes"] = None
    oldest = None
    for f in requests:
        try:
            mtime = f.stat().st_mtime
        except OSError:
            continue
        oldest = mtime if oldest is None else min(oldest, mtime)
    counts["oldest_request_at"] = oldest
    counts["oldest_request_age_s"] = \
        max(0, int(now - oldest)) if oldest else None
    scanned = 0
    for f in requests:
        if scanned >= 1000:
            counts["counts_truncated"] = True
            break
        scanned += 1
        req = load_json(f, None)
        if isinstance(req, dict) and req.get("media_pending"):
            counts["media_pending"] += 1
            if isinstance(req.get("album_items"), list) \
                    and req["album_items"]:
                counts["album_pending"] += 1
    for f in replies + outbound:
        if scanned >= 1000:
            counts["counts_truncated"] = True
            break
        scanned += 1
        data = load_json(f, None)
        st = data.get("_delivery") if isinstance(data, dict) else None
        nxt = st.get("next_try") if isinstance(st, dict) else None
        if isinstance(nxt, (int, float)) and nxt > now:
            counts["retry"] += 1
    return counts


def _status_snapshot(now=None):
    now = time.time() if now is None else now
    with _STATUS_LOCK:
        snap = {
            "version": __version__,
            "protocol_version": PROTOCOL_VERSION,
            "pid": os.getpid(),
            "started_at": _STATUS["started_at"],
            "uptime_s": max(0, int(now - _STATUS["started_at"])),
            "updated_at": now,
            "heartbeats": dict(_STATUS["heartbeats"]),
            "heartbeat_thresholds": dict(_HEARTBEAT_THRESHOLDS),
            "last_poll_ok_at": _STATUS["last_poll_ok_at"],
            "last_poll_error": _STATUS["last_poll_error"],
            "poll_error_streak": _STATUS["poll_error_streak"],
            "offset": _STATUS["offset"],
            "fatal_error": _STATUS["fatal_error"],
            "last_event": _STATUS["last_event"],
            "history_write_failures": _STATUS["history_write_failures"],
            "last_history_error": _STATUS["last_history_error"],
            "queue_backpressure": _STATUS["queue_backpressure"],
            "queue_backpressure_at": _STATUS["queue_backpressure_at"],
            "queue_pending_at_backpressure":
                _STATUS["queue_pending_at_backpressure"],
            "queue_limit_at_backpressure":
                _STATUS["queue_limit_at_backpressure"],
        }
    stale = _stale_threads(snap["heartbeats"], now)
    snap["stale_threads"] = stale
    snap["state"] = ("error" if snap["fatal_error"]
                     else "stale" if stale else "healthy")
    snap["counts"] = _queue_counts(now)
    return snap


def _write_status(now=None):
    """Atomically write status.json (0600, no secrets: counters, pid,
    timestamps and scrubbed error text only). Never raises."""
    try:
        atomic_write(STATUS_PATH, _status_snapshot(now))
        return True
    except Exception as e:
        log(f"status write failed: {scrub(str(e))[:160]}")
        return False


def _read_status():
    status, data = load_json_status(STATUS_PATH, None)
    return data if status == "ok" and isinstance(data, dict) else None


def _sd_notify(state):
    """systemd sd_notify without libsystemd: one datagram to
    NOTIFY_SOCKET. No-op when not running under systemd (manual /
    Task Scheduler / cron). Never raises."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return False
    try:
        import socket
        if addr.startswith("@"):
            addr = "\0" + addr[1:]  # abstract namespace socket
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.sendto(state.encode(), addr)
        return True
    except Exception:
        return False


def _write_heartbeat(thread_name="sweeper"):
    """Beat *thread_name*, rewrite status.json atomically, and keep
    the legacy single-file heartbeat (oldest thread timestamp) for
    older hooks. Write failures (full disk, permissions) must never
    kill the daemon; log and carry on. Returns False if the legacy
    heartbeat file could not be written."""
    _beat(thread_name)
    _write_status()
    try:
        with _STATUS_LOCK:
            beats = [t for t in _STATUS["heartbeats"].values() if t]
        oldest = int(min(beats)) if beats else int(time.time())
        (BRIDGE / "heartbeat").write_text(str(oldest))
        return True
    except Exception as e:
        log(f"heartbeat write failed: {scrub(str(e))[:160]}")
        return False


# next_try peek cache: (path -> (mtime_ns, size, next_try)). A reply/
# outbound file backing off is skipped by stat alone, without parsing
# it again every 500ms pass. Populated whenever delivery state is
# persisted or a future next_try is observed; keyed by mtime+size so
# any rewrite invalidates it.
_next_try_cache = {}
_next_try_cache_lock = threading.Lock()


def _note_next_try(path, next_try):
    try:
        st = path.stat()
    except OSError:
        return
    with _next_try_cache_lock:
        if len(_next_try_cache) > 4096:
            _next_try_cache.clear()
        _next_try_cache[str(path)] = (st.st_mtime_ns, st.st_size,
                                      float(next_try or 0))


def _backing_off(path, now=None):
    now = time.time() if now is None else now
    with _next_try_cache_lock:
        entry = _next_try_cache.get(str(path))
    if not entry:
        return False
    try:
        st = path.stat()
    except OSError:
        return False
    return (st.st_mtime_ns, st.st_size) == entry[:2] and entry[2] > now


def _expire_stale_requests(now=None, limit=100):
    """Expire old unclaimed requests without losing their recovery record.

    A live claim is never expired. A stale claim is fenced by a durable
    cancellation tombstone before the request is archived, so a late worker
    reply is suppressed. The full request is retained in failed/ for the
    configured failed-retention period; media bytes are removed to bound disk.
    Returns the number of requests archived.
    """
    ttl = int(CFG.get("request_ttl_seconds", 604800))
    if ttl <= 0 or limit <= 0:
        return 0
    now = time.time() if now is None else now
    lease = int(CFG.get("lease_seconds", 300))
    # Muse Secure VM injects the hook's lease (normally 900s) into the
    # daemon environment. Never expire a request using a shorter config
    # lease than the supervisor actually uses for its claim files.
    env_lease = os.environ.get("LEASE", "")
    if env_lease.isdigit():
        lease = max(lease, min(86400, max(60, int(env_lease))))
    try:
        paths = list((QUEUE / "requests").glob("*.json"))
    except OSError as e:
        log("request TTL scan failed: " +
            f"{type(e).__name__}: {scrub(str(e))[:120]}")
        return 0

    candidates = []
    for path in paths:
        rid = path.stem
        if (QUEUE / "replies" / f"{rid}.json").exists():
            continue
        try:
            stat_result = path.stat()
        except OSError:
            continue
        req = load_json(path, None)
        created = (req.get("created_ts") if isinstance(req, dict)
                   else None)
        if (not isinstance(created, (int, float))
                or isinstance(created, bool) or created <= 0):
            created = stat_result.st_mtime
        age = now - created
        if age < ttl:
            continue
        claim = QUEUE / "claims" / f"{rid}.claim"
        claim_mtime_ns = None
        if claim.exists():
            try:
                claim_stat = claim.stat()
                claim_mtime_ns = claim_stat.st_mtime_ns
                claim_age = now - claim_stat.st_mtime
            except OSError:
                claim_age = lease + 1
            if claim_age <= lease:
                continue
        candidates.append(
            (created, path, rid, req, age, claim_mtime_ns))

    candidates.sort(key=lambda item: item[0])
    expired = 0
    for created, path, rid, req, age, observed_claim_mtime_ns in candidates[:limit]:
        # Share the exact inter-process lock used by queue_wake and the
        # optional Fast Path. This prevents a fresh claim being created
        # between the final claim check and the durable cancellation fence.
        claim_lock = _ClaimsFileLock(QUEUE / "claims.lock")
        if not claim_lock.acquire(timeout=2.0):
            continue
        try:
            if not path.exists() or (QUEUE / "replies" / f"{rid}.json").exists():
                continue
            claim = QUEUE / "claims" / f"{rid}.claim"
            if claim.exists():
                try:
                    current_claim = claim.stat()
                except FileNotFoundError:
                    current_claim = None
                if current_claim is not None:
                    # A claim that appeared since the scan belongs to a
                    # concurrent claimant; do not expire it in this pass.
                    if observed_claim_mtime_ns is None:
                        continue
                    # A heartbeat changed the claim after the first scan.
                    if current_claim.st_mtime_ns != observed_claim_mtime_ns:
                        continue
                    if now - current_claim.st_mtime <= lease:
                        continue
            try:
                # A media_pending request has no hook claim while downloading.
                # Hold the media admission locks through the tombstone so a
                # queued/in-flight download cannot be expired mid-transfer,
                # and no new media worker can start between check and fence.
                with _media_queue_lock:
                    with _media_inflight_lock:
                        if rid in _media_queued or rid in _media_inflight:
                            continue
                        # The hook cannot create/reclaim a claim while
                        # claims.lock is held. Fence the request before
                        # moving it; later hook scans see the tombstone.
                        add_cancelled([rid])
                        destination = QUEUE / "failed" / f"expired-request-{rid}.json"
                        if not destination.exists():
                            if isinstance(req, dict):
                                archived = dict(req)
                                archived["_bridge_expired"] = {
                                    "reason": "request_ttl",
                                    "expired_at": now,
                                    "age_seconds": max(0, int(age)),
                                }
                                atomic_write(destination, archived)
                            else:
                                # Preserve malformed source bytes for diagnosis.
                                os.replace(path, destination)
                        path.unlink(missing_ok=True)
                        claim.unlink(missing_ok=True)
                        _delete_request_media(rid)
                        clear_thinking(rid)
                        clear_draft_for_request(rid)
                        expired += 1
                        log(f"request expired by TTL and archived: {rid} age={int(age)}s")
            except Exception as e:
                log(f"request TTL archive failed for {rid}; source retained: "
                    f"{type(e).__name__}: {scrub(str(e))[:120]}")
        finally:
            claim_lock.release()
    return expired


def _delivery_pass():
    """One sequential pass over replies/drafts/outbound. Delivery
    order is preserved (single worker); per-file isolation means one
    poison file never blocks the rest of the pass. Files known to be
    backing off (next_try in the future, mtime unchanged) are
    skipped without parsing."""
    _beat("delivery")
    for sub, fn in (("replies", deliver_reply), ("drafts", deliver_draft),
                    ("outbound", deliver_outbound)):
        for path in sorted((QUEUE / sub).glob("*.json")):
            if sub != "drafts" and _backing_off(path):
                continue
            try:
                fn(path)
            except Exception as e:
                log(f"{fn.__name__} error {path.name}: "
                    f"{scrub(str(e))[:160]}")
            _beat("delivery")
    _refresh_queue_backpressure()


def _delivery_worker():
    while True:
        _delivery_pass()
        time.sleep(0.1)  # reply pickup latency; pass is cheap when idle


def reply_loop():
    """Delivery runs on its OWN thread so a long attachment upload
    (up to the 300s api timeout) cannot block the inline-deadline
    sweep, heartbeat, or media recovery on this loop. Known limit,
    by design: deliveries themselves stay sequential to preserve
    order, so a long upload still delays LATER replies/outbound --
    only the deadline/heartbeat path is preemptive."""
    threading.Thread(target=_delivery_worker, daemon=True,
                     name="delivery-worker").start()
    last_sweep = 0
    last_status = 0
    last_watchdog = 0
    last_media_cleanup = 0
    last_intent_compact = 0
    while True:
        _beat("sweeper")
        try:
            sweep_inline_deadlines()
        except Exception as e:
            log(f"inline sweep error: {scrub(str(e))[:160]}")
        try:
            if time.time() - last_status >= 5:
                last_status = time.time()
                _write_heartbeat("sweeper")
            if time.time() - last_watchdog >= 30:
                last_watchdog = time.time()
                # systemd watchdog: ping ONLY while every thread is
                # within its heartbeat threshold, so a wedged poller
                # or delivery thread stops the pings and systemd
                # (WatchdogSec) restarts the daemon. The keepalive
                # kill path covers non-systemd supervisors.
                with _STATUS_LOCK:
                    beats = dict(_STATUS["heartbeats"])
                if not _stale_threads(beats):
                    _sd_notify("WATCHDOG=1")
            if time.time() - last_sweep >= 15:
                last_sweep = time.time()
                for rid in list(thinking_map()):
                    if not (QUEUE / "requests" / f"{rid}.json").exists() and \
                       not (QUEUE / "replies" / f"{rid}.json").exists():
                        clear_thinking(rid)
                _expire_stale_requests(limit=100)
                recover_media_pending()
            if time.time() - last_media_cleanup >= 3600:
                last_media_cleanup = time.time()
                cleanup_media(ttl_days=int(CFG.get("media_retention_days", 7)))
                cleanup_history()
                cleanup_failed(ttl_days=int(CFG.get("failed_retention_days", 7)))
                cleanup_drafts()
            if time.time() - last_intent_compact >= 21600:
                last_intent_compact = time.time()
                result = _delivery_intent.compact(
                    retention_seconds=int(CFG.get("delivery_intent_retention_days", 90))
                    * 86400)
                log("delivery intent journal compacted "
                    f"kept={result['kept']} expired={result['expired']}")
        except Exception as e:
            log(f"reply_loop sweeper error {scrub(str(e))[:160]}")
        time.sleep(0.5)


def _member_status(member):
    """ChatMember -> {status, user_id, is_member} minimal summary."""
    member = member if isinstance(member, dict) else {}
    return {"status": member.get("status"),
            "user_id": (member.get("user") or {}).get("id"),
            "is_member": member.get("is_member")}


def _minimal_payload(kind, raw):
    """Only the fields needed to process/answer this update kind.
    Used when store_raw_updates is false: the raw Telegram object
    (sender profile, chat details, ...) never reaches disk. Every
    queued kind carries enough to act on it (ids for the reply path,
    old/new status, query_id, ...) -- see UPDATE_POLICY."""
    raw = raw if isinstance(raw, dict) else {}
    if kind == "inline_query":
        return {"id": raw.get("id"), "query": raw.get("query") or ""}
    if kind == "callback_query":
        m = raw.get("message") or {}
        return {"id": raw.get("id"), "data": raw.get("data") or "",
                "message_id": m.get("message_id"),
                "chat_id": (m.get("chat") or {}).get("id"),
                "message_thread_id": m.get("message_thread_id"),
                "inaccessible_message": m.get("date") == 0,
                "inline_message_id": raw.get("inline_message_id"),
                "chat_instance": raw.get("chat_instance"),
                "game_short_name": raw.get("game_short_name")}
    if kind == "poll_answer":
        return {"poll_id": raw.get("poll_id"),
                "option_ids": raw.get("option_ids") or [],
                "user_id": (raw.get("user") or {}).get("id"),
                "voter_chat_id": (raw.get("voter_chat") or {}).get("id")}
    if kind == "message_reaction":
        return {"message_id": raw.get("message_id"),
                "chat_id": (raw.get("chat") or {}).get("id"),
                "user_id": (raw.get("user") or {}).get("id"),
                "actor_chat_id": (raw.get("actor_chat") or {}).get("id"),
                "old_reaction": raw.get("old_reaction"),
                "new_reaction": raw.get("new_reaction")}
    if kind == "chosen_inline_result":
        return {"result_id": raw.get("result_id"),
                "query": raw.get("query") or "",
                "inline_message_id": raw.get("inline_message_id")}
    if kind in ("edited_message", "edited_business_message"):
        return {"message_id": raw.get("message_id"),
                "text": raw.get("text") or raw.get("caption") or "",
                "chat_id": (raw.get("chat") or {}).get("id"),
                "business_connection_id":
                    raw.get("business_connection_id")}
    if kind in ("chat_member", "my_chat_member"):
        return {"chat_id": (raw.get("chat") or {}).get("id"),
                "from_user_id": (raw.get("from") or {}).get("id"),
                "old_chat_member": _member_status(raw.get("old_chat_member")),
                "new_chat_member": _member_status(raw.get("new_chat_member")),
                "via_join_request": raw.get("via_join_request"),
                "via_chat_folder_invite_link":
                    raw.get("via_chat_folder_invite_link")}
    if kind == "chat_join_request":
        link = raw.get("invite_link") or {}
        return {"chat_id": (raw.get("chat") or {}).get("id"),
                "user_id": (raw.get("from") or {}).get("id"),
                "user_chat_id": raw.get("user_chat_id"),
                "query_id": raw.get("query_id"),
                "bio": (raw.get("bio") or "")[:512],
                "invite_link_name": link.get("name")}
    if kind == "business_connection":
        return {"id": raw.get("id"),
                "user_id": (raw.get("user") or {}).get("id"),
                "user_chat_id": raw.get("user_chat_id"),
                "is_enabled": raw.get("is_enabled"),
                "can_reply": raw.get("can_reply")}
    if kind == "purchased_paid_media":
        media = raw.get("paid_media") or []
        return {"user_id": (raw.get("from") or {}).get("id"),
                "paid_media_payload":
                    (raw.get("paid_media_payload") or "")[:512],
                "paid_media_types": [m.get("type") for m in media
                                     if isinstance(m, dict)]}
    if kind == "subscription":
        return {"user_id": (raw.get("user") or {}).get("id"),
                "invoice_payload": (raw.get("invoice_payload") or "")[:512],
                "is_canceled": raw.get("is_canceled"),
                "is_restored": raw.get("is_restored")}
    # Generic kinds: identifiers only, never the whole object.
    return {k: raw[k] for k in ("id", "message_id", "chat_id", "status")
            if k in raw}


# ------------------------------------------------------- update policy
# Every official Bot API update type (29) has exactly one policy:
#   queue       -> worker request with a defined reply path
#   config      -> queued only when config enables it (edited/inline)
#   notify      -> logged + status.json last_event, NO worker queue
#   internal    -> handled by the daemon itself, never queued
#   unsupported -> not requested from Telegram; if one still arrives
#                  (stale allowed_updates on Telegram's side) it is
#                  logged and dropped, never queued
# "allowed" is whether the kind is in getUpdates allowed_updates.
# Widget queries are deliberately unsupported: answerWidgetQuery has
# a ~15s deadline and needs sign_data, which the file-queue + worker
# model cannot meet; requesting them would only produce unanswered
# widgets. Shipping/pre-checkout/channel/guest/managed-bot updates
# are likewise out of scope for a personal file-queue bridge.
UPDATE_POLICY = {
    "message":                    {"policy": "queue", "allowed": True},
    "edited_message":             {"policy": "config", "allowed": True},
    "channel_post":               {"policy": "unsupported", "allowed": False},
    "edited_channel_post":        {"policy": "unsupported", "allowed": False},
    "business_connection":        {"policy": "notify", "allowed": True},
    "business_message":           {"policy": "queue", "allowed": True},
    "edited_business_message":    {"policy": "config", "allowed": True},
    "deleted_business_messages":  {"policy": "unsupported", "allowed": False},
    "message_reaction":           {"policy": "queue", "allowed": True},
    "message_reaction_count":     {"policy": "unsupported", "allowed": False},
    "inline_query":               {"policy": "config", "allowed": True},
    "chosen_inline_result":       {"policy": "notify", "allowed": True},
    "callback_query":             {"policy": "queue", "allowed": True},
    "shipping_query":             {"policy": "unsupported", "allowed": False},
    "pre_checkout_query":         {"policy": "unsupported", "allowed": False},
    "purchased_paid_media":       {"policy": "notify", "allowed": True},
    "poll":                       {"policy": "unsupported", "allowed": False},
    "poll_answer":                {"policy": "queue", "allowed": True},
    "my_chat_member":             {"policy": "notify", "allowed": True},
    "chat_member":                {"policy": "queue", "allowed": True},
    "chat_join_request":          {"policy": "queue", "allowed": True},
    "chat_boost":                 {"policy": "unsupported", "allowed": False},
    "removed_chat_boost":         {"policy": "unsupported", "allowed": False},
    "managed_bot":                {"policy": "unsupported", "allowed": False},
    "guest_message":              {"policy": "unsupported", "allowed": False},
    "stopped_message_generation": {"policy": "internal", "allowed": True},
    "widget_query":               {"policy": "unsupported", "allowed": False},
    "shared_widget_query":        {"policy": "unsupported", "allowed": False},
    "subscription":               {"policy": "notify", "allowed": True},
}
# Kinds whose worker reply is part of a conversation and which get a
# "thinking..." indicator. Everything else (reactions, votes, member
# changes, join requests) must never post one.
CONVERSATIONAL_KINDS = {"message", "album", "rich_format",
                        "business_message", "edited_message",
                        "edited_business_message", "callback_query"}

def queue_generic(kind, user_id, chat_id, thread, text, raw, message_id=None,
                  extra_fields=None, update_id=None, thinking=False,
                  allow_unlisted_chat=False):
    """Queue non-message updates. The user must be allowlisted and the
    chat (when there is one) must be allowlisted too, except kinds
    whose whole point is a not-yet-allowlisted chat
    (chat_join_request: allow_unlisted_chat=True, still gated on the
    allowlisted user). chat_id=None is only for kinds with another
    defined reply path (inline callback -> editMessageText by
    inline_message_id, poll_answer -> the voter's private chat is
    passed as chat_id by the caller). A "thinking..." indicator is
    posted only for conversational kinds (thinking=True)."""
    if user_id not in ALLOW_USERS:
        return False
    if chat_id is not None and not chat_allowed(chat_id) \
            and not allow_unlisted_chat:
        log(f"ignored {kind} from non-allowlisted chat {chat_id}")
        return False
    rid = _new_rid(update_id)
    if is_cancelled(rid):
        return False
    if _valid_update_id(update_id) and _request_seen(rid):
        log(f"duplicate update {update_id} skipped (request {rid} seen)")
        return False
    req = {"protocol_version": PROTOCOL_VERSION,
           "id": rid, "kind": kind, "chat_id": chat_id,
           "user_id": user_id, "message_id": message_id,
           "message_thread_id": thread, "text": text or "",
           "history": history_tail(chat_id=chat_id, thread=thread)
                      if chat_id is not None and chat_allowed(chat_id)
                      else [],
           "instruction": "",
           "input_kinds": [kind],
           **({"raw": raw} if CFG.get("store_raw_updates")
              else {"payload": _minimal_payload(kind, raw)}),
           "created_at": now_iso(), "created_ts": time.time(),
           **({"update_id": update_id} if _valid_update_id(update_id) else {}),
           **(extra_fields or {})}
    _write_request_with_capacity(QUEUE / "requests" / f"{rid}.json", req)
    if kind == "inline_query":
        _inline_hint_add(rid)
    if thinking and chat_id is not None and chat_allowed(chat_id):
        send_thinking(rid, chat_id, thread,
                      business_connection_id=req.get(
                          "business_connection_id"))
    log(f"queued {kind} {rid}")
    return rid

# Recent callback taps, for duplicate-tap suppression: signature ->
# (rid, monotonic ts). A second identical tap while the first request
# is still pending is acked but not queued again; once the worker
# replied (request gone) the same tap queues normally (pagination).
_recent_callbacks = {}
_recent_callbacks_lock = threading.Lock()
_CALLBACK_DEDUP_SECONDS = 30


def _answer_callback(cq, text=None, url=None, show_alert=False):
    payload = {"callback_query_id": cq.get("id")}
    if url:
        payload["url"] = url
    if text:
        payload["text"] = text[:200]
        payload["show_alert"] = bool(show_alert)
    r = api("answerCallbackQuery", payload, timeout=15)
    if not r.get("ok"):
        log(f"answerCallbackQuery failed: "
            f"{scrub(str(r.get('description')))[:120]}")
    return r


def _handle_callback(cq, uid):
    """Callback queries in all their shapes:
    - message in an allowlisted chat: queued, reply sends/edits there;
    - inline_message_id only: queued with chat_id=None, the reply is
      mapped to editMessageText(inline_message_id) at delivery;
    - inaccessible message (date=0): queued against its chat when
      allowlisted (reply is a NEW message; the original cannot be
      edited), else via inline_message_id when present;
    - game_short_name: answered immediately with the configured
      game_url, or an explicit "not configured" alert; never queued
      (a worker cannot launch a game);
    - no reachable reply path at all: acked "not supported", never
      queued to park in failed/ later.
    Only allowlisted users are served; strangers get a bare ack."""
    cq = cq if isinstance(cq, dict) else {}
    user_id = (cq.get("from") or {}).get("id")
    if user_id not in ALLOW_USERS:
        _answer_callback(cq)
        return True
    if cq.get("game_short_name"):
        game_url = CFG.get("game_url") or ""
        if game_url:
            _answer_callback(cq, url=game_url)
        else:
            _answer_callback(
                cq, text="Game is not configured on this bridge "
                         "(set game_url in config.json).",
                show_alert=True)
        log(f"callback game {cq.get('game_short_name')!r} answered "
            f"({'url' if game_url else 'not configured'}); not queued")
        return True
    m = cq.get("message") or {}
    chat_id = (m.get("chat") or {}).get("id")
    inaccessible = bool(m) and m.get("date") == 0
    inline_mid = cq.get("inline_message_id")
    if chat_id is not None and not chat_allowed(chat_id) \
            and not inline_mid:
        _answer_callback(cq, text="This chat is not allowlisted.")
        log(f"ignored callback_query from non-allowlisted chat {chat_id}")
        return True
    if chat_id is None and not inline_mid:
        _answer_callback(cq, text="Not supported by this bridge.",
                         show_alert=True)
        log("callback_query with neither message nor "
            "inline_message_id; acked not-supported, not queued")
        return True
    # Duplicate-tap suppression while the first tap is still pending.
    signature = (user_id, inline_mid or (chat_id, m.get("message_id")),
                 cq.get("data") or "")
    now = time.monotonic()
    with _recent_callbacks_lock:
        for sig, (_rid, ts) in list(_recent_callbacks.items()):
            if now - ts > _CALLBACK_DEDUP_SECONDS:
                _recent_callbacks.pop(sig, None)
        prev = _recent_callbacks.get(signature)
    if prev and (QUEUE / "requests" / f"{prev[0]}.json").exists():
        _answer_callback(cq, text="Already working on it…")
        log(f"duplicate callback tap suppressed (request {prev[0]} "
            "still pending)")
        return True
    _answer_callback(cq)
    extra = {"callback_query_id": cq.get("id"),
             "chat_instance": cq.get("chat_instance"),
             "inline_message_id": inline_mid,
             "inaccessible_message": inaccessible}
    rid = queue_generic(
        "callback_query", user_id,
        chat_id if chat_allowed(chat_id) else None,
        m.get("message_thread_id"), cq.get("data") or "", cq,
        m.get("message_id"), extra_fields=extra, update_id=uid,
        thinking=bool(chat_allowed(chat_id)) and not inaccessible)
    if rid:
        with _recent_callbacks_lock:
            _recent_callbacks[signature] = (rid, now)
    return True


def _notify_update(kind, obj):
    """Notify-only kinds (UPDATE_POLICY): log + status.json
    last_event, never a worker request. Only events about an
    allowlisted user/chat are recorded; strangers are dropped."""
    obj = obj if isinstance(obj, dict) else {}
    user_id = ((obj.get("from") or obj.get("user") or {}).get("id"))
    chat_id = (obj.get("chat") or {}).get("id")
    if user_id not in ALLOW_USERS and not chat_allowed(chat_id):
        return True
    payload = _minimal_payload(kind, obj)
    # status.json is an operator health file, not a content store:
    # record only the kind/time, never message/query content.
    with _STATUS_LOCK:
        _STATUS["last_event"] = {"kind": kind, "at": time.time()}
    log(f"event {kind}: {scrub(json.dumps(payload, ensure_ascii=False))[:300]}")
    return True


@_delivery_intent.decorate_update("update")
def handle_update(upd):
    """Dispatch one update per UPDATE_POLICY. update_id (when
    present) must be a non-negative int; request-creating updates
    dedup by deterministic rid, so a redelivery after a
    crash-before-offset-persist is skipped. Commands without a
    request may run twice in that window (see handle_message).
    Unsupported kinds (widget/shipping/channel/...) are logged and
    dropped, never queued. Returns True if handled/skipped cleanly."""
    if not isinstance(upd, dict):
        log("skipped non-dict update")
        return False
    uid = upd.get("update_id")
    if "update_id" in upd and not _valid_update_id(uid):
        log(f"skipped update with invalid update_id {uid!r}")
        return False
    if _valid_update_id(uid) and _request_seen(_rid_for_update(uid)):
        log(f"duplicate update {uid} skipped")
        return True
    kind = _update_kind(upd)
    if kind == "unknown":
        log("skipped update with no known kind "
            f"(keys: {sorted(k for k in upd if k != 'update_id')[:8]})")
        return True
    policy = UPDATE_POLICY[kind]["policy"]
    if policy == "unsupported":
        # Deliberately not requested in allowed_updates; arriving
        # anyway (stale Telegram-side setting) must not queue work
        # the bridge cannot answer (e.g. widget_query needs
        # answerWidgetQuery within ~15s with sign_data).
        log(f"ignored unsupported update kind {kind} "
            "(not supported by this bridge; see UPDATE_POLICY)")
        return True
    obj = upd.get(kind) if isinstance(upd.get(kind), dict) else {}
    if kind == "message":
        handle_message(obj, update_id=uid); return True
    if kind == "business_message":
        handle_message(obj, update_id=uid,
                       business_connection_id=obj.get(
                           "business_connection_id"))
        return True
    if kind == "stopped_message_generation":
        handle_stopped_generation(obj)
        return True
    if kind in ("edited_message", "edited_business_message"):
        if CFG.get("edited_message_mode") == "queue":
            sender = obj.get("from") or {}; chat = obj.get("chat") or {}
            if sender.get("id") in ALLOW_USERS \
                    and chat_allowed(chat.get("id")):
                queue_generic(
                    kind, sender.get("id"), chat.get("id"),
                    obj.get("message_thread_id"),
                    obj.get("text") or obj.get("caption") or "",
                    obj, obj.get("message_id"), update_id=uid,
                    thinking=True,
                    extra_fields=({"business_connection_id":
                                   obj.get("business_connection_id")}
                                  if obj.get("business_connection_id")
                                  else None))
        else:
            log("ignored edited message (edited_message_mode=ignore)")
        return True
    if kind == "callback_query":
        return _handle_callback(obj, uid)
    if kind == "inline_query":
        iq = obj
        if (iq.get("from") or {}).get("id") not in ALLOW_USERS:
            # Inline allowlist: strangers get an empty answer, no echo.
            api("answerInlineQuery", {"inline_query_id": iq.get("id"),
                                      "cache_time": 0, "results": []},
                timeout=15)
            return True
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
                              "inline_state": "pending"},
                          update_id=uid)
            return True
        if CFG.get("inline_mode") == "disabled":
            api("answerInlineQuery", {"inline_query_id": iq.get("id"),
                                      "cache_time": 0, "results": []},
                timeout=15)
            return True
        api("answerInlineQuery", {"inline_query_id": iq.get("id"),
            "cache_time": 0,
            "results": [{"type": "article", "id": "1", "title": "Bridge",
                         "input_message_content": {
                             "message_text": iq.get("query") or "…"}}]},
            timeout=15)
        return True
    if policy == "notify":
        return _notify_update(kind, obj)
    if kind == "message_reaction":
        chat_id = (obj.get("chat") or {}).get("id")
        user_id = (obj.get("user") or {}).get("id")
        actor_chat_id = (obj.get("actor_chat") or {}).get("id")
        # Anonymous/channel reactions have actor_chat instead of user;
        # they are queued only in an allowlisted chat, attributed to
        # the chat. Named reactions need the allowlisted user AND chat.
        if user_id in ALLOW_USERS:
            queue_generic(kind, user_id, chat_id, None, "", obj,
                          obj.get("message_id"), update_id=uid)
        elif actor_chat_id is not None and chat_allowed(chat_id):
            queue_generic(kind, next(iter(ALLOW_USERS), None), chat_id,
                          None, "", obj, obj.get("message_id"),
                          update_id=uid,
                          extra_fields={"actor_chat_id": actor_chat_id,
                                        "anonymous_actor": True,
                                        "actor_trust": "untrusted"})
        return True
    if kind == "poll_answer":
        user_id = (obj.get("user") or {}).get("id")
        voter_chat_id = (obj.get("voter_chat") or {}).get("id")
        if user_id in ALLOW_USERS:
            # Reply path: the voter's private chat (chat_id=user_id).
            queue_generic(kind, user_id, user_id, None, "", obj,
                          update_id=uid)
        elif voter_chat_id is not None and chat_allowed(voter_chat_id):
            queue_generic(kind, next(iter(ALLOW_USERS), None),
                          voter_chat_id, None, "", obj, update_id=uid,
                          extra_fields={"voter_chat_id": voter_chat_id,
                                        "anonymous_actor": True,
                                        "actor_trust": "untrusted"})
        return True
    if kind == "chat_member":
        chat_id = (obj.get("chat") or {}).get("id")
        actor_id = (obj.get("from") or {}).get("id")
        member_id = ((obj.get("new_chat_member") or {}).get("user")
                     or {}).get("id")
        # Queue when the operator acted, is the member who changed,
        # or the chat is allowlisted (greet/moderate in own groups);
        # attribute to an allowlisted user for the reply path.
        if chat_allowed(chat_id) and (
                actor_id in ALLOW_USERS or member_id in ALLOW_USERS
                or chat_id in ALLOW_CHATS):
            queue_generic(kind,
                          actor_id if actor_id in ALLOW_USERS
                          else next(iter(ALLOW_USERS), None),
                          chat_id, None, "", obj, update_id=uid,
                          extra_fields={
                              "actor_trust": "operator"
                              if actor_id in ALLOW_USERS else "untrusted",
                              "actor_user_id": actor_id,
                              "member_user_id": member_id})
        return True
    if kind == "chat_join_request":
        chat_id = (obj.get("chat") or {}).get("id")
        user_id = (obj.get("from") or {}).get("id")
        # The group may not be allowlisted yet -- that is the point of
        # a join request. Gate: allowlisted chat (operator's group,
        # any requester) or allowlisted requester. The worker answers
        # with approve_join/decline_join actions.
        if chat_id in ALLOW_CHATS or user_id in ALLOW_USERS:
            queue_generic(
                kind,
                user_id if user_id in ALLOW_USERS
                else next(iter(ALLOW_USERS), None),
                chat_id, None, obj.get("bio") or "", obj,
                update_id=uid, allow_unlisted_chat=True,
                extra_fields={"join_query_id": obj.get("query_id"),
                              "join_user_id": user_id,
                              "user_chat_id": obj.get("user_chat_id"),
                              "actor_trust": "operator"
                              if user_id in ALLOW_USERS else "untrusted"})
        return True
    log(f"ignored update kind {kind} (policy {policy}, no handler)")
    return True


# Derived from UPDATE_POLICY so the requested set can never drift
# from the documented policy table.
_ALLOWED_UPDATES = [kind for kind, spec in UPDATE_POLICY.items()
                    if spec["allowed"]]

# The instance lock byte lives at this offset, past the JSON identity
# record at the start of daemon.instance.lock. Windows byte-range
# locks are mandatory: locking byte 0 would make the identity record
# unreadable to the hook exactly when it needs the pid to kill a
# wedged daemon. POSIX flock ignores the offset (whole file).
_INSTANCE_LOCK_OFFSET = 8192


def acquire_instance_lock(fh):
    """Non-blocking exclusive lock: msvcrt byte-range on Windows
    (at _INSTANCE_LOCK_OFFSET), fcntl.flock on POSIX."""
    try:
        fh.seek(_INSTANCE_LOCK_OFFSET)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _write_instance_info(fh):
    """After acquiring the instance lock, record pid + start time in
    daemon.instance.lock (JSON, before the locked byte) and in
    daemon.pid (pid line + started_at line). This is what lets the
    hook/keepalive identify -- and, when wedged, safely kill -- a
    daemon it did not spawn (systemd/Task Scheduler/manual start),
    and reject a reused pid whose creation/start time differs."""
    started_at = time.time()
    with _STATUS_LOCK:
        _STATUS["started_at"] = started_at
        for name in _STATUS["heartbeats"]:
            _STATUS["heartbeats"][name] = started_at
    record = {"pid": os.getpid(), "started_at": started_at,
              "started_iso": datetime.fromtimestamp(
                  started_at, timezone.utc).isoformat(),
              "version": __version__}
    try:
        fh.seek(0)
        fh.truncate()
        fh.write(json.dumps(record).encode("utf-8") + b"\n")
        fh.flush()
        os.fsync(fh.fileno())
    except Exception as e:
        log(f"could not write instance info: {scrub(str(e))[:120]}")
    try:
        tmp = BRIDGE / f".daemon.pid.tmp.{os.getpid()}"
        tmp.write_text(f"{os.getpid()}\n{started_at}\n",
                       encoding="utf-8")
        _replace_with_retry(tmp, BRIDGE / "daemon.pid")
    except Exception as e:
        log(f"could not write daemon.pid: {scrub(str(e))[:120]}")
    return record


def _remove_own_pidfile():
    try:
        first = _read_text_with_retry(
            BRIDGE / "daemon.pid").splitlines()[0].strip()
        if int(first) == os.getpid():
            (BRIDGE / "daemon.pid").unlink(missing_ok=True)
    except Exception:
        pass


_UPDATE_MAX_FAILURES = 3
_UPDATE_FAILURE_BACKOFF = (5, 15)


def _sanitize_update_failures(raw):
    """{str(uid): {attempts, next_try, first_seen, last_seen, error}}
    with malformed entries dropped (never fatal: the offset is the
    critical field, the failure counters are bookkeeping)."""
    out = {}
    if not isinstance(raw, dict):
        return out
    for key, entry in raw.items():
        try:
            uid = int(key)
        except Exception:
            continue
        if uid < 0 or not isinstance(entry, dict):
            continue
        attempts = entry.get("attempts")
        if not isinstance(attempts, int) or isinstance(attempts, bool) \
                or attempts < 0:
            continue
        next_try = entry.get("next_try")
        out[str(uid)] = {
            "attempts": attempts,
            "next_try": next_try if isinstance(next_try, (int, float))
            and not isinstance(next_try, bool) else 0,
            "first_seen": entry.get("first_seen"),
            "last_seen": entry.get("last_seen"),
            "error": scrub(str(entry.get("error") or ""))[:200]}
    return out


def load_state():
    """("missing"|"ok"|"corrupt", state|None). Corrupt includes a
    non-object file and any offset that is not an int >= 0 (bool
    included): guessing an offset either replays or drops updates."""
    status, value = load_json_status(STATE, None)
    if status == "missing":
        return "missing", None
    if status != "ok" or not isinstance(value, dict) \
            or not _valid_update_id(value.get("offset")):
        return "corrupt", None
    value = dict(value)
    value["update_failures"] = _sanitize_update_failures(
        value.get("update_failures"))
    return "ok", value


def write_state(offset, update_failures=None):
    """Persist offset, merging with whatever else state.json holds
    (update_failures survive offset writes and vice versa)."""
    status, existing = load_state()
    state = dict(existing) if status == "ok" else {}
    if status == "corrupt":
        _quarantine_file(STATE, "state")
        raise RuntimeError("state.json was corrupt; quarantined, "
                           "offset not persisted")
    state["offset"] = offset
    if update_failures is not None:
        state["update_failures"] = _sanitize_update_failures(update_failures)
    atomic_write(STATE, state)


def _load_update_failures():
    status, state = load_state()
    return state["update_failures"] if status == "ok" else {}


def resolve_initial_offset():
    """Startup offset, distinguishing missing / healthy / corrupt state.

    Healthy: use the stored offset (0 is valid), no probe.
    Missing (genuine first run): probe getUpdates(offset=-1) to skip
    the backlog -- but ONLY on a well-formed ok response; any probe
    failure writes NO state and exits loudly, because writing offset=0
    would replay the whole backlog.
    Corrupt: quarantine state.json.corrupt-<ts> and exit with guidance.
    Never probe offset=-1 here: that would silently drop the backlog
    the corrupt file was tracking."""
    status, state = load_state()
    if status == "ok":
        return state["offset"]
    if status == "corrupt":
        dest = _quarantine_file(STATE, "state")
        raise _FatalExit(
            f"FATAL: state.json is corrupt and was quarantined to "
            f"{dest.name if dest else 'state.json.corrupt-<ts>'}. "
            "No updates were fetched or dropped. Inspect the quarantined "
            "file, then create a new state.json containing "
            '{"offset": <next update_id to process>} and restart. '
            "Deleting state without recreating it makes the next start "
            "skip the entire backlog.", exit_code=78)
    r = api("getUpdates", {"offset": -1, "timeout": 0}, timeout=15)
    result = r.get("result") if isinstance(r, dict) else None
    if not isinstance(r, dict) or not r.get("ok") \
            or not isinstance(result, list):
        raise _FatalExit(
            "FATAL: no state.json and the getUpdates backlog probe "
            f"failed ({scrub(str((r or {}).get('description')) )[:160]}). "
            "No state was written; fix connectivity/token and restart.",
            exit_code=75)
    if not result:
        offset = 0
    else:
        last = result[-1]
        if not isinstance(last, dict) \
                or not _valid_update_id(last.get("update_id")):
            raise _FatalExit(
                "FATAL: no state.json and the getUpdates backlog probe "
                "returned a malformed last update. No state was "
                "written; restart to retry the probe.", exit_code=75)
        offset = last["update_id"] + 1
    try:
        write_state(offset, {})
    except Exception as e:
        raise _FatalExit(f"FATAL: cannot write initial state.json: "
                         f"{scrub(str(e))[:160]}", exit_code=75)
    log(f"new state, backlog skipped offset={offset}")
    return offset


def _update_kind(upd):
    """The single update kind present, from UPDATE_POLICY's 29 kinds.
    "unknown" for anything else (logged by the caller)."""
    if not isinstance(upd, dict):
        return "unknown"
    for kind in UPDATE_POLICY:
        if upd.get(kind) is not None:
            return kind
    return "unknown"

def _dead_letter_payload(upd):
    """Minimal, scrubbed payload: enough to identify and replay the
    update, never the raw Telegram object."""
    kind = _update_kind(upd)
    obj = upd.get(kind) if isinstance(upd.get(kind), dict) else {}
    payload = {"kind": kind}
    if kind in ("message", "business_message", "edited_message",
                "edited_business_message"):
        payload.update({
            "chat_id": (obj.get("chat") or {}).get("id"),
            "user_id": (obj.get("from") or {}).get("id"),
            "message_id": obj.get("message_id"),
            "message_thread_id": obj.get("message_thread_id"),
            "text": scrub(obj.get("text") or "")[:10000],
            "caption": scrub(obj.get("caption") or "")[:10000],
            "media_group_id": obj.get("media_group_id"),
            "business_connection_id": obj.get("business_connection_id"),
            "media_source": _media_source(obj)})
    elif kind == "callback_query":
        m = obj.get("message") or {}
        payload.update({
            "id": obj.get("id"), "data": scrub(obj.get("data") or "")[:1000],
            "user_id": (obj.get("from") or {}).get("id"),
            "chat_id": (m.get("chat") or {}).get("id"),
            "message_id": m.get("message_id"),
            "message_thread_id": m.get("message_thread_id"),
            "inline_message_id": obj.get("inline_message_id"),
            "chat_instance": obj.get("chat_instance"),
            "game_short_name": obj.get("game_short_name")})
    elif kind == "inline_query":
        payload.update({
            "id": obj.get("id"),
            "user_id": (obj.get("from") or {}).get("id"),
            "query": scrub(obj.get("query") or "")[:1000]})
    else:
        payload.update({
            "id": obj.get("id"),
            "user_id": (obj.get("from") or obj.get("user") or {}).get("id"),
            "chat_id": (obj.get("chat") or {}).get("id"),
            "message_id": obj.get("message_id")})
    return payload


def _write_dead_letter(upd, entry, error):
    """queue/failed/update-<uid>.json, atomically. Raises on failure:
    the caller must NOT ack the update if this cannot be written."""
    uid = upd["update_id"]
    atomic_write(QUEUE / "failed" / f"update-{uid}.json", {
        "update_id": uid,
        "kind": _update_kind(upd),
        "payload": _dead_letter_payload(upd),
        "error": scrub(str(error))[:500],
        "attempts": entry.get("attempts"),
        "first_seen": entry.get("first_seen"),
        "last_seen": entry.get("last_seen"),
        "dead_lettered_at": now_iso()})


def _reconstruct_update(dlq):
    kind = dlq.get("kind")
    p = dlq.get("payload") if isinstance(dlq.get("payload"), dict) else {}
    uid = dlq.get("update_id")
    if kind in ("message", "business_message", "edited_message",
                "edited_business_message"):
        msg = {"message_id": p.get("message_id"),
               "chat": {"id": p.get("chat_id")},
               "from": {"id": p.get("user_id")}}
        if p.get("message_thread_id") is not None:
            msg["message_thread_id"] = p["message_thread_id"]
        if p.get("text"):
            msg["text"] = p["text"]
        if p.get("caption"):
            msg["caption"] = p["caption"]
        if p.get("media_group_id"):
            msg["media_group_id"] = p["media_group_id"]
        source = p.get("media_source")
        if _valid_media_source(source):
            msg.update(_msg_from_media_source(source))
        return {"update_id": uid, kind: msg}
    if kind == "callback_query":
        cq = {"id": p.get("id"), "data": p.get("data") or "",
              "from": {"id": p.get("user_id")},
              "chat_instance": p.get("chat_instance"),
              "game_short_name": p.get("game_short_name"),
              "inline_message_id": p.get("inline_message_id")}
        if p.get("chat_id") is not None:
            cq["message"] = {"message_id": p.get("message_id"),
                             "chat": {"id": p.get("chat_id")},
                             "message_thread_id":
                                 p.get("message_thread_id")}
        return {"update_id": uid, kind: cq}
    if kind == "inline_query":
        return {"update_id": uid, kind: {
            "id": p.get("id"), "from": {"id": p.get("user_id")},
            "query": p.get("query") or ""}}
    return {"update_id": uid, kind: {
        "id": p.get("id"), "from": {"id": p.get("user_id")},
        "chat": {"id": p.get("chat_id")},
        "message_id": p.get("message_id")}}


def replay_dead_letter(uid):
    """Controlled replay of queue/failed/update-<uid>.json: rebuild the
    minimal update and handle it again. Deterministic-rid dedup makes
    this safe if the original attempt partially succeeded. On success
    (or dedup skip) the dead letter and its failure counter are
    cleared; on failure both are kept. Returns True/False."""
    if not _valid_update_id(uid):
        log(f"replay_dead_letter: invalid update_id {uid!r}")
        return False
    path = QUEUE / "failed" / f"update-{uid}.json"
    status, dlq = load_json_status(path, None)
    if status != "ok" or not isinstance(dlq, dict):
        log(f"replay_dead_letter: no readable dead letter for {uid}")
        return False
    try:
        handled = handle_update(_reconstruct_update(dlq))
    except Exception as e:
        log(f"replay of update {uid} failed again: "
            f"{scrub(str(e))[:200]}")
        return False
    if handled is False:
        return False
    path.unlink(missing_ok=True)
    state_status, state = load_state()
    if state_status == "ok":
        failures = state["update_failures"]
        if failures.pop(str(uid), None) is not None:
            try:
                write_state(state["offset"], failures)
            except Exception as e:
                log(f"replay {uid}: clearing failure counter failed: "
                    f"{scrub(str(e))[:160]}")
    log(f"replayed dead-letter update {uid}")
    return True



_POLL_AUTH_MAX = 5  # consecutive 401/404 before giving up loudly


def _poll_backoff(streak):
    """Exponential backoff with jitter for getUpdates network/5xx
    failures: 2,4,8,... capped at 300s, plus up to 25% jitter so a
    fleet of bridges does not retry in lockstep."""
    base = min(300, 2 * 2 ** max(0, streak - 1))
    return base + random.uniform(0, base * 0.25)


def _poll_error(r, sleep_seconds):
    """Record a getUpdates failure in status state. Returns the
    sleep to use; raises _FatalExit(78) after _POLL_AUTH_MAX
    consecutive auth failures (revoked/wrong token must not loop
    forever -- the supervisor is told not to restart-loop either)."""
    code = r.get("error_code") if isinstance(r, dict) else None
    with _STATUS_LOCK:
        _STATUS["poll_error_streak"] += 1
        streak = _STATUS["poll_error_streak"]
        _STATUS["last_poll_error"] = {
            "at": time.time(), "error_code": code,
            "description": scrub(str((r or {}).get("description")
                                     or "getUpdates failed"))[:200]}
        if code in (401, 404):
            _STATUS.setdefault("poll_auth_streak", 0)
            _STATUS["poll_auth_streak"] += 1
            auth_streak = _STATUS["poll_auth_streak"]
        else:
            _STATUS["poll_auth_streak"] = 0
            auth_streak = 0
    if code in (401, 404) and auth_streak >= _POLL_AUTH_MAX:
        msg = (f"FATAL: Telegram rejected the bot token "
               f"({code}) {auth_streak} times in a row; giving up. "
               "Check TELEGRAM_BOT_TOKEN/config.json, then restart "
               "the daemon manually.")
        with _STATUS_LOCK:
            _STATUS["fatal_error"] = msg
        _write_status()
        _sd_notify("STOPPING=1")
        raise _FatalExit(msg, exit_code=78)
    return sleep_seconds(streak) if callable(sleep_seconds) \
        else sleep_seconds


def poll_once(offset, update_failures, now=None):
    """One getUpdates round. Returns (offset, update_failures,
    sleep_seconds). Testable step extracted from main()'s loop.

    Offset is persisted only after an update was handled durably.
    A failing update is NOT acked: its counter+next_try persist in
    state.json (surviving restart) with backoff between attempts, and
    after _UPDATE_MAX_FAILURES it is dead-lettered to
    queue/failed/update-<uid>.json BEFORE acking; if the dead letter
    cannot be written the update stays unacked. State-write failures
    log and stop the batch; they never kill the daemon."""
    now = time.time() if now is None else now
    failures = _sanitize_update_failures(update_failures)

    def persist(new_offset, new_failures):
        try:
            write_state(new_offset, new_failures)
            with _STATUS_LOCK:
                _STATUS["offset"] = new_offset
            return True
        except Exception as e:
            log(f"state write failed (offset {new_offset} not "
                f"persisted): {scrub(str(e))[:160]}")
            return False

    _beat("poller")
    with _STATUS_LOCK:
        _STATUS["offset"] = offset
    r = api("getUpdates", {"offset": offset, "timeout": 25,
                           "allowed_updates": _ALLOWED_UPDATES},
            timeout=35)
    _beat("poller")
    if not isinstance(r, dict) or not r.get("ok"):
        code = r.get("error_code") if isinstance(r, dict) else None
        if code == 409:
            log("getUpdates 409 Conflict: another process is polling with "
                "the SAME bot token (second install/checkout?). Stop the "
                "other instance; this one will keep retrying.")
            return offset, failures, _poll_error(
                r, lambda streak: min(300, 30 * 2 ** max(0, streak - 1)))
        log(f"getUpdates error {(r or {}).get('description')}")
        retry_after = ((r or {}).get("parameters") or {}).get(
            "retry_after") or 0
        if not isinstance(retry_after, (int, float)) \
                or isinstance(retry_after, bool) or retry_after < 0:
            retry_after = 0
        if code == 429 and retry_after:
            # Honour retry_after IN FULL (no 60s cap): polling sooner
            # only extends the flood limit. The main loop sleeps in
            # heartbeat-sized chunks, so a long wait is not "stale".
            return offset, failures, _poll_error(r, retry_after + 1)
        # Network failure / 5xx / other: exponential backoff + jitter.
        return offset, failures, _poll_error(r, _poll_backoff)
    with _STATUS_LOCK:
        _STATUS["last_poll_ok_at"] = time.time()
        _STATUS["poll_error_streak"] = 0
        _STATUS["poll_auth_streak"] = 0
    result = r.get("result")
    if not isinstance(result, list):
        log("getUpdates returned non-list result; not acking anything")
        return offset, failures, _poll_error(
            {"description": "getUpdates returned non-list result"},
            _poll_backoff)
    for upd in result:
        if not isinstance(upd, dict):
            log("skipped non-dict update from Telegram")
            continue
        uid = upd.get("update_id")
        if not _valid_update_id(uid):
            log(f"skipped update with invalid update_id {uid!r}")
            continue
        if uid < offset:
            continue  # already acked; redelivery noise
        entry = failures.get(str(uid))
        if entry and entry.get("next_try", 0) > now:
            return offset, failures, min(5, entry["next_try"] - now)
        try:
            handle_update(upd)
        except _QueueCapacityError as e:
            # Backpressure is not a poison update. Keep this update at the
            # current Telegram offset so it is fetched again once capacity
            # is available; never dead-letter or silently drop it.
            _set_queue_backpressure(True, e.pending, e.maximum)
            return offset, failures, 5
        except Exception as e:
            entry = dict(entry or {})
            entry["attempts"] = entry.get("attempts", 0) + 1
            entry.setdefault("first_seen", now_iso())
            entry["last_seen"] = now_iso()
            entry["error"] = scrub(str(e))[:200]
            log(f"handle error update={uid} failure "
                f"{entry['attempts']}: {entry['error']}")
            if entry["attempts"] < _UPDATE_MAX_FAILURES:
                backoff = _UPDATE_FAILURE_BACKOFF[entry["attempts"] - 1]
                entry["next_try"] = now + backoff
                failures[str(uid)] = entry
                persist(offset, failures)
                return offset, failures, min(5, backoff)
            try:
                _write_dead_letter(upd, entry, e)
            except Exception as dlq_error:
                entry["next_try"] = now + _UPDATE_FAILURE_BACKOFF[-1]
                failures[str(uid)] = entry
                persist(offset, failures)
                log(f"dead-letter write for update {uid} failed; "
                    f"NOT acking: {scrub(str(dlq_error))[:160]}")
                return offset, failures, min(
                    5, _UPDATE_FAILURE_BACKOFF[-1])
            failures.pop(str(uid), None)
            new_offset = max(offset, uid + 1)
            if not persist(new_offset, failures):
                failures[str(uid)] = entry
                return offset, failures, 1
            offset = new_offset
            log(f"poison update {uid} dead-lettered after "
                f"{entry['attempts']} failures and acked")
            continue
        had_entry = failures.pop(str(uid), None)
        new_offset = max(offset, uid + 1)
        if not persist(new_offset, failures):
            if had_entry is not None:
                failures[str(uid)] = had_entry
            return offset, failures, 1  # stop batch; dedup covers retry
        offset = new_offset
    return offset, failures, 0


def _sleep_with_heartbeat(seconds, thread_name="poller"):
    """Sleep in chunks, beating the thread heartbeat: a long
    retry_after wait is a healthy daemon, not a stale one."""
    deadline = time.monotonic() + max(0, seconds)
    while True:
        _beat(thread_name)
        left = deadline - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(5, left))


def migrate_encrypted_storage():
    """Migrate queue JSON and history one file at a time using atomic
    replacement. Mixed plaintext/encrypted files are restart-safe; a
    wrong key aborts without modifying any file. Corrupt files are left
    intact for operator inspection/quarantine, never silently rebuilt."""
    if not CFG.get("storage_encryption_enabled", False):
        return {"queue_files": 0, "history": False}
    _storage_key()  # validate before the first read/write
    migrated = 0
    for area in ("replies", "outbound", "failed", "drafts"):
        directory = QUEUE / area
        if not directory.exists():
            continue
        for path in directory.glob("*.json"):
            before = _read_bytes_with_retry(path)
            status, _value = load_json_status(path, None)
            if status == "ok" and not storage_crypto.is_envelope(before):
                if not storage_crypto.is_envelope(_read_bytes_with_retry(path)):
                    raise RuntimeError(
                        f"legacy queue record migration did not complete: {path.name}")
                migrated += 1
            elif status == "corrupt":
                log(f"WARNING: corrupt queue record preserved during "
                    f"storage migration: {path.name}")
    history_migrated = False
    if HISTORY.exists():
        before = _read_bytes_with_retry(HISTORY)
        _history_read_bytes()
        history_migrated = not storage_crypto.is_envelope(before)
    return {"queue_files": migrated, "history": history_migrated}


def main():
    """Returns a process exit code: 0 clean, 78 config/token/state/
    another-instance (supervisor must not restart-loop), 75
    transient startup failure (bounded supervisor retry)."""
    try:
        validate_config(CFG)  # loud exit on placeholder/malformed config
    except SystemExit as e:
        print(e, file=sys.stderr, flush=True)
        return 78
    if PROXY_MODE and not TOKEN:
        print("FATAL: proxy mode requires TELEGRAM_PROXY_SECRET in the daemon environment.",
              file=sys.stderr, flush=True)
        return 78
    try:
        if CONFIG_PATH.exists():
            os.chmod(CONFIG_PATH, 0o600)  # may contain the bot token
    except Exception:
        pass
    _lock_f = open(BRIDGE / "daemon.instance.lock", "a+b")
    if not acquire_instance_lock(_lock_f):
        # Another daemon owns this folder: exit nonzero with the
        # no-restart code so systemd/Task Scheduler do not loop a
        # second poller against the first.
        log("another daemon instance running in this directory; "
            "exiting (78)")
        return 78
    if CFG.get("storage_encryption_enabled", False):
        try:
            migration = migrate_encrypted_storage()
            log("encrypted storage migration ready: "
                f"{migration['queue_files']} queue files, "
                f"history_migrated={migration['history']}")
        except storage_crypto.StorageEncryptionError as e:
            log(f"FATAL: encrypted storage unavailable: {e}")
            return 78
        except Exception as e:
            log(f"FATAL: encrypted storage migration failed: "
                f"{scrub(str(e))[:160]}")
            return 78
    _write_instance_info(_lock_f)
    _write_status()
    try:
        # getMe sanity: catch a wrong/revoked token immediately, not
        # via an endless getUpdates retry loop.
        me = api("getMe", {}, timeout=15)
        if me.get("ok"):
            log(f"bot identity ok: @{(me.get('result') or {}).get('username')}")
        elif me.get("error_code") in (401, 404):
            msg = ("FATAL: Telegram rejected the bot token (getMe "
                   f"{me.get('error_code')}). Check "
                   "TELEGRAM_BOT_TOKEN/config.")
            with _STATUS_LOCK:
                _STATUS["fatal_error"] = msg
            _write_status()
            log(msg)
            return 78
        else:
            log(f"getMe check inconclusive: {me.get('description')}; "
                "continuing")
        offset = resolve_initial_offset()
        update_failures = _load_update_failures()
        with _STATUS_LOCK:
            _STATUS["offset"] = offset
        # Resume media downloads interrupted by a crash/restart.
        # After the instance lock, so two daemons never recover the
        # same placeholder. Downloads go to the bounded media pool.
        try:
            recover_media_pending()
        except Exception as e:
            log(f"startup media recovery failed {scrub(str(e))[:160]}; "
                "the sweeper will retry")
        threading.Thread(target=reply_loop, daemon=True,
                         name="sweeper").start()
        _start_fast_workers()  # [] unless fast_path_enabled
        _beat("poller")
        _write_heartbeat("poller")
        # systemd Type=notify: ready once polling can start. The
        # watchdog is pinged by the sweeper only while every thread
        # heartbeat is fresh (see reply_loop).
        _sd_notify("READY=1")
        try:
            register_commands()
        except Exception as e:
            log(f"register commands failed {scrub(str(e))[:160]}")
        log(f"daemon start offset={offset} version={__version__} "
            f"pid={os.getpid()}")
        while True:
            _beat("poller")
            offset, update_failures, sleep_seconds = poll_once(
                offset, update_failures)
            if sleep_seconds:
                _sleep_with_heartbeat(sleep_seconds, "poller")
    except _FatalExit as e:
        print(e, file=sys.stderr, flush=True)
        log(str(e))
        _sd_notify("STOPPING=1")
        return e.exit_code
    except KeyboardInterrupt:
        _sd_notify("STOPPING=1")
        return 0
    finally:
        _remove_own_pidfile()


if __name__ == "__main__":
    sys.exit(main())