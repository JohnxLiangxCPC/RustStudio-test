import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from debian_installed import LITE, installed, measure, targets


def plan():
    return dict(package=LITE, version="0.1", archive_bytes=100, new_dependencies=1,
                dependency_download_bytes=42, cold_download_bytes=142,
                verified_downloads=dict(count=1, download_bytes=42),
                dependencies={"libfoo": dict(new=True, version="3", architecture="all", download_bytes=42),
                              "present": dict(new=False)})


class InstalledSize(unittest.TestCase):
    def test_distinct_inodes_and_symlink_length(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            app = root / "desktop"
            app.write_bytes(b"app")
            alias = root / "also"
            alias.hardlink_to(app)
            lib = root / "library"
            lib.write_bytes(b"abcde")
            link = root / "link"
            link.symlink_to("library")
            files = {LITE: [root, app, alias], "libfoo": [root, lib, link]}
            result = measure(plan(), lambda name, *_: list(map(str, files[name])))
            self.assertEqual(set(result["packages"]), set(files))
            self.assertEqual(result["packages"][LITE]["logical_bytes"], 3)
            allocated = sum(os.lstat(f).st_blocks * 512 for f in (app, lib, link))
            self.assertEqual(result["total"], dict(files=2, aliases=1, symlinks=1,
                                                   logical_bytes=15, allocated_bytes=allocated))
            files["libfoo"].append(alias)
            with self.assertRaisesRegex(ValueError, "shared file"):
                measure(plan(), lambda name, *_: list(map(str, files[name])))

    def test_require_verified_dependencies(self):
        for changed in (dict(archive_bytes=50), dict(verified_downloads=None), dict(new_dependencies=2),
                        dict(package="other"), dict(dependency_download_bytes=0)):
            with self.assertRaises(ValueError):
                targets(plan() | changed)
        with self.assertRaisesRegex(ValueError, "missing Lite"):
            measure(plan(), lambda *_: ["/"])
        for bad in ("relative", "/usr/../etc", "/dev/null"):
            with self.assertRaises(ValueError):
                measure(plan(), lambda *_: [bad])

    @patch("debian_installed.subprocess.check_output")
    def test_only_list_files_once_installed_state_matches(self, run):
        run.side_effect = ["libfoo 3 all installed\n", "/usr/lib/foo\n", "libfoo 3 all config-files\n",
                           "libfoo 4 all installed\n", "libfoo 3 amd64 installed\n"]
        self.assertEqual(installed("libfoo", "3", "all"), ["/usr/lib/foo"])
        for _ in range(3):
            with self.assertRaisesRegex(ValueError, "unexpected installed"):
                installed("libfoo", "3", "all")
        for name in ("--help", "*", "libfoo:amd64"):
            with self.assertRaises(ValueError):
                installed(name, "3", "all")
        self.assertEqual(run.call_count, 5)
