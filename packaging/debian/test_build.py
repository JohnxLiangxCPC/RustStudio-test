"""Run on Debian with dpkg-dev and desktop-file-utils. No installation."""

import io
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import build


class LitePackage(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.binary = self.root / "app"
        self.binary.write_bytes(b"mock payload")
        self.archive = self.root / "app.deb"
        self.cargo = self.enterContext(patch("build.cargo_notices", return_value=b"cargo notices"))

    def test_only_packaging_copy_is_stripped_and_already_stripped_inputs_work(self):
        source = b'#include <stdio.h>\nint main(void) { return puts("recording") < 0; }\n'
        subprocess.run(["cc", "-g", "-x", "c", "-", "-o", self.binary], input=source, check=True)
        original = self.binary.read_bytes()
        with build.payload(self.binary) as staged:
            self.assertNotEqual(staged, self.binary)
            self.assertLess(staged.stat().st_size, len(original))
            self.assertEqual(subprocess.check_output([staged]), b"recording\n")
            with build.payload(staged) as again:
                self.assertEqual(again.read_bytes(), staged.read_bytes())
        self.assertFalse(staged.exists())
        with build.payload(self.binary, keep_symbols=True) as unchanged:
            self.assertEqual(unchanged, self.binary)
        self.assertEqual(self.binary.read_bytes(), original)

    def test_modified_section_or_larger_binary_never_reaches_packager(self):
        for extra in (b"", b"x"):
            def strip(args, check):
                Path(args[3]).write_bytes(self.binary.read_bytes() + extra)
            with (patch("build.subprocess.run", side_effect=strip),
                  patch("build.section_hashes", side_effect=[{".text": "1"}, {".text": "2"}]),
                  self.assertRaisesRegex(ValueError, "required ELF section")):
                with build.payload(self.binary):
                    self.fail("unverified executable")

    @patch("build.dependencies", return_value="libc6")
    def test_cli_preserves_symbols_only_when_requested(self, _):
        source = (b'#include <stdio.h>\nint main(void) { puts("RustStudio Lite 0.1.0 '
                  b'(linux x86_64) recording=enabled"); return 0; }\n')
        subprocess.run(["cc", "-g", "-x", "c", "-", "-o", self.binary], input=source, check=True)
        original = self.binary.read_bytes()
        for option in ([], ["--keep-symbols"]):
            output = self.root / ("debug.deb" if option else "normal.deb")
            with (patch("sys.argv", ["build.py", str(output), *option]),
                  patch("build.build", return_value=(self.binary, "0.1.0")),
                  patch.dict("os.environ", {"SOURCE_DATE_EPOCH": "1234567890"})):
                build.main()
            raw = subprocess.check_output(["dpkg-deb", "--fsys-tarfile", output])
            with tarfile.open(fileobj=io.BytesIO(raw)) as tree:
                data = tree.extractfile("./usr/bin/ruststudio-lite").read()
            if option:
                self.assertEqual(data, original)
            else:
                self.assertLess(len(data), len(original))
        self.assertEqual(self.binary.read_bytes(), original)

    def test_reject_unverified_cargo_notices(self):
        self.cargo.side_effect = subprocess.CalledProcessError(1, "cargo_notices.py")
        with self.assertRaises(subprocess.CalledProcessError):
            build.package(self.binary, "0.1.0", self.archive, 1234567890)
        self.assertFalse(self.archive.exists())

    def test_preserve_destination_and_dangling_symlink(self):
        self.archive.write_bytes(b"existing")
        link = self.root / "link.deb"
        link.symlink_to("missing")
        for output in (self.archive, link):
            with self.assertRaises(FileExistsError):
                build.package(self.binary, "0.1.0", output, 1234567890)
        self.assertEqual(self.archive.read_bytes(), b"existing")
        self.assertTrue(link.is_symlink())

    @patch("build.subprocess.check_output", return_value="shlibs:Depends=libc6 (>= 2.35)\n")
    def test_reject_missing_recording_dependencies(self, _):
        with self.assertRaisesRegex(ValueError, "recording-enabled"):
            build.dependencies(self.root, self.binary)

    @patch("build.dependencies", return_value="libc6")
    def test_verify_archive_before_linking_destination(self, _):
        run = subprocess.run

        def corrupt(*args, **kwargs):
            command = args[0]
            if command[0] == "dpkg-deb" and "--build" in command:
                tree = command[-2]
                executable = tree / "usr/bin/ruststudio-lite"
                if fault == "payload":
                    executable.write_bytes(b"fake payload")
                elif fault == "notice":
                    notice = tree / "usr/share/doc/ruststudio-lite/FONT-NOTICES.txt"
                    notice.write_bytes(b"!" + notice.read_bytes()[1:])
                elif fault == "cargo":
                    notice = tree / "usr/share/doc/ruststudio-lite/CARGO-NOTICES.txt"
                    notice.write_bytes(b"!" + notice.read_bytes()[1:])
                elif fault == "copyright":
                    combined = tree / "usr/share/doc/ruststudio-lite/copyright"
                    combined.write_bytes(b"!" + combined.read_bytes()[1:])
                elif fault == "missing_cargo":
                    (tree / "usr/share/doc/ruststudio-lite/CARGO-NOTICES.txt").unlink()
                elif fault == "mode":
                    executable.chmod(0o644)
                elif fault == "script":
                    script = tree / "DEBIAN/postinst"
                    script.write_text("#!/bin/sh\nexit 0\n")
                    script.chmod(0o755)
                elif fault == "link":
                    (tree / "usr/bin/extra").symlink_to("ruststudio-lite")
                else:
                    (tree / "usr/share/applications/ruststudio-lite.desktop").unlink()
            return run(*args, **kwargs)

        for fault, expected in (("payload", "contents changed"), ("notice", "contents changed"),
                                ("cargo", "contents changed"), ("copyright", "contents changed"),
                                ("missing_cargo", "missing"),
                                ("mode", "invalid package file"),
                                ("link", "unexpected"), ("script", "unexpected"), ("missing", "missing")):
            with self.subTest(fault=fault), patch("build.subprocess.run", side_effect=corrupt):
                with self.assertRaisesRegex(ValueError, expected):
                    build.package(self.binary, "0.1.0", self.archive, 1234567890)
                self.assertFalse(self.archive.exists())
                self.assertEqual(self.binary.read_bytes(), b"mock payload")

    def test_reject_duplicate_and_non_root_entries(self):
        for owner, expected in ((0, "duplicate"), (1000, "ownership")):
            raw = io.BytesIO()
            with tarfile.open(fileobj=raw, mode="w") as archive:
                directory = tarfile.TarInfo(".")
                directory.type = tarfile.DIRTYPE
                directory.mode = 0o755
                directory.uid = owner
                archive.addfile(directory)
                archive.addfile(directory)
            with patch("build.subprocess.check_output", return_value=raw.getvalue()):
                with self.assertRaisesRegex(ValueError, expected):
                    build.verify_tree(self.archive, "--ctrl-tarfile", {"."}, {})

    @patch("build.dependencies", return_value="libc6")
    def test_check_recording_build_before_publication(self, _):
        good = "RustStudio Lite 0.1.0 (linux x86_64) recording=enabled"
        for report in (good.replace("enabled", "disabled"), good.replace("0.1.0", "0.1.1"),
                       good.replace("x86_64", "aarch64"), good.replace("linux", "macos")):
            with self.subTest(report=report):
                self.binary.write_text(f"#!/bin/sh\necho '{report}'\n")
                with self.assertRaisesRegex(ValueError, "recording=enabled"):
                    build.package(self.binary, "0.1.0", self.archive, 1234567890)
                self.assertFalse(self.archive.exists())
        self.binary.write_text("#!/bin/sh\nexit 1\n")
        with self.assertRaises(subprocess.CalledProcessError):
            build.package(self.binary, "0.1.0", self.archive, 1234567890)
        self.assertFalse(self.archive.exists())

    @patch("build.dependencies", return_value="libc6")
    def test_reproducible_payload_and_modes(self, _):
        self.binary.write_text(
            '#!/bin/sh\n[ "$1" = "--version" ] && [ "$#" = 1 ] || exit 1\n'
            "echo 'RustStudio Lite 0.1.0 (linux x86_64) recording=enabled'\n")
        second = self.root / "second.deb"
        for path in (self.archive, second):
            build.package(self.binary, "0.1.0", path, 1234567890)
        self.assertEqual(self.archive.read_bytes(), second.read_bytes())
        raw = subprocess.check_output(["dpkg-deb", "--fsys-tarfile", self.archive])
        with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
            files = {}
            for member in archive:
                self.assertEqual((member.uid, member.gid), (0, 0))
                if member.isdir():
                    self.assertEqual(member.mode, 0o755)
                else:
                    self.assertTrue(member.isfile())
                    files[member.name] = member.mode
            self.assertEqual(archive.extractfile("./usr/share/doc/ruststudio-lite/FONT-NOTICES.txt").read(),
                             build.NOTICES.read_bytes())
            self.assertEqual(archive.extractfile("./usr/share/doc/ruststudio-lite/CARGO-NOTICES.txt").read(),
                             self.cargo.return_value)
            combined = archive.extractfile("./usr/share/doc/ruststudio-lite/copyright").read()
            self.assertTrue(combined.endswith(build.NOTICES.read_bytes() + b"\n\n" + self.cargo.return_value))
            size = sum(1 if m.isdir() else (m.size + 1023) // 1024 for m in archive if m.name != ".")
            self.assertEqual(files, {
                "./usr/bin/ruststudio-lite": 0o755,
                "./usr/share/applications/ruststudio-lite.desktop": 0o644,
                "./usr/share/doc/ruststudio-lite/FONT-NOTICES.txt": 0o644,
                "./usr/share/doc/ruststudio-lite/CARGO-NOTICES.txt": 0o644,
                "./usr/share/doc/ruststudio-lite/copyright": 0o644,
            })
        control = subprocess.check_output(["dpkg-deb", "--ctrl-tarfile", self.archive])
        with tarfile.open(fileobj=io.BytesIO(control)) as archive:
            self.assertEqual([m.name for m in archive if not m.isdir()], ["./control"])
            self.assertIn(f"Installed-Size: {size}", archive.extractfile("./control").read().decode().splitlines())
