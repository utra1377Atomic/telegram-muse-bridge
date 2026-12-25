"""Crash-safe journal for externally visible Telegram delivery calls.
Only operation metadata is persisted; message bodies, tokens and media are not.
An IN_FLIGHT call found after restart becomes AMBIGUOUS and is never replayed.
"""
import base64, contextlib, hashlib, json, os, tempfile, threading, time, uuid
import storage_crypto
_local = threading.local()
_lock = threading.RLock()
_path = None
_loaded = False
_latest = {}
_crash_hook = None
_encrypt = False
_JOURNAL_PREFIX = b"TBJENC1:"


def configure(path, encrypt=False):
    global _path, _loaded, _latest, _encrypt
    with _lock:
        _path, _loaded, _latest = os.fspath(path), False, {}
        _encrypt = bool(encrypt)


def _encode_event(event):
    raw = json.dumps(event, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if _encrypt:
        sealed = storage_crypto.seal(
            raw, storage_crypto.load_key(), "delivery-intent-jsonl")
        return _JOURNAL_PREFIX + base64.b64encode(sealed) + b"\n"
    return raw + b"\n"


def _decode_event(line):
    # Windows text-mode append historically translated LF to CRLF. Accept
    # those existing records while new appends explicitly use binary mode.
    line = line.rstrip(b"\\r")
    if line.startswith(_JOURNAL_PREFIX):
        try:
            sealed = base64.b64decode(line[len(_JOURNAL_PREFIX):], validate=True)
        except Exception as exc:
            raise storage_crypto.StorageIntegrityError(
                "delivery journal envelope is malformed") from exc
        plain = storage_crypto.open_sealed(
            sealed, storage_crypto.load_key(), "delivery-intent-jsonl")
        if plain is None:
            raise storage_crypto.StorageIntegrityError(
                "delivery journal encryption envelope is missing")
        return json.loads(plain.decode("utf-8"))
    return json.loads(line.decode("utf-8"))


def set_crash_hook(hook):
    global _crash_hook
    _crash_hook = hook


def _inject(point):
    if _crash_hook:
        _crash_hook(point)


def _append(event):
    if not _path:
        raise RuntimeError("delivery intent journal is not configured")
    parent = os.path.dirname(_path) or "."
    os.makedirs(parent, exist_ok=True)
    raw = _encode_event(event)
    fd = os.open(_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND
                 | getattr(os, "O_BINARY", 0), 0o600)
    try:
        view = memoryview(raw)
        while view:
            n = os.write(fd, view)
            view = view[n:]
        os.fsync(fd)
    finally:
        os.close(fd)
    if os.name != "nt":
        dfd = os.open(parent, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)



def _source_delivery_exists(delivery_id):
    """Conservative queue-liveness check before expiring old confirmations."""
    if not _path or not delivery_id:
        return True
    root = os.path.dirname(_path) or "."
    raw = str(delivery_id)
    rid = raw.split(":", 1)[1] if ":" in raw else raw
    if not rid or any(ch in rid for ch in ("/", "\\", "..")):
        return True
    for sub, suffix in (("requests", ".json"), ("replies", ".json"),
                        ("outbound", ".json"), ("drafts", ".json"),
                        ("failed", ".json"), ("claims", ".claim")):
        if os.path.exists(os.path.join(root, sub, rid + suffix)):
            return True
    return False


def compact(retention_seconds=90 * 86400):
    """Atomically compact and expire only old CONFIRMED tombstones.

    CONFIRMED entries are eligible only after the configured retention
    window AND after every known source queue item has disappeared.
    PREPARED, IN_FLIGHT and AMBIGUOUS are never age-expired. This is a
    bounded retention policy for completed operations, not Exactly Once.
    """
    with _lock:
        _load()
        if not _path:
            raise RuntimeError("delivery intent journal is not configured")
        now = time.time()
        retention = max(0, int(retention_seconds))
        expired = []
        for op, event in list(_latest.items()):
            at = event.get("at")
            if (event.get("state") == "CONFIRMED"
                    and isinstance(at, (int, float))
                    and not isinstance(at, bool)
                    and now - at >= retention
                    and not _source_delivery_exists(event.get("delivery_id"))):
                expired.append(op)
        for op in expired:
            _latest.pop(op, None)
        parent = os.path.dirname(_path) or "."
        os.makedirs(parent, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".delivery-intents.", suffix=".tmp", dir=parent)
        tmp = tmp_name
        try:
            with os.fdopen(fd, "wb") as stream:
                for op in sorted(_latest):
                    stream.write(_encode_event(_latest[op]))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, _path)
            if os.name != "nt":
                dfd = os.open(parent, os.O_RDONLY)
                try:
                    os.fsync(dfd)
                finally:
                    os.close(dfd)
        finally:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
        return {"kept": len(_latest), "expired": len(expired)}


