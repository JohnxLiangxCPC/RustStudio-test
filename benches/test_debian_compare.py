import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from debian_compare import compare, DOWNLOAD_LIMIT, LITE


def sample(archive=100, name="libfoo"):
    sha = "a" * 64
    baseline = dict(debian="13", packages={"shell": "9"}, indexes={"main": sha},
                    package_list_sha256=sha, count=100)
    dep = dict(new=True, version="1", architecture="amd64", sha256=sha, download_bytes=20)
    files = dict(logical_bytes=12, allocated_bytes=4096)
    return dict(baseline=baseline, package=LITE, version="0.1", archive_bytes=archive,
                archive_sha256=sha, dependencies={name: dep, "old": dict(new=False)},
                new_dependencies=1, dependency_download_bytes=20, cold_download_bytes=archive + 20,
                verified_downloads=dict(count=1, download_bytes=20),
                download_limit_exclusive_bytes=DOWNLOAD_LIMIT, within_download_limit=archive + 20 < DOWNLOAD_LIMIT,
                installed=dict(packages={LITE: files.copy(), name: files.copy()},
                               total=dict(logical_bytes=24, allocated_bytes=8192)))


class Compare(unittest.TestCase):
    def test_replaced_dependency(self):
        other = sample(98, "libbar")
        other["installed"]["packages"][LITE]["logical_bytes"] += 1
        other["installed"]["total"]["logical_bytes"] += 1
        result = compare(sample(), other)
        self.assertEqual(result["added_downloads"], {"libbar": 20})
        self.assertEqual(result["removed_downloads"], {"libfoo": 20})
        self.assertEqual(result["delta"], dict(archive=-2, dependencies=0, download=-2,
                                               logical_bytes=1, allocated_bytes=0))

    def test_baseline(self):
        for item in ("indexes", "packages", "package_list_sha256", "count", "debian"):
            after = sample()
            after["baseline"][item] = None
            with self.assertRaises(ValueError):
                compare(sample(), after)
        for item in ("indexes", "packages"):
            row = sample()
            row["baseline"][item] = {}
            with self.assertRaises(ValueError):
                compare(row, row)

    def test_shared_dependency(self):
        for key, value in (("version", "2"), ("architecture", "all"), ("sha256", "f" * 64)):
            after = sample()
            after["dependencies"]["libfoo"][key] = value
            with self.assertRaisesRegex(ValueError, "shared dependency"):
                compare(sample(), after)

    def test_invalid_receipts(self):
        for change in (dict(archive_sha256="bad"), dict(cold_download_bytes=0),
                       dict(within_download_limit=False), dict(verified_downloads={}),
                       dict(download_limit_exclusive_bytes=1)):
            with self.assertRaises(ValueError):
                compare(sample(), sample() | change)
        after = sample()
        after["installed"]["total"]["allocated_bytes"] = 0
        with self.assertRaises(ValueError):
            compare(sample(), after)
        del after["installed"]["packages"][LITE]
        with self.assertRaisesRegex(ValueError, "APT plan"):
            compare(sample(), after)

    def test_strict_limit(self):
        self.assertEqual(compare(sample(), sample(49_999_979))["excess_bytes"], 0)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "report.json"
            path.write_text(json.dumps({"runs": {"a": sample(), "b": sample(49_999_980)}}))
            cmd = [sys.executable, "-B", str(Path(__file__).with_name("debian_compare.py")), str(path), "a", "b"]
            for flags, expected in (([], 0), (["--require-under-50mb"], 1)):
                p = subprocess.run(cmd + flags, capture_output=True, text=True)
                self.assertEqual(p.returncode, expected, p.stderr)
                self.assertEqual(json.loads(p.stdout)["excess_bytes"], 1)
