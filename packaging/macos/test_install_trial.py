"""Exercise isolated app replacement checks with synthetic bundle files."""

import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import build
import install_trial as trial


class Installation(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.archive = self.root / "trial.zip"
        self.archive.write_bytes(b"archive")
        self.origin = self.root / build.APP
        program = self.root / "desktop"
        program.write_bytes(b"program")
        build.stage(self.origin, program, build.metadata("0.1.0"), b"notice")
        signature = self.origin / build.SIGNATURE
        signature.parent.mkdir()
        signature.write_bytes(b"signed")
        self.expected = dict(version="0.1.0", sha256=hashlib.sha256(b"archive").hexdigest(),
                             **build.measure_app(self.origin))
        self.home = self.root / "試用帳戶"
        self.app = self.home / "Applications" / build.APP
        self.run = self.enterContext(patch.object(subprocess, "run", side_effect=self.tools))
        self.launch = self.enterContext(patch.object(subprocess, "check_output",
                                                    return_value=b"RustStudio Lite 0.1.0 (macos aarch64) recording=enabled\n"))
        self.diagnostic = b"file modified: " + os.fsencode(self.app / build.RUST) + b"\n"
        self.rejection = subprocess.CompletedProcess([], 1, stdout=self.diagnostic,
                                                    stderr=b"a sealed resource is missing or invalid\n")

    def tools(self, args, **kwargs):
        if args[0] == "/usr/bin/ditto":
            self.assertEqual(args[1:-1], ["-x", "-k", self.archive])
            shutil.copytree(self.origin, args[-1] / build.APP)
        else:
            self.assertEqual(args[:-1], ["/usr/bin/codesign", "--verify", "--strict", "--verbose=4"])
            if (args[-1] / build.RUST).read_bytes() != b"notice":
                return self.rejection
        return subprocess.CompletedProcess(args, 0, stderr=b"")

    def test_verified_restore_and_removal(self):
        result = trial.exercise(self.root, self.archive, self.expected)
        self.assertTrue(result["modified_notice_rejected"])
        self.assertTrue(result["removed"])
        self.assertTrue(result["user_files_preserved"])
        self.assertFalse(self.app.exists())
        self.assertEqual(result["installed"], result["restored"])
        self.assertEqual(self.launch.call_count, 2)
        for call in self.launch.call_args_list:
            self.assertEqual(call.args[0], [self.app / build.PROGRAM, "--version"])
            self.assertEqual(call.kwargs["env"]["HOME"], str(self.home))

    def test_unexpected_signature_success_still_restores_backup(self):
        self.rejection = subprocess.CompletedProcess([], 0, stdout=b"", stderr=b"")
        with self.assertRaisesRegex(ValueError, "codesign rejection"):
            trial.exercise(self.root, self.archive, self.expected)
        self.assertEqual((self.app / build.RUST).read_bytes(), b"notice")
        self.assertEqual(self.launch.call_count, 1)

    def test_unrelated_verifier_failure_is_not_a_detected_modification(self):
        self.rejection = subprocess.CompletedProcess([], 1, stdout=b"", stderr=b"unavailable")
        with self.assertRaisesRegex(ValueError, "codesign rejection"):
            trial.exercise(self.root, self.archive, self.expected)
        self.assertEqual((self.app / build.RUST).read_bytes(), b"notice")

    def test_require_exactly_one_matching_resource_on_either_channel(self):
        shutil.copytree(self.origin, self.app)
        trial.verify_rejection(self.app, self.rejection)
        trial.verify_rejection(self.app, subprocess.CompletedProcess([], 1, b"", self.diagnostic))
        wrong = b"file modified: " + os.fsencode(self.app / build.FONT) + b"\n"
        other = b"file modified: " + os.fsencode(self.origin / build.RUST) + b"\n"
        for status, output in ((1, wrong), (1, self.diagnostic + wrong), (1, other),
                               (1, b"file modified: CARGO-NOTICES.txt"), (2, self.diagnostic)):
            with self.subTest(status=status, output=output), self.assertRaisesRegex(ValueError, "codesign"):
                trial.verify_rejection(self.app, subprocess.CompletedProcess([], status, output, b""))

    def test_changed_extraction_stops_before_launch(self):
        (self.origin / build.PROGRAM).write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "differs from verified"):
            trial.exercise(self.root, self.archive, self.expected)
        self.launch.assert_not_called()

    def test_no_extraction_after_archive_change(self):
        self.archive.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "ZIP differs"):
            trial.exercise(self.root, self.archive, self.expected)
        self.run.assert_not_called()

    def test_existing_backup_and_dangling_link_are_not_replaced(self):
        destination = self.root / "backup"
        destination.mkdir()
        with self.assertRaises(FileExistsError):
            trial.move(self.origin, destination)
        destination.rmdir()
        destination.symlink_to("missing")
        with self.assertRaises(FileExistsError):
            trial.move(self.origin, destination)
        self.assertTrue(self.origin.is_dir())
        self.assertTrue(destination.is_symlink())

    def test_changed_user_data_interrupts_the_trial(self):
        def modify(*args, **kwargs):
            (self.home / "Movies/試錄.mp4").write_bytes(b"modified")
            return self.launch.return_value

        self.launch.side_effect = modify
        with self.assertRaisesRegex(ValueError, "user files"):
            trial.exercise(self.root, self.archive, self.expected)
        self.assertEqual(self.launch.call_count, 1)
