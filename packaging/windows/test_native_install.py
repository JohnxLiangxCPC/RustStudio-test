"""Check the Windows disposable installation verifier without invoking MSI."""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

import native_install as trial


class NativeInstall(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = self.work / trial.NAME
        self.shortcut = self.work / "Lite.lnk"
        self.settings = self.work / "lite.json"
        self.msi = self.work / "trial.msi"
        self.msi.write_bytes(b"not part of the installed size")
        self.cache = self.work / "cache.msi"
        self.product = "test product"
        self.lookup = self.enterContext(patch.object(trial.installed_size, "cached_package",
                                                    side_effect=lambda _: self.cache if self.cache.exists() else None))
        self.allocate = self.enterContext(patch.object(trial.installed_size, "allocation", return_value=4096))
        self.run = self.enterContext(patch.object(subprocess, "run"))
        self.registry = self.enterContext(patch.object(trial, "registry", return_value={}))
        self.enterContext(patch.dict(os.environ, SystemRoot=str(self.work / "Windows")))
        self.report = "RustStudio Lite 0.1.0 (windows x86_64) recording=enabled\n"
        for filename in trial.FILES:
            (self.work / filename).write_bytes(filename.encode())

    def install(self):
        self.cache.write_bytes(b"cache")
        self.folder.mkdir(parents=True)
        for filename in trial.FILES:
            (self.folder / filename).write_bytes((self.work / filename).read_bytes())
        self.shortcut.write_bytes(b"link")
        self.registry.return_value = dict(Version="0.1.0", Shortcut=1, FontNotices=1, CargoNotices=1)

    def exercise(self):
        return trial.transaction(self.msi, self.folder, self.shortcut, self.settings, "0.1.0", self.product)

    def test_wix_uses_same_file_and_component_identities_and_early_removal(self):
        root = ET.fromstring(trial.template())
        original = ET.parse(trial.HERE / "lite.wxs")
        for name in ("Product", "Component", "File", "RegistryValue", "Shortcut"):
            path = ".//{*}" + name
            self.assertEqual([e.attrib for e in root.findall(path)],
                             [e.attrib for e in original.findall(path)])
        self.assertIsNone(root.find(".//{*}InstallExecuteSequence"))
        self.assertEqual(root.find(".//{*}MajorUpgrade").get("Schedule"), "afterInstallInitialize")

    def test_shared_profile_directories_must_not_be_removed(self):
        for action in ("extra", "shared", "missing", "files"):
            with self.subTest(action=action):
                root = ET.fromstring(trial.template())
                product = root.find("{*}Product")
                removal = root.find(".//{*}RemoveFolder")
                if action == "extra":
                    ET.SubElement(root.find(".//{*}Directory"), "Directory", Id="Unexpected")
                elif action == "shared":
                    removal.set("Directory", "UserPrograms")
                elif action == "missing":
                    root.find(".//{*}Component[@Id='LiteDesktop']").remove(removal)
                else:
                    ET.SubElement(product, "RemoveFile", Name="*")
                with self.assertRaises(ValueError):
                    trial.check_directories(product)

    def test_no_install_over_existing_data(self):
        for path in (self.folder, self.settings, self.shortcut):
            with self.subTest(path=path):
                path.touch()
                with self.assertRaises(FileExistsError):
                    self.exercise()
                path.unlink()
        self.registry.return_value = {"Version": "0.1.0"}
        with self.assertRaises(FileExistsError):
            self.exercise()
        self.run.assert_not_called()

    def test_compare_registration_and_all_bytes_before_launch(self):
        self.install()
        for path in (self.folder / name for name in trial.FILES):
            original = path.read_bytes()
            path.write_bytes(b"!" + original[1:])
            with self.assertRaisesRegex(ValueError, "payload"):
                trial.verify_program(self.work, self.folder, self.shortcut, "0.1.0")
            path.write_bytes(original)
        self.registry.return_value["Version"] = "0.1.1"
        with self.assertRaisesRegex(ValueError, "registry"):
            trial.verify_program(self.work, self.folder, self.shortcut, "0.1.0")
        self.run.assert_not_called()

    def simulate(self, output, *, fault=None):
        def invoke(command, **kwargs):
            if command[1] == "/i":
                self.install()
            elif command[1] == "--version":
                if fault == "preferences":
                    self.settings.touch()
                return subprocess.CompletedProcess(command, 0, output, "")
            elif command[1] == "/x":
                self.cache.unlink()
                for filename in trial.FILES:
                    (self.folder / filename).unlink()
                if fault != "shortcut":
                    self.shortcut.unlink()
                if fault == "user data":
                    (self.folder / "使用者資料.txt").write_bytes(b"changed")
                if fault in ("remove empty", "remove parent", "sibling") and not any(self.folder.iterdir()):
                    self.folder.rmdir()
                    if fault == "remove parent" and not any(self.folder.parent.iterdir()):
                        self.folder.parent.rmdir()
                if fault == "sibling":
                    for other in self.folder.parent.glob("*/other.txt"):
                        other.write_bytes(b"changed")
                self.registry.return_value = {}
            else:
                self.fail("unexpected process")

        self.run.side_effect = invoke

    def test_version_mismatch_still_uninstalls(self):
        for output in (self.report.replace("enabled", "disabled"), self.report.replace("0.1", "0.2"),
                       self.report.replace("x86_64", "aarch64"), self.report * 2):
            with self.subTest(output=output):
                self.simulate(output)
                with self.assertRaisesRegex(ValueError, "recording build"):
                    self.exercise()
                self.assertEqual(self.run.call_args.args[0][1], "/x")
                self.folder.rmdir()

    def test_removal_rejects_user_file_changes(self):
        self.simulate(self.report, fault="user data")
        with self.assertRaisesRegex(ValueError, "user data"):
            self.exercise()

    def test_removal_rejects_leftover_shortcut(self):
        self.simulate(self.report, fault="shortcut")
        with self.assertRaisesRegex(ValueError, "managed"):
            self.exercise()

    def test_version_must_leave_preferences_absent(self):
        self.simulate(self.report, fault="preferences")
        with self.assertRaisesRegex(ValueError, "preferences"):
            self.exercise()
        self.assertEqual(self.run.call_args.args[0][1], "/x")

    def test_success_removes_the_fixture_and_returns_the_report(self):
        self.simulate(self.report)
        report, footprint = self.exercise()
        self.assertEqual(report, self.report.rstrip())
        self.assertEqual(set(footprint["files"]), {*trial.FILES, "shortcut", "cache"})
        self.assertEqual(footprint["total"]["logical"], sum(map(len, trial.FILES)) + len(b"linkcache"))
        self.assertEqual(footprint["total"]["allocated"], 5 * 4096)
        self.assertFalse(self.folder.exists())
        self.assertEqual([c.args[0][1] for c in self.run.call_args_list], ["/i", "--version", "/x"])

    def test_second_removal_must_remove_the_empty_lite_folder(self):
        self.simulate(self.report)
        args = self.msi, self.folder, self.shortcut, self.settings, "0.1.0", self.product
        with self.assertRaisesRegex(ValueError, "the empty Lite"):
            trial.transaction(*args, with_user_data=False)
        self.folder.rmdir()
        self.simulate(self.report, fault="remove empty")
        self.assertEqual(trial.transaction(*args, with_user_data=False)[0], self.report.rstrip())
        self.assertFalse(self.folder.exists())
        self.assertTrue(self.folder.parent.is_dir())

    def test_clean_parent_can_disappear_only_when_created_for_this_install(self):
        self.folder = self.work / "Programs" / trial.NAME
        self.simulate(self.report, fault="remove parent")
        args = self.msi, self.folder, self.shortcut, self.settings, "0.1.0", self.product
        summary = trial.cycles(*args)
        self.assertFalse(summary["parent_before"])
        self.assertFalse(summary["parent_after_first_removal"])
        self.assertTrue(summary["sibling_preserved"])
        self.assertEqual(len(summary["installed_bytes"]), 3)
        self.assertTrue(summary["cache_removed"])
        self.assertEqual(self.run.call_count, 9)
        self.assertEqual(list(self.folder.parent.iterdir()), [])
        with self.assertRaisesRegex(ValueError, "pre-existing Programs"):
            trial.transaction(*args, with_user_data=False)

    def test_reinstallation_rejects_modification_of_an_unrelated_program(self):
        self.folder = self.work / "Programs" / trial.NAME
        self.simulate(self.report, fault="sibling")
        with self.assertRaisesRegex(ValueError, "unrelated program"):
            trial.cycles(self.msi, self.folder, self.shortcut, self.settings, "0.1.0", self.product)

    def test_missing_cache_aborts_measurement_and_still_uninstalls(self):
        self.simulate(self.report)
        self.lookup.side_effect = [None, None]
        with self.assertRaisesRegex(ValueError, "Missing registered"):
            self.exercise()
        self.assertEqual(self.run.call_args.args[0][1], "/x")

    def test_existing_product_blocks_installation(self):
        self.cache.touch()
        with self.assertRaisesRegex(FileExistsError, "registered"):
            self.exercise()
        self.run.assert_not_called()

    def test_registration_and_file_must_both_disappear(self):
        self.lookup.side_effect = [self.cache, None]
        with self.assertRaisesRegex(ValueError, "registration remains"):
            trial.installed_size.check_removed(self.product, self.cache)
        self.cache.touch()
        with self.assertRaisesRegex(ValueError, "cache remains"):
            trial.installed_size.check_removed(self.product, self.cache)

    def test_do_not_charge_source_installer_or_shared_files(self):
        self.install()
        payload = {n: self.folder / n for n in trial.FILES}
        with self.assertRaisesRegex(ValueError, "Source installer"):
            trial.installed_size.measure(self.msi, payload, self.shortcut, self.msi)
        (self.work / "extra").hardlink_to(self.cache)
        with self.assertRaisesRegex(ValueError, "independent"):
            trial.installed_size.measure(self.msi, payload, self.shortcut, self.cache)

    def test_zero_allocation_does_not_hide_logical_size(self):
        self.install()
        payload = {n: self.folder / n for n in trial.FILES}
        self.allocate.side_effect = [2**33, 8192, 4096, 0, 0]
        result = trial.installed_size.measure(self.msi, payload, self.shortcut, self.cache)
        self.assertEqual(result["files"]["shortcut"], {"logical": 4, "allocated": 0})
        self.assertEqual(result["total"]["allocated"], 2**33 + 12288)

    def test_program_does_not_search_compiler_directories(self):
        self.install()
        self.run.return_value = subprocess.CompletedProcess([], 0, self.report, "")
        report = trial.verify_program(self.work, self.folder, self.shortcut, "0.1.0")
        self.assertEqual(report, self.report.rstrip())
        args, options = self.run.call_args
        self.assertEqual(args[0], [self.folder / trial.FILES[0], "--version"])
        system = self.work / "Windows"
        self.assertEqual(options["env"]["PATH"].split(os.pathsep), [str(system / "System32"), str(system)])
        self.assertEqual(options["cwd"], self.folder)
        self.assertTrue(options["check"])
        self.assertEqual(options["timeout"], 10)
