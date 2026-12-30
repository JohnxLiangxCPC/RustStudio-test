import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import portable


class Portable(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.output = self.root / "試用版 Lite.zip"
        self.files = {f: f.encode() for f in portable.FILES}

    def test_exact_contents_and_readback(self):
        result = portable.publish(self.output, self.files)
        self.assertEqual(result["zip_bytes"], self.output.stat().st_size)
        with ZipFile(self.output) as bundled:
            self.assertEqual(bundled.namelist(), list(portable.FILES))
            self.assertEqual({k: bundled.read(k) for k in bundled.namelist()}, self.files)

    def test_invalid_payloads(self):
        for files in ({}, self.files | {"CARGO-NOTICES.txt": b""}, self.files | {"../x": b"x"}):
            with self.assertRaises(ValueError):
                portable.publish(self.output, files)
        with self.assertRaises(ValueError):
            portable.publish(self.output.with_suffix(".exe"), self.files)
        self.assertFalse(list(self.root.iterdir()))

    def test_bad_readback_never_publishes(self):
        with patch.object(ZipFile, "read", return_value=b"changed"), self.assertRaises(ValueError):
            portable.publish(self.output, self.files)
        self.assertFalse(list(self.root.iterdir()))

    def test_existing_destination_survives(self):
        self.output.write_bytes(b"original")
        with self.assertRaises(FileExistsError):
            portable.publish(self.output, self.files)
        self.assertEqual(self.output.read_bytes(), b"original")
