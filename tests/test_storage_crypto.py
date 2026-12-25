#!/usr/bin/env python3
"""AES-GCM storage envelope regression tests; no network or real secrets."""
import base64
import os
import pathlib
import tempfile
import unittest
from unittest import mock

import storage_crypto as sc


class StorageCryptoTests(unittest.TestCase):
    def setUp(self):
        self.key = bytes(range(32))
        self.other_key = bytes(reversed(range(32)))

    def test_round_trip_is_versioned_and_authenticated(self):
        sealed = sc.seal(b"private conversation", self.key, "history-jsonl")
        self.assertTrue(sc.is_envelope(sealed))
        self.assertNotIn(b"private conversation", sealed)
        self.assertEqual(
            sc.open_sealed(sealed, self.key, "history-jsonl"),
            b"private conversation")

    def test_wrong_key_is_distinguished_and_does_not_decrypt(self):
        sealed = sc.seal(b"keep this", self.key, "queue-json:replies")
        with self.assertRaises(sc.StorageKeyMismatch):
            sc.open_sealed(sealed, self.other_key, "queue-json:replies")

    def test_tampering_fails_authentication(self):
        sealed = bytearray(sc.seal(b"keep this", self.key, "queue-json:requests"))
        sealed[-1] ^= 1
        with self.assertRaises(sc.StorageIntegrityError):
            sc.open_sealed(sealed, self.key, "queue-json:requests")

    def test_wrong_storage_domain_is_rejected(self):
        sealed = sc.seal(b"payload", self.key, "queue-json:requests")
        with self.assertRaises(sc.StorageIntegrityError):
            sc.open_sealed(sealed, self.key, "queue-json:outbound")

    def test_legacy_plaintext_is_identified_for_staged_migration(self):
        self.assertIsNone(sc.open_sealed(b'{"text":"legacy"}', self.key,
                                         "queue-json:requests"))

    def test_atomic_write_interruption_preserves_old_file_and_cleans_temp(self):
        with tempfile.TemporaryDirectory() as td:
            path = pathlib.Path(td) / "record.bin"
            path.write_bytes(b"old-complete-value")
            with mock.patch.object(sc.os, "replace",
                                   side_effect=OSError("simulated power loss")):
                with self.assertRaises(OSError):
                    sc.atomic_replace_bytes(path, b"new-value")
            self.assertEqual(path.read_bytes(), b"old-complete-value")
            self.assertEqual(list(pathlib.Path(td).glob("*.tmp")), [])


    def test_encrypted_file_sidecar_round_trip_and_tamper_rejection(self):
        with tempfile.TemporaryDirectory() as td:
            source = pathlib.Path(td) / "media.bin"
            sealed = pathlib.Path(td) / "media.bin.enc"
            restored = pathlib.Path(td) / "restored.bin"
            source.write_bytes(b"telegram media payload")
            sc.seal_file(source, sealed, self.key, "queue-media")
            self.assertTrue(sc.is_envelope(sealed.read_bytes()))
            self.assertNotIn(b"telegram media payload", sealed.read_bytes())
            sc.open_file(sealed, restored, self.key, "queue-media")
            self.assertEqual(restored.read_bytes(), source.read_bytes())
            damaged = bytearray(sealed.read_bytes())
            damaged[-1] ^= 0x80
            sealed.write_bytes(damaged)
            with self.assertRaises(sc.StorageIntegrityError):
                sc.open_file(sealed, restored, self.key, "queue-media")

    def test_file_key_rotation_requires_old_key_and_preserves_payload(self):
        with tempfile.TemporaryDirectory() as td:
            source = pathlib.Path(td) / "media.enc"
            rotated = pathlib.Path(td) / "media.rotated.enc"
            restored = pathlib.Path(td) / "restored.bin"
            source.write_bytes(sc.seal(b"private media", self.key, "queue-media"))
            sc.rotate_file(source, rotated, self.key, self.other_key, "queue-media")
            with self.assertRaises(sc.StorageKeyMismatch):
                sc.open_file(rotated, restored, self.key, "queue-media")
            sc.open_file(rotated, restored, self.other_key, "queue-media")
            self.assertEqual(restored.read_bytes(), b"private media")

    def test_legacy_plaintext_file_can_be_migrated_without_changing_reader_path(self):
        with tempfile.TemporaryDirectory() as td:
            reader_path = pathlib.Path(td) / "media.jpg"
            encrypted_path = pathlib.Path(td) / "media.jpg.enc"
            reader_path.write_bytes(b"legacy-image")
            sc.seal_file(reader_path, encrypted_path, self.key, "queue-media")
            reader_path.unlink()
            sc.open_file(encrypted_path, reader_path, self.key, "queue-media")
            self.assertEqual(reader_path.read_bytes(), b"legacy-image")

    def test_missing_and_malformed_key_fail_closed(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(sc.KEY_ENV, None)
            with self.assertRaises(sc.StorageKeyMissing):
                sc.load_key()
        with self.assertRaises(sc.StorageKeyMissing):
            sc.load_key("not-base64")
        with self.assertRaises(sc.StorageKeyMissing):
            sc.load_key(base64.b64encode(b"short").decode("ascii"))


if __name__ == "__main__":
    unittest.main()
