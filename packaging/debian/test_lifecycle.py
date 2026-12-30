"""Check the isolated Debian upgrade verifier without touching the host database."""

import hashlib
import io
import os
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import lifecycle as trial


class Lifecycle(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.payload = trial.OLD | trial.CONFLICT
        for path, data in (self.payload | trial.USER).items():
            dest = self.root / path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            dest.chmod(0o755 if path == trial.EXE else 0o644)

    def test_fixture_has_no_scripts_and_preserves_modes_under_a_private_umask(self):
        previous = os.umask(0o077)
        try:
            archive = trial.fixture(self.root, trial.NAME, "0~fixture", trial.OLD)
        finally:
            os.umask(previous)
        for part, expected in [("--ctrl-tarfile", {"control": 0o644}),
                               ("--fsys-tarfile", {path: 0o755 if path == trial.EXE else 0o644
                                                   for path in trial.OLD})]:
            data = subprocess.check_output(["dpkg-deb", part, archive])
            with tarfile.open(fileobj=io.BytesIO(data)) as tree:
                self.assertEqual({m.name.removeprefix("./"): m.mode for m in tree if not m.isdir()}, expected)

    def test_rollback_checks_modes_bytes_and_user_data(self):
        trial.validate(self.root, self.payload)
        for path, original in (self.payload | trial.USER).items():
            with self.subTest(path=path):
                target = self.root / path
                target.write_bytes(b"!" + original[1:])
                with self.assertRaisesRegex(ValueError, "changed or missing"):
                    trial.validate(self.root, self.payload)
                target.write_bytes(original)
        (self.root / trial.EXE).chmod(0o644)
        with self.assertRaisesRegex(ValueError, "mode"):
            trial.validate(self.root, self.payload)

    def test_measures_only_installed_files_including_exact_allocation(self):
        db = self.root / "var/lib/dpkg/status"
        db.parent.mkdir(parents=True)
        db.write_bytes(b"package database")
        report = trial.validate(self.root, self.payload)
        self.assertEqual(report["files"].keys(), self.payload.keys())
        self.assertEqual(report["file_bytes"], sum(map(len, self.payload.values())))
        allocated = 0
        for path, data in self.payload.items():
            size = (self.root / path).stat().st_blocks * 512
            self.assertEqual(report["files"][path], dict(
                logical=len(data), allocated=size, sha256=hashlib.sha256(data).hexdigest()))
            allocated += size
        self.assertEqual(report["allocated_bytes"], allocated)

    def test_debian_rounds_each_file_and_counts_shared_directories_once(self):
        report = {"files": {trial.EXE: {"logical": 1024}, trial.FONT: {"logical": 1025},
                            trial.CARGO: {"logical": 1}, trial.ENTRY: {"logical": 0}}}
        # Six directories and four KiB of files.
        trial.check_installed_size(report, 10)
        for wrong in (9, 11):
            with self.assertRaisesRegex(ValueError, "Installed-Size"):
                trial.check_installed_size(report, wrong)

    def test_link_to_unrelated_file_cannot_inflate_allocation(self):
        (self.root / "copy").hardlink_to(self.root / trial.EXE)
        with self.assertRaisesRegex(ValueError, "hard link"):
            trial.validate(self.root, self.payload)

    def test_no_backup_artifacts_or_substituted_symlinks(self):
        target = self.root / trial.EXE
        backup = target.with_suffix(".dpkg-old")
        backup.write_bytes(target.read_bytes())
        with self.assertRaisesRegex(ValueError, "leftover"):
            trial.validate(self.root, self.payload)
        saved = self.root / "saved"
        backup.rename(saved)
        target.unlink()
        target.symlink_to(saved)
        with self.assertRaisesRegex(ValueError, "changed or missing"):
            trial.validate(self.root, self.payload)

    def test_purge_requires_files_gone_and_user_data_intact(self):
        with self.assertRaisesRegex(ValueError, "unexpected"):
            trial.validate(self.root, {})
        for path in self.payload:
            (self.root / path).unlink()
        self.assertEqual(trial.validate(self.root, {}), dict(files={}, file_bytes=0, allocated_bytes=0))
        (self.root / next(iter(trial.USER))).unlink()
        with self.assertRaisesRegex(ValueError, "missing data"):
            trial.validate(self.root, {})

    @patch("lifecycle.build.cargo_notices", return_value=b"notices")
    @patch("lifecycle.build.package")
    @patch("lifecycle.fixture")
    def test_dpkg_has_a_private_root_and_log_and_stops_on_first_error(self, fixture, package, notices):
        fixture.return_value = self.root / "unused.deb"
        response = subprocess.CompletedProcess([], 1, "", "unavailable")
        with patch("lifecycle.subprocess.run", return_value=response) as run:
            with self.assertRaisesRegex(ValueError, "unavailable"):
                trial.exercise(self.root / trial.EXE, "1.0.0", 1234567890)
        run.assert_called_once()
        cmd = run.call_args.args[0]
        self.assertEqual(cmd[0], "dpkg")
        root, = [Path(arg[7:]) for arg in cmd if str(arg).startswith("--root=")]
        self.assertTrue(root.is_absolute())
        self.assertEqual(root.name, "root")
        self.assertIn(f"--log={root.parent}/dpkg.log", cmd)
        self.assertIn("--force-not-root", cmd)
        self.assertIn("--no-triggers", cmd)
        self.assertIn("--path-include=/usr/share/doc/ruststudio-lite/*", cmd)
        self.assertNotIn("--force-depends", cmd)
        self.assertNotIn("DPKG_ADMINDIR", run.call_args.kwargs["env"])
        self.assertFalse(root.exists())
