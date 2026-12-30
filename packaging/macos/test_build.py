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
            binary = build.stage(app, source, info, b"cargo")
            self.assertEqual(binary, app / "Contents/MacOS" / info["CFBundleExecutable"])
            self.assertEqual(plistlib.loads((app / "Contents/Info.plist").read_bytes()), info)
            notice = app / "Contents/Resources/FONT-NOTICES.txt"
            self.assertEqual(notice.read_bytes(), build.NOTICES.read_bytes())
            self.assertEqual(notice.stat().st_mode & 0o777, 0o644)
            cargo = notice.with_name(build.CARGO)
            self.assertEqual(cargo.read_bytes(), b"cargo")
            self.assertEqual(cargo.stat().st_mode & 0o777, 0o644)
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

    @mock.patch.object(build, "cargo_notices", return_value=b"cargo")
    @mock.patch.object(inspect_binary, "verify")
    def test_signing_failure_leaves_no_package(self, verify, notices):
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
        self.assertEqual(inspect_binary.check_target(report, "14.0"), "15.5")
        inspect_binary.check_target(report.replace("14.0", "14.0.0"), "14.0")
        for bad in ("", report.replace("MACOS", "IOS"), report.replace("14.0", "14.1"),
                    report.replace("sdk", "tool"), report.replace("15.5", "unknown"),
                    report + "\n   sdk 15.4", report.replace("minos", "Load command 9\n   minos"),
                    report.replace("LC_BUILD_VERSION", "LC_VERSION_MIN_MACOSX")):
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

        versions = inspect_binary.check_dependencies(report(paths))
        self.assertEqual(list(versions), sorted(paths))
        self.assertEqual(versions[paths[0]], dict(compatibility="1.0.0", current="2.0.0"))
        weak = report(paths).replace("2.0.0)", "12.3.4, weak)")
        self.assertEqual(inspect_binary.check_dependencies(weak)[paths[1]]["current"], "12.3.4")
        for bad in (report(paths + [paths[1]]), report(paths).replace("current version 2.0.0", "unknown"),
                    report(paths).replace("1.0.0", "1..0")):
            with self.assertRaises(ValueError):
                inspect_binary.check_dependencies(bad)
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
            binary = build.stage(app, source, build.metadata("0.1.0"), b"cargo")
            signature = app / "Contents/_CodeSignature/CodeResources"
            signature.parent.mkdir()
            signature.write_bytes(b"test signature")
            archive = root / "Lite.zip"
            notice = app / "Contents/Resources/FONT-NOTICES.txt"
            cargo = notice.with_name(build.CARGO)
            for case in ("valid", "extra", "missing", "link", "mode", "changed", "omit_cargo",
                         "edit_cargo", "omit_notice", "edit_notice"):
                cargo.write_bytes(b"!argo" if case == "edit_cargo" else b"cargo")
                if case == "edit_notice":
                    # Corruption before signing must not become the expected ZIP payload.
                    notice.write_bytes(b"!" + notice.read_bytes()[1:])
                with zipfile.ZipFile(archive, "w") as bundle:
                    for item in [app, *app.rglob("*")]:
                        if ((item == signature and case == "missing") or (item == notice and case == "omit_notice")
                                or (item == cargo and case == "omit_cargo")):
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
                    build.verify_archive(archive, app, b"cargo")
                else:
                    with self.assertRaises(ValueError, msg=case):
                        build.verify_archive(archive, app, b"cargo")

    @mock.patch.object(build, "cargo_notices", side_effect=ValueError("stale evidence"))
    def test_reject_unverified_notices(self, notices):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaisesRegex(ValueError, "stale evidence"):
                build.package(root / "desktop", "1.0.0", root / "out.zip")
            self.assertEqual(list(root.iterdir()), [])

    @mock.patch.object(build, "cargo_notices", return_value=b"cargo")
    @mock.patch.object(inspect_binary, "verify")
    @mock.patch.object(subprocess, "check_output")
    def test_publication_requires_unchanged_linkage_and_unused_path(self, version, verify, notices):
        import shutil
        import zipfile

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "desktop"
            source.write_bytes(b"program")
            output = root / "test.zip"
            competing_writer = True
            corrupt_notice = False
            versions = {"/usr/lib/libSystem.B.dylib": dict(current="1336.0.0", compatibility="1.0.0")}
            linkage = dict(deployment="14.0", sdk="15.5", linked_versions=versions)
            verify.return_value = linkage
            good = b"RustStudio Lite 1.0.0 (macos aarch64) recording=enabled\n"
            version.return_value = good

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
                    if corrupt_notice:
                        (dest / build.APP / "Contents/Resources" / build.CARGO).write_bytes(b"!argo")
                elif "--verify" in command and competing_writer:
                    output.write_bytes(b"keep this file")

            with mock.patch.object(subprocess, "run", side_effect=tools):
                with self.assertRaises(FileExistsError):
                    build.package(source, "1.0.0", output)
            self.assertEqual(verify.call_count, 2)
            self.assertEqual(output.read_bytes(), b"keep this file")
            self.assertEqual(set(root.iterdir()), {source, output})

            competing_writer = False
            output = root / "new.zip"
            with mock.patch.object(subprocess, "run", side_effect=tools):
                for change in (dict(sdk="14.2"), dict(linked_versions={})):
                    verify.side_effect = [linkage, dict(linkage, **change)]
                    with self.assertRaisesRegex(ValueError, "Mach-O"):
                        build.package(source, "1.0.0", output)
                    self.assertFalse(output.exists())
                verify.side_effect = None
                corrupt_notice = True
                with self.assertRaisesRegex(ValueError, "after ZIP extraction"):
                    build.package(source, "1.0.0", output)
                self.assertFalse(output.exists())
                corrupt_notice = False
                for report in (good.replace(b"enabled", b"disabled"), good.replace(b"1.0.0", b"1.0.1"),
                               good.replace(b"aarch64", b"x86_64"), good.replace(b"macos", b"linux")):
                    version.return_value = report
                    with self.assertRaisesRegex(ValueError, "recording=enabled"):
                        build.package(source, "1.0.0", output)
                    self.assertFalse(output.exists())
                version.side_effect = subprocess.TimeoutExpired("RustStudio", 10)
                with self.assertRaises(subprocess.TimeoutExpired):
                    build.package(source, "1.0.0", output)
                self.assertFalse(output.exists())
                version.side_effect = None
                version.return_value = good
                result = build.package(source, "1.0.0", output)
                command, = version.call_args.args
                self.assertEqual(command[0].parts[-5:], ("unpacked", build.APP, "Contents", "MacOS", build.EXECUTABLE))
                self.assertEqual(command[1:], ["--version"])
                self.assertEqual(version.call_args.kwargs, {"timeout": 10, "env": None})
                self.assertEqual(result["sdk"], "15.5")
                self.assertEqual(result["linked_versions"], versions)
                self.assertEqual(result["dependencies"], list(versions))
