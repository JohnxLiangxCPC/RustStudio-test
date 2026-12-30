"""Measure the complete extracted app without counting directories or aliases."""
import hashlib
from pathlib import Path
import tempfile
import unittest

import build


class BundleSize(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        source = self.root / "desktop"
        source.write_bytes(b"release")
        self.app = self.root / build.APP
        self.binary = build.stage(self.app, source, build.metadata("0.1.0"), b"notices")
        self.signature = self.app / build.SIGNATURE
        self.signature.parent.mkdir()
        self.signature.write_bytes(b"signature")

    def test_count_only_payloads_and_read_actual_blocks(self):
        paths = [self.binary, self.signature, self.app / "Contents/Info.plist",
                 self.app / "Contents/Resources/FONT-NOTICES.txt",
                 self.app / "Contents/Resources/CARGO-NOTICES.txt"]
        sizes = build.measure_app(self.app)
        self.assertEqual(sizes["app_file_bytes"], sum(len(p.read_bytes()) for p in paths))
        self.assertEqual(sizes["app_allocated_bytes"], sum(p.stat().st_blocks * 512 for p in paths))
        self.assertEqual(len(sizes["app_files"]), len(paths))
        for path in paths:
            row = sizes["app_files"][path.relative_to(self.app).as_posix()]
            self.assertEqual(row, dict(logical=path.stat().st_size, allocated=path.stat().st_blocks * 512,
                                       sha256=hashlib.sha256(path.read_bytes()).hexdigest()))

    def test_reject_unlisted_file_or_empty_directory(self):
        extra = self.app / "Contents/Resources/extra"
        extra.touch()
        with self.assertRaisesRegex(ValueError, "Unexpected bundle"):
            build.measure_app(self.app)
        extra.unlink()
        extra.mkdir()
        with self.assertRaisesRegex(ValueError, "Unexpected bundle"):
            build.measure_app(self.app)

    def test_no_missing_or_empty_signature(self):
        self.signature.write_bytes(b"")
        with self.assertRaisesRegex(ValueError, "Unexpected bundle"):
            build.measure_app(self.app)
        self.signature.unlink()
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            build.measure_app(self.app)

    def test_reject_program_link_or_shared_storage(self):
        alias = self.root / "alias"
        alias.hardlink_to(self.binary)
        with self.assertRaisesRegex(ValueError, "Unexpected bundle"):
            build.measure_app(self.app)
        self.binary.unlink()
        self.binary.symlink_to(alias)
        with self.assertRaisesRegex(ValueError, "Unexpected bundle"):
            build.measure_app(self.app)

    def test_do_not_descend_into_linked_resources(self):
        resources = self.app / "Contents/Resources"
        moved = resources.rename(self.root / "moved")
        resources.symlink_to(moved, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "Unexpected bundle"):
            build.measure_app(self.app)

    def test_refuse_wrong_executable_bits(self):
        self.binary.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "mode"):
            build.measure_app(self.app)
        self.binary.chmod(0o755)
        self.signature.chmod(0o755)
        with self.assertRaisesRegex(ValueError, "mode"):
            build.measure_app(self.app)