def rotate_key(old_key, new_key):
    """Re-encrypt every journal record under a new storage key atomically.

    Caller must first preserve an offline backup of the old key and stop
    other writers. The active process continues using its configured key;
    restart/configure with the new key after this function returns.
    """
    with _lock:
        if not _path or not os.path.exists(_path):
            raise RuntimeError("delivery intent journal is not configured")
        encoded = []
        with open(_path, "rb") as stream:
            for raw_line in stream:
                line = raw_line[:-1] if raw_line.endswith(b"\n") else raw_line
                if line.startswith(_JOURNAL_PREFIX):
                    sealed = base64.b64decode(line[len(_JOURNAL_PREFIX):], validate=True)
                    plain = storage_crypto.open_sealed(
                        sealed, old_key, "delivery-intent-jsonl")
                    if plain is None:
                        raise storage_crypto.StorageIntegrityError(
                            "journal key rotation found a non-envelope record")
                    event = json.loads(plain.decode("utf-8"))
                else:
                    event = json.loads(line.decode("utf-8"))
                raw = json.dumps(event, sort_keys=True,
                                 separators=(",", ":")).encode("utf-8")
                sealed_new = storage_crypto.seal(
                    raw, new_key, "delivery-intent-jsonl")
                encoded.append(_JOURNAL_PREFIX
                               + base64.b64encode(sealed_new) + b"\n")
        parent = os.path.dirname(_path) or "."
        fd, tmp_name = tempfile.mkstemp(
            prefix=".delivery-intents.rotate.", suffix=".tmp", dir=parent)
        try:
            with os.fdopen(fd, "wb") as stream:
                for line in encoded:
                    stream.write(line)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp_name, _path)
            if os.name != "nt":
                dfd = os.open(parent, os.O_RDONLY)
                try:
                    os.fsync(dfd)
                finally:
                    os.close(dfd)
        finally:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass
        _loaded = False
        _latest = {}
        return len(encoded)

def _load():
    global _loaded, _latest
    if _loaded:
        return
    _latest = {}
    migrate_plaintext = False
    if _path and os.path.exists(_path):
        with open(_path, "rb") as f:
            for raw_line in f:
                complete = raw_line.endswith(b"\n")
                line = raw_line[:-1] if complete else raw_line
                try:
                    if _encrypt and not line.startswith(_JOURNAL_PREFIX):
                        migrate_plaintext = True
                    e = _decode_event(line)
                    if isinstance(e, dict) and isinstance(e.get("op"), str):
                        _latest[e["op"]] = e
                except (ValueError, TypeError):
                    if complete:
                        raise RuntimeError("delivery intent journal is corrupt")
    _loaded = True
    # Upgrade legacy plaintext metadata atomically when encryption is enabled.
    if _encrypt and migrate_plaintext:
        compact()
    for op, e in list(_latest.items()):
        if e.get("state") == "IN_FLIGHT":
            n = dict(e, state="AMBIGUOUS", recovered_at=time.time(),
                     reason="process restarted while Telegram call was in flight")
            _append(n)
            _latest[op] = n


@contextlib.contextmanager
def scope(delivery_id):
    previous = getattr(_local, "scope", None)
    _local.scope = {"id": str(delivery_id), "seq": 0, "counts": {}, "slots": []}
    try:
        with _lock:
            _load()
        yield
    finally:
        _local.scope = previous


@contextlib.contextmanager
def operation(name):
    """Attach a stable logical part/index to the next API call."""
    ctx = getattr(_local, "scope", None)
    if ctx is None:
        yield
        return
    old = list(ctx.get("slots") or [])
    ctx["slots"] = old + [str(name)]
    try:
        yield
    finally:
        ctx["slots"] = old


def active():
    return getattr(_local, "scope", None) is not None


