"""Daemon-owned encrypted Outbox attachment store.

Descriptor v1 separates daemon-owned ciphertext from user-owned source files.
Plaintext is held only in memory for the duration of a Multipart send.
"""
import io
import os
import re
import hashlib
import stat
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
    if (not isinstance(request_id, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", request_id)):
        raise OutboxDescriptorError("Invalid Outbox request identity")
    if not isinstance(index, int) or isinstance(index, bool) or index < 0 or index > 1000:
        raise OutboxDescriptorError("Invalid Outbox attachment slot")
    source = Path(source).resolve(strict=True)
    if not source.is_file():
        raise OutboxDescriptorError("Outbox source is not a regular file")
    root_path = Path(queue_root) / "outbox-owned"
    if root_path.is_symlink():
        raise OutboxDescriptorError("Outbox storage root must not be a symlink")
    root = _private_dir(root_path)
    item_path = root / str(request_id)
    if item_path.is_symlink():
        raise OutboxDescriptorError("Outbox request directory must not be a symlink")
    item_dir = _private_dir(item_path)
    destination = item_dir / (str(int(index)) + ".enc")
    # Open the exact source object without following a last-component
    # symlink. Encrypt bytes read from that descriptor, then atomically
    # persist ciphertext. Re-running after a crash before descriptor
    # persistence safely replaces the orphan sidecar.
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(source, flags)
    try:
        st = os.fstat(fd)
        import stat
        if not stat.S_ISREG(st.st_mode) or st.st_nlink > 1:
            raise OutboxDescriptorError("Outbox source identity is unsafe")
        chunks = []
        remaining = st.st_size
        while remaining:
            chunk = os.read(fd, min(1024 * 1024, remaining))
            if not chunk:
                raise OutboxDescriptorError("Outbox source changed while reading")
            chunks.append(chunk)
            remaining -= len(chunk)
        if os.read(fd, 1):
            raise OutboxDescriptorError("Outbox source grew while reading")
        if os.fstat(fd).st_ino != st.st_ino or os.fstat(fd).st_dev != st.st_dev:
            raise OutboxDescriptorError("Outbox source identity changed")
    finally:
        os.close(fd)
    return prepare_bytes(b"".join(chunks), source.name, queue_root,
                         key, request_id, index)


def prepare_bytes(payload, source_name, queue_root, key, request_id, index):
    """Persist an already safely-opened source payload as ciphertext."""
    if (not isinstance(request_id, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", request_id)):
        raise OutboxDescriptorError("Invalid Outbox request identity")
    if not isinstance(index, int) or isinstance(index, bool) or index < 0 or index > 1000:
        raise OutboxDescriptorError("Invalid Outbox attachment slot")
    if not isinstance(payload, (bytes, bytearray, memoryview)):
        raise OutboxDescriptorError("Outbox payload must be bytes")
    payload = bytes(payload)
    root_path = Path(queue_root) / "outbox-owned"
    if root_path.is_symlink():
        raise OutboxDescriptorError("Outbox storage root must not be a symlink")
    root = _private_dir(root_path)
    item_path = root / str(request_id)
    if item_path.is_symlink():
        raise OutboxDescriptorError("Outbox request directory must not be a symlink")
    item_dir = _private_dir(item_path)
    destination = item_dir / (str(int(index)) + ".enc")
    ciphertext = storage_crypto.seal(payload, key, STORAGE_KIND)
    storage_crypto.atomic_replace_bytes(destination, ciphertext, mode=0o600)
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
        "source_delete_authorized": False,
        "name": Path(str(source_name or "file")).name,
        "size": len(payload),
        "ciphertext_sha256": hashlib.sha256(ciphertext).hexdigest(),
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
    root_path = Path(queue_root) / "outbox-owned"
    if root_path.is_symlink():
        raise OutboxDescriptorError("Outbox storage root is a symlink")
    root = root_path.resolve()
    raw_candidate = Path(queue_root) / str(descriptor.get("encrypted_path", ""))
    if raw_candidate.is_symlink() or raw_candidate.parent.is_symlink():
        raise OutboxDescriptorError("Encrypted Outbox path contains a symlink")
    candidate = raw_candidate.resolve()
    try:
        candidate.relative_to(root)
    except Exception as exc:
        raise OutboxDescriptorError("Encrypted Outbox path escaped daemon storage") from exc
    if candidate.suffix != ".enc" or not candidate.is_file():
        raise OutboxDescriptorError("Encrypted Outbox object is missing")
    st = candidate.stat()
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise OutboxDescriptorError("Encrypted Outbox object identity is unsafe")
    return candidate


def open_stream(descriptor, queue_root, key):
    """Authenticate ciphertext and return an in-memory binary stream."""
    path = validate_descriptor(descriptor, queue_root)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise OutboxDescriptorError("Encrypted Outbox object identity changed")
        chunks = []
        while True:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            chunks.append(chunk)
        raw = b"".join(chunks)
    finally:
        os.close(fd)
    if not isinstance(descriptor.get("ciphertext_sha256"), str) or not hashlib.sha256(raw).hexdigest() == descriptor["ciphertext_sha256"]:
        raise OutboxDescriptorError("Outbox ciphertext digest mismatch")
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
