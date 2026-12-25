"""Daemon-owned encrypted Outbox attachment store.

Descriptor v1 separates daemon-owned ciphertext from user-owned source files.
Plaintext is held only in memory for the duration of a Multipart send.
"""
import io
import os
from pathlib import Path

import storage_crypto

DESCRIPTOR_VERSION = 1
STORAGE_KIND = "outbox-attachment"


class OutboxDescriptorError(ValueError):
    pass


def _private_dir(path):
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def prepare(source, queue_root, key, request_id, index):
    """Create/reuse a durable encrypted copy; never mutate/delete source."""
    source = Path(source).resolve(strict=True)
    if not source.is_file():
        raise OutboxDescriptorError("Outbox source is not a regular file")
    root = _private_dir(Path(queue_root) / "outbox-owned")
    item_dir = _private_dir(root / str(request_id))
    destination = item_dir / (str(int(index)) + ".enc")
    # Atomic write + fsync inside seal_file. Re-running after a crash before
    # descriptor persistence safely replaces the orphan sidecar.
    storage_crypto.seal_file(source, destination, key, STORAGE_KIND)
    try:
        os.chmod(destination, 0o600)
    except OSError:
        pass
    return {
        "version": DESCRIPTOR_VERSION,
        "ownership": "daemon",
        "source_ownership": "user",
        "storage": "aes-256-gcm",
        "state": "READY",
        "encrypted_path": destination.relative_to(Path(queue_root).resolve()).as_posix(),
        "source_path": str(source),
        "source_delete_authorized": False,
        "name": source.name,
        "size": source.stat().st_size,
    }


def validate_descriptor(descriptor, queue_root):
    if not isinstance(descriptor, dict):
        raise OutboxDescriptorError("Outbox descriptor must be an object")
    if (descriptor.get("version") != DESCRIPTOR_VERSION
            or descriptor.get("ownership") != "daemon"
            or descriptor.get("source_ownership") != "user"
            or descriptor.get("storage") != "aes-256-gcm"
            or descriptor.get("state") != "READY"
            or descriptor.get("source_delete_authorized") is not False):
        raise OutboxDescriptorError("Unsupported or unsafe Outbox descriptor")
    root = (Path(queue_root) / "outbox-owned").resolve()
    candidate = (Path(queue_root) / str(descriptor.get("encrypted_path", ""))).resolve()
    try:
        candidate.relative_to(root)
    except Exception as exc:
        raise OutboxDescriptorError("Encrypted Outbox path escaped daemon storage") from exc
    if candidate.suffix != ".enc" or not candidate.is_file():
        raise OutboxDescriptorError("Encrypted Outbox object is missing")
    return candidate


def open_stream(descriptor, queue_root, key):
    """Authenticate ciphertext and return an in-memory binary stream."""
    path = validate_descriptor(descriptor, queue_root)
    raw = path.read_bytes()
    plain = storage_crypto.open_sealed(raw, key, STORAGE_KIND)
    if plain is None:
        raise OutboxDescriptorError("Outbox object is not encrypted")
    expected = descriptor.get("size")
    if not isinstance(expected, int) or expected != len(plain):
        raise OutboxDescriptorError("Outbox plaintext size mismatch")
    return io.BytesIO(plain), len(plain), str(descriptor.get("name") or "file")


def cleanup_descriptor(descriptor, queue_root):
    """Delete only the daemon-owned ciphertext, never the source."""
    path = validate_descriptor(descriptor, queue_root)
    path.unlink(missing_ok=True)
    try:
        path.parent.rmdir()
    except OSError:
        pass