def call(method, payload, multipart, sender):
    ctx = getattr(_local, "scope", None)
    if ctx is None:
        return sender()
    with _lock:
        _load()
        ctx["seq"] += 1
        seq = ctx["seq"]
        material = json.dumps(payload or {}, sort_keys=True, separators=(",", ":"),
                              ensure_ascii=False, default=str).encode()
        if multipart:
            material += b"\0multipart\0" + hashlib.sha256(multipart[0]).digest()
        fingerprint = hashlib.sha256(method.encode() + b"\0" + material).hexdigest()
        slots = ctx.get("slots") or []
        if slots:
            slot_key = "/".join(slots)
            occurrence = ctx["counts"].get(slot_key, 0)
            ctx["counts"][slot_key] = occurrence + 1
            suffix = f"{slot_key}:call:{occurrence}"
        else:
            suffix = f"seq:{seq}"
        op = f"{ctx['id']}:{suffix}"
        old = _latest.get(op)
        if old:
            if old.get("fingerprint") != fingerprint:
                return {"ok": False, "ambiguous": True,
                        "description": "delivery intent fingerprint changed; parked"}
            if old.get("state") == "CONFIRMED":
                result = old.get("result") or {}
                return dict(result) if isinstance(result, dict) else {"ok": True}
            if old.get("state") == "AMBIGUOUS":
                return {"ok": False, "ambiguous": True,
                        "description": "prior Telegram call is ambiguous; parked without retry"}
            if old.get("state") == "IN_FLIGHT":
                parked = dict(old, state="AMBIGUOUS", at=time.time(),
                              reason="previous sender exited without a durable result")
                _append(parked)
                _latest[op] = parked
                return {"ok": False, "ambiguous": True,
                        "description": "previous Telegram call has no durable result; parked"}
        prepared = {"v": 1, "op": op, "delivery_id": ctx["id"], "seq": seq,
                    "method": method, "fingerprint": fingerprint,
                    "state": "PREPARED", "at": time.time()}
        if not old:
            _append(prepared)
            _latest[op] = prepared
        _inject("after_prepared")
        inflight = dict(prepared, state="IN_FLIGHT", at=time.time())
        _append(inflight)
        _latest[op] = inflight
    _inject("before_send")
    try:
        result = sender()
    except Exception:
        # A transport exception does not prove that Telegram rejected the
        # request. Persist ambiguity and never retry this operation key.
        with _lock:
            final = dict(inflight, state="AMBIGUOUS", at=time.time(),
                         reason="transport exception; Telegram outcome is unknown")
            _append(final)
            _latest[op] = final
        return {"ok": False, "ambiguous": True,
                "description": "Telegram transport failed with unknown outcome; parked"}
    _inject("after_sender_before_confirm")
    with _lock:
        if result.get("ok"):
            final = dict(inflight, state="CONFIRMED", at=time.time(),
                         result={"ok": True})
        elif result.get("ambiguous"):
            final = dict(inflight, state="AMBIGUOUS", at=time.time(),
                         reason="Telegram outcome may have been accepted")
        elif result.get("transient") or result.get("error_code") == 429:
            final = dict(prepared, state="PREPARED", at=time.time(),
                         reason="known retryable non-delivery")
        else:
            final = dict(inflight, state="CONFIRMED", at=time.time(),
                         result={k: result[k] for k in
                                 ("ok", "description", "error_code", "parameters")
                                 if k in result})
        _append(final)
        _latest[op] = final
    return result


def decorate(kind):
    def apply(fn):
        def wrapped(path, *args, **kwargs):
            # The queue filename is the durable identity. Randomizing draft
            # IDs made PREPARED/CONFIRMED records impossible to reconcile
            # after restart or repeated polling.
            with scope(f"{kind}:{getattr(path, 'stem', str(path))}"):
                return fn(path, *args, **kwargs)
        wrapped.__name__, wrapped.__doc__ = fn.__name__, fn.__doc__
        return wrapped
    return apply


def decorate_update(kind):
    """Stable delivery scope for Telegram updates, keyed by update_id."""
    def apply(fn):
        def wrapped(update, *args, **kwargs):
            update_id = update.get("update_id") if isinstance(update, dict) else None
            if isinstance(update_id, int) and not isinstance(update_id, bool) and update_id >= 0:
                identity = str(update_id)
            else:
                identity = "unkeyed-" + uuid.uuid4().hex
            with scope(f"{kind}:{identity}"):
                return fn(update, *args, **kwargs)
        wrapped.__name__, wrapped.__doc__ = fn.__name__, fn.__doc__
        return wrapped
    return apply
