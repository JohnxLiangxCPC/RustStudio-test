import os
from pathlib import Path
import plistlib
import subprocess
import struct
import tempfile
import unittest
from unittest import mock

import build
import inspect_binary


class MacBundleTests(unittest.TestCase):
    def test_bundle_has_lite_identity_permissions_and_versions(self):
        info = build.metadata("0.1.0")
        self.assertEqual(info["CFBundleIdentifier"], "io.github.JohnxLiangxCPC.RustStudio.lite")
        self.assertEqual(info["CFBundlePackageType"], "APPL")
        self.assertEqual(info["CFBundleVersion"], info["CFBundleShortVersionString"])
        self.assertEqual(info["LSMinimumSystemVersion"], "14.0")
        self.assertIn("preview", info["NSMicrophoneUsageDescription"])
        self.assertIn("MP4", info["NSMicrophoneUsageDescription"])
        for invalid in ("", "0.1", "0.1.1-beta", "00.1.0", "1.2.0+dev", "../1.2.3"):
            with self.assertRaises(ValueError):
                build.metadata(invalid)

    def test_staging_uses_an_independent_executable_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "desktop"
            source.write_bytes(b"original")
            source.chmod(0o600)
            app = root / build.APP
            info = build.metadata("1.0.0")
            binary = build.stage(app, source, info)
            self.assertEqual(binary, app / "Contents/MacOS" / info["CFBundleExecutable"])
            self.assertEqual(plistlib.loads((app / "Contents/Info.plist").read_bytes()), info)
            notice = app / "Contents/Resources/FONT-NOTICES.txt"
            self.assertEqual(notice.read_bytes(), build.NOTICES.read_bytes())
            self.assertEqual(notice.stat().st_mode & 0o777, 0o644)
            self.assertTrue(os.access(binary, os.X_OK))
            self.assertEqual(binary.read_bytes(), b"original")
            binary.write_bytes(b"changed")
            self.assertEqual(source.read_bytes(), b"original")
            self.assertEqual(source.stat().st_mode & 0o777, 0o600)

    def test_existing_file_dangling_link_and_wrong_extension(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            existing = root / "result.zip"
            existing.write_bytes(b"keep")
            link = root / "link.zip"
            link.symlink_to(root / "missing")
            for output in [existing, link]:
                with self.assertRaises(FileExistsError):
                    build.check_destination(output)
            with self.assertRaises(ValueError):
                build.check_destination(root / "out.app")
            self.assertEqual(existing.read_bytes(), b"keep")
            self.assertTrue(link.is_symlink())

    @mock.patch.object(inspect_binary, "verify", return_value=[])
    def test_signing_failure_leaves_no_package(self, verify):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "desktop"
            source.write_bytes(b"program")
            with mock.patch.object(subprocess, "run", side_effect=[
                None, subprocess.CalledProcessError(1, "codesign")
            ]) as run:
                with self.assertRaises(subprocess.CalledProcessError):
                    build.package(source, "1.0.0", root / "out.zip")
            verify.assert_called_once()
            self.assertEqual(run.call_args.args[0][0], "/usr/bin/codesign")
            self.assertEqual(list(root.iterdir()), [source])


class BinaryTests(unittest.TestCase):
    def test_reject_fat_intel_library_and_truncation(self):
        header = struct.pack("<8I", 0xFEEDFACF, 0x0100000C, 0, 2, 1, 64, 0, 0)
        inspect_binary.check_header(header)
        for offset, value in ((0, 0xCAFEBABE), (4, 0x01000007), (12, 6)):
            wrong = bytearray(header)
            struct.pack_into("<I", wrong, offset, value)
            with self.assertRaises(ValueError):
                inspect_binary.check_header(wrong)
        with self.assertRaises(ValueError):
            inspect_binary.check_header(header[:31])

    def test_target_checks_platform_and_exact_deployment_minimum(self):
        report = "Load command 8\n    cmd LC_BUILD_VERSION\n   platform MACOS\n   minos 14.0\n   sdk 15.5"
        inspect_binary.check_target(report, "14.0")
        inspect_binary.check_target(report.replace("14.0", "14.0.0"), "14.0")
        for bad in ("", report.replace("MACOS", "IOS"), report.replace("14.0", "14.1")):
            with self.assertRaises(ValueError):
                inspect_binary.check_target(bad, "14.0")

    def test_expected_apple_frameworks_and_no_external_runtime(self):
        names = ["AppKit", "ScreenCaptureKit", "VideoToolbox", "AudioToolbox"]
        paths = [f"/System/Library/Frameworks/{n}.framework/Versions/A/{n}" for n in names]
        paths.append("/usr/lib/libSystem.B.dylib")

        def report(libraries):
            return "RustStudio Lite.app/Contents/MacOS/RustStudio:\n" + "".join(
                f"\t{path} (compatibility version 1.0.0, current version 2.0.0)\n"
                for path in libraries)

        self.assertEqual(inspect_binary.check_dependencies(report(paths)), sorted(paths))
        for bad in ("@rpath/helper", "/opt/homebrew/lib/a", "/usr/lib/../local/lib/a", "unknown"):
            with self.assertRaises(ValueError):
                inspect_binary.check_dependencies(report(paths + [bad]))
        for missing in range(4):
            with self.assertRaises(ValueError):
                inspect_binary.check_dependencies(report(paths[:missing] + paths[missing + 1:]))


class ArchiveTests(unittest.TestCase):
    def test_zip_layout_modes_signature_and_exact_payload(self):
        import stat
        import zipfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "desktop"
            source.write_bytes(b"binary")
            app = root / build.APP
            binary = build.stage(app, source, build.metadata("0.1.0"))
            signature = app / "Contents/_CodeSignature/CodeResources"
            signature.parent.mkdir()
            signature.write_bytes(b"test signature")
            archive = root / "Lite.zip"
            notice = app / "Contents/Resources/FONT-NOTICES.txt"
            for case in ("valid", "extra", "missing", "link", "mode", "changed", "omit_notice", "edit_notice"):
                if case == "edit_notice":
                    # Corruption before signing must not become the expected ZIP payload.
                    notice.write_bytes(b"!" + notice.read_bytes()[1:])
                with zipfile.ZipFile(archive, "w") as bundle:
                    for item in [app, *app.rglob("*")]:
                        if (item == signature and case == "missing") or (item == notice and case == "omit_notice"):
                            continue
                        name = item.relative_to(root).as_posix()
                        if item == binary and case in ("link", "mode", "changed"):
                            entry = zipfile.ZipInfo(name)
                            entry.external_attr = {
                                "link": stat.S_IFLNK | 0o755,
                                "mode": stat.S_IFREG | 0o644,
                                "changed": stat.S_IFREG | 0o755,
                            }[case] << 16
                            bundle.writestr(entry, b"edited" if case == "changed" else b"binary")
                        else:
                            bundle.write(item, name)
                    if case == "extra":
                        bundle.writestr("../outside", b"extra")
                if case == "valid":
                    build.verify_archive(archive, app)
                else:
                    with self.assertRaises(ValueError, msg=case):
                        build.verify_archive(archive, app)

    @mock.patch.object(inspect_binary, "verify", return_value=[])
    def test_late_destination_survives_verified_extraction(self, verify):
        import shutil
        import zipfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "desktop"
            source.write_bytes(b"program")
            output = root / "test.zip"

            def tools(command, *, check):
                self.assertTrue(check)
                if "--sign" in command:
                    marker = command[-1] / "Contents/_CodeSignature/CodeResources"
                    marker.parent.mkdir()
                    marker.write_bytes(b"simulated")
                elif "-c" in command:
                    app, archive = command[-2:]
                    with zipfile.ZipFile(archive, "w") as bundle:
                        for item in app.rglob("*"):
                            bundle.write(item, item.relative_to(app.parent))
                elif "-x" in command and command[0].endswith("ditto"):
                    archive, dest = command[-2:]
                    shutil.copytree(archive.parent / build.APP, dest / build.APP)
                elif "--verify" in command:
                    output.write_bytes(b"keep this file")

            with mock.patch.object(subprocess, "run", side_effect=tools):
                with self.assertRaises(FileExistsError):
                    build.package(source, "1.0.0", output)
            self.assertEqual(verify.call_count, 2)
            self.assertEqual(output.read_bytes(), b"keep this file")
            self.assertEqual(set(root.iterdir()), {source, output})
