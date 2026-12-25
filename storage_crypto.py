"""Versioned authenticated encryption for local bridge state.

Envelope: TBENC\\x01 || canonical JSON containing AES-256-GCM nonce,
key identifier, ciphertext and storage-kind binding. The key is supplied
only through BRIDGE_STORAGE_KEY (base64-encoded 32 random bytes).

This protects data at rest from offline disk theft when the key is kept
outside the data directory. It does NOT protect against a process running
as the daemon's UID: that process can usually read the environment/key
and can observe plaintext while the daemon uses it.
"""
import base64
import hashlib
import json
import os
import tempfile
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

MAGIC = b"TBENC" + bytes((1,))
VERSION = 1
ALGORITHM = "AES-256-GCM"
KEY_ENV = "BRIDGE_STORAGE_KEY"
NONCE_BYTES = 12
KEY_BYTES = 32


class StorageEncryptionError(Exception):
    """Base class for encrypted-storage failures."""


class StorageKeyMissing(StorageEncryptionError):
    """Encryption is enabled but no valid key is configured."""


class StorageKeyMismatch(StorageEncryptionError):
    """The configured key is not the key that encrypted this file."""


class StorageIntegrityError(StorageEncryptionError):
    """Encrypted envelope is malformed, altered, or fails authentication."""


def load_key(value=None):
    value = os.environ.get(KEY_ENV) if value is None else value
    if not isinstance(value, str) or not value:
        raise StorageKeyMissing(
            f"{KEY_ENV} is required when storage_encryption_enabled is true")
    try:
        # Accept standard or URL-safe base64, with or without padding.
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except Exception as exc:
        raise StorageKeyMissing(f"{KEY_ENV} must be base64 for 32 random bytes") from exc
    if len(raw) != KEY_BYTES:
        raise StorageKeyMissing(f"{KEY_ENV} must decode to exactly 32 bytes")
    return raw


def key_id(key):
    return hashlib.sha256(b"telegram-muse-bridge-storage-key-v1" + key).hexdigest()[:24]


def _aad(kind):
    if not isinstance(kind, str) or not kind or len(kind) > 80:
        raise ValueError("invalid encrypted storage kind")
    return MAGIC + b"|" + str(VERSION).encode("ascii") + b"|" + kind.encode("utf-8")


def seal(plaintext, key, kind):
    if not isinstance(plaintext, (bytes, bytearray, memoryview)):
        raise TypeError("plaintext must be bytes-like")
    nonce = os.urandom(NONCE_BYTES)
    ciphertext = AESGCM(key).encrypt(nonce, bytes(plaintext), _aad(kind))
    header = {
        "v": VERSION,
        "alg": ALGORITHM,
        "kind": kind,
        "kid": key_id(key),
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "ciphertext": base64.b64encode(ciphertext).decode("ascii"),
    }
    return MAGIC + json.dumps(
        header, sort_keys=True, separators=(",", ":")).encode("utf-8")


def is_envelope(blob):
    return isinstance(blob, (bytes, bytearray, memoryview)) and bytes(blob).startswith(MAGIC)


def open_sealed(blob, key, expected_kind):
    blob = bytes(blob)
    if not blob.startswith(MAGIC):
        return None  # legacy plaintext; caller decides whether to migrate
    try:
        header = json.loads(blob[len(MAGIC):].decode("utf-8"))
        if (not isinstance(header, dict)
                or header.get("v") != VERSION
                or header.get("alg") != ALGORITHM
                or header.get("kind") != expected_kind):
            raise StorageIntegrityError("encrypted storage envelope metadata is invalid")
        if header.get("kid") != key_id(key):
            raise StorageKeyMismatch(
                "configured storage key does not match encrypted data; "
                "data was not changed")
        nonce = base64.b64decode(header["nonce"], validate=True)
        ciphertext = base64.b64decode(header["ciphertext"], validate=True)
        if len(nonce) != NONCE_BYTES or len(ciphertext) < 16:
            raise StorageIntegrityError("encrypted storage envelope lengths are invalid")
        return AESGCM(key).decrypt(nonce, ciphertext, _aad(expected_kind))
    except StorageKeyMismatch:
        raise
    except InvalidTag as exc:
        raise StorageIntegrityError(
            "encrypted storage authentication failed; data may be modified") from exc
    except StorageIntegrityError:
        raise
    except Exception as exc:
        raise StorageIntegrityError("encrypted storage envelope is malformed") from exc


def atomic_replace_bytes(path, data, mode=0o600):
    """Write+fsync a same-directory temporary then atomically replace."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        # Match the daemon's Windows sharing-violation tolerance.
        delays = (0.01, 0.02, 0.05, 0.1, 0.2, 0.3, 0.5)
        for delay in delays:
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                import time
                time.sleep(delay)
        else:
            os.replace(tmp, path)
        if os.name != "nt":
            try:
                dfd = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(dfd)
                finally:
                    os.close(dfd)
            except OSError:
                pass
        try:
            os.chmod(path, mode)
        except OSError:
            pass
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def seal_file(source, destination, key, kind):
    """Encrypt a bounded local file into a versioned AES-GCM envelope.

    The caller is responsible for enforcing its own size cap. This helper
    reads one file into memory; current bridge media caps are deliberately
    small (default 20 MiB) and callers run under a bounded worker pool.
    """
    source, destination = Path(source), Path(destination)
    blob = source.read_bytes()
    atomic_replace_bytes(destination, seal(blob, key, kind))
    return len(blob)


def open_file(source, destination, key, kind):
    """Authenticate and materialize a sealed file atomically."""
    source, destination = Path(source), Path(destination)
    blob = source.read_bytes()
    plain = open_sealed(blob, key, kind)
    if plain is None:
        raise StorageIntegrityError("expected encrypted file envelope")
    atomic_replace_bytes(destination, plain)
    return len(plain)


def rotate_file(source, destination, old_key, new_key, kind):
    """Re-encrypt one authenticated envelope without exposing plaintext on disk."""
    source, destination = Path(source), Path(destination)
    plain = open_sealed(source.read_bytes(), old_key, kind)
    if plain is None:
        raise StorageIntegrityError("cannot rotate a legacy plaintext file")
    atomic_replace_bytes(destination, seal(plain, new_key, kind))
    return len(plain)
