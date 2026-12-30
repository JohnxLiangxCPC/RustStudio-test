from contextlib import redirect_stdout
import hashlib
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from debian_size import additions, estimate, main, verify_downloads


PLAN = """Inst ruststudio-lite (1 local-deb [amd64])
Inst b (2:3+b1 Debian:13.8/stable [amd64])
Inst c (4 Debian:13.8/stable [all])
0 upgraded, 3 newly installed, 0 to remove and 0 not upgraded.
"""


def index():
    return "".join(f"Package: {pkg}\nVersion: {version}\nArchitecture: {arch}\n"
                   f"Size: {size}\nInstalled-Size: {size * 2}\n\n"
                   for pkg, version, arch, size in [("a", "1", "amd64", 1000),
                                                   ("b", "2:3+b1", "amd64", 50),
                                                   ("c", "4", "all", 10)])


class PackageSize(unittest.TestCase):
    @patch("debian_size.subprocess.check_output")
    def test_verify_downloaded_archives_by_index_digest_including_all(self, query):
        fields = {"Package": "ruststudio-lite", "Version": "1", "Architecture": "amd64",
                  "Depends": "a, b", "Installed-Size": "10"}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = root / "archives"
            cache.mkdir()
            (cache / "partial").mkdir()
            (cache / "lock").touch()
            (root / "app.deb").write_bytes(b"12345")
            (root / "plan").write_text(PLAN)
            source = index()
            for name, payload in [("b_2%3a3+b1_amd64", b"b" * 50), ("c_4_all", b"c" * 10)]:
                (cache / f"{name}.deb").write_bytes(payload)
                package = "Package: " + name[0] + "\n"
                source = source.replace(package, package + "SHA256: " + hashlib.sha256(payload).hexdigest() + "\n")
            (root / "Packages").write_text(source)
            args = ["debian_size.py", "--downloaded", str(cache),
                    *(str(root / n) for n in ("app.deb", "plan", "Packages"))]
            with patch("sys.argv", args):
                # The CLI queries dpkg for the preinstalled direct dependency.
                query.side_effect = lambda args, text: ("a 1 900 installed\n" if args[0] == "dpkg-query"
                                                        else fields[args[-1]])
                with redirect_stdout(StringIO()) as output:
                    main()
                report = json.loads(output.getvalue())
                self.assertEqual(report["verified_downloads"], dict(count=2, download_bytes=60))
                self.assertEqual(report["cold_download_bytes"], 65)
                self.assertNotIn("sha256", report["dependencies"]["a"])
                self.assertEqual(report["repeated_index_matches"], {})
                (cache / "c_4_all.deb").write_bytes(b"d" * 10)
                with self.assertRaisesRegex(ValueError, "unexpected"):
                    main()

    @patch("debian_size.subprocess.check_output")
    def test_only_merge_identical_index_matches_with_verified_downloads(self, query):
        fields = {"Package": "ruststudio-lite", "Version": "1", "Architecture": "amd64",
                  "Depends": "b", "Installed-Size": "10"}
        query.side_effect = lambda args, text: fields[args[-1]]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            archive = root / "app.deb"
            archive.write_bytes(b"12345")
            cache = root / "cache"
            cache.mkdir()
            records = []
            for name, data, row in zip(("b", "c"), (b"b" * 50, b"c" * 10), index().strip().split("\n\n")[1:]):
                (cache / f"{name}.deb").write_bytes(data)
                records.append(f"{row}\nSHA256: {hashlib.sha256(data).hexdigest()}\n\n")
            main = "".join(records)
            security = records[0]
            result = estimate(archive, PLAN, StringIO(main + security), downloaded=cache)
            self.assertEqual(result["repeated_index_matches"], {"b": 2})
            self.assertEqual(result["verified_downloads"], dict(count=2, download_bytes=60))
            self.assertEqual(result["cold_download_bytes"], 65)
            with self.assertRaisesRegex(ValueError, "ambiguous"):
                estimate(archive, PLAN, StringIO(main + security))
            for conflict in (security.replace("SHA256: ", "SHA256: 0"), security.replace("Size: 50", "Size: 51"),
                             security.replace("Installed-Size: 100", "Installed-Size: 99")):
                with self.assertRaisesRegex(ValueError, "ambiguous"):
                    estimate(archive, PLAN, StringIO(main + conflict), downloaded=cache)

    def test_downloads_require_a_unique_complete_set_of_regular_files(self):
        digest = hashlib.sha256(b"bytes").hexdigest()
        entry = dict(new=True, download_bytes=5, sha256=digest)
        packages = {"lib": entry}
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            self.assertEqual(verify_downloads(cache, {}), dict(count=0, download_bytes=0))
            with self.assertRaisesRegex(ValueError, "directory"):
                verify_downloads(cache / "absent", {})
            with self.assertRaisesRegex(ValueError, "missing"):
                verify_downloads(cache, packages)
            for bad in [{"lib": dict(entry, sha256="")}, {"lib": entry, "other": entry}]:
                with self.assertRaisesRegex(ValueError, "index"):
                    verify_downloads(cache, bad)
            real = cache / "lib.deb"
            real.write_bytes(b"bytes")
            with self.assertRaisesRegex(ValueError, "changed"):
                verify_downloads(cache, {"lib": dict(entry, download_bytes=6)})
            with self.assertRaisesRegex(ValueError, "unexpected"):
                verify_downloads(cache, {})
            copy = cache / "other.deb"
            copy.symlink_to(real)
            with self.assertRaisesRegex(ValueError, "regular"):
                verify_downloads(cache, packages)
            copy.unlink()
            copy.write_bytes(b"bytes")
            with self.assertRaisesRegex(ValueError, "unexpected"):
                verify_downloads(cache, packages)

    def test_reject_upgrades_duplicates_and_missing_entries(self):
        for invalid in (PLAN.replace("3 newly", "4 newly"), PLAN.replace("Inst b (", "Inst b [1] ("),
                        PLAN + "Remv other [2]", PLAN.replace("Inst c ", "Inst b "), "",
                        PLAN.replace("local-deb", "Debian:13.8/stable"),
                        PLAN.replace("local-deb [amd64]", "local-deb [all]"),
                        PLAN + PLAN.splitlines()[-1]):
            with self.assertRaises(ValueError):
                additions(invalid)

    @patch("debian_size.subprocess.check_output")
    def test_count_only_missing_dependencies_once(self, query):
        fields = {"Package": "ruststudio-lite", "Version": "1", "Architecture": "amd64",
                  "Depends": "a (>= 1), b", "Installed-Size": "10"}
        query.side_effect = lambda args, text: fields[args[-1]]
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / "app.deb"
            archive.write_bytes(b"12345")
            result = estimate(archive, PLAN, StringIO(index()), lambda _: {"a": ("old", 900)})
            self.assertEqual(result["cold_download_bytes"], 65)
            self.assertEqual(result["added_kib"], 130)
            self.assertEqual(result["dependency_download_bytes"], 60)
            self.assertEqual(result["new_by_group"], {
                "direct": dict(count=1, download_bytes=50, installed_kib=100),
                "other": dict(count=1, download_bytes=10, installed_kib=20),
            })
            self.assertEqual(result["archive_sha256"], hashlib.sha256(b"12345").hexdigest())
            self.assertEqual(result["dependencies"]["a"]["version"], "old")
            self.assertEqual(result["dependencies"]["a"]["download_bytes"], 0)
            self.assertFalse(result["dependencies"]["a"]["new"])
            self.assertTrue(result["dependencies"]["b"]["direct"])
            self.assertFalse(result["dependencies"]["c"]["direct"])
            for bad in [index().replace("2:3+b1", "2:4"), index() * 2,
                        index().replace("Size: 50", "Size: -50"),
                        index().replace("Architecture: all", "Architecture: amd64"),
                        index().replace("Size: 50", "Size: 50\nSize: 1")]:
                with self.assertRaises(ValueError):
                    estimate(archive, PLAN, StringIO(bad), lambda _: {"a": ("old", 900)})

    @patch("debian_size.subprocess.check_output")
    def test_multiple_indexes_match_exact_architecture_across_file_boundaries(self, query):
        fields = {"Package": "ruststudio-lite", "Version": "1", "Architecture": "amd64",
                  "Depends": "b", "Installed-Size": "10"}
        query.side_effect = lambda args, text: fields[args[-1]]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.deb").write_bytes(b"12345")
            (root / "plan").write_text(PLAN)
            _, b, c = index().strip().split("\n\n")
            (root / "main").write_text(b + "\n\n" + c.replace("Architecture: all", "Architecture: amd64"))
            (root / "updates").write_text(c)
            args = ["debian_size.py", *(str(root / n) for n in ("app.deb", "plan", "main", "updates"))]
            with patch("sys.argv", args), redirect_stdout(StringIO()) as output:
                main()
            data = json.loads(output.getvalue())
            self.assertEqual(data["dependencies"]["c"]["architecture"], "all")
            self.assertEqual(data["cold_download_bytes"], 65)
            with patch("sys.argv", [*args, args[-1]]), self.assertRaisesRegex(ValueError, "ambiguous"):
                main()

    @patch("debian_size.subprocess.check_output")
    def test_limit_includes_required_downloads_and_prints_result_on_failure(self, query):
        fields = {"Package": "ruststudio-lite", "Version": "1", "Architecture": "amd64",
                  "Depends": "b", "Installed-Size": "10"}
        query.side_effect = lambda args, text: fields[args[-1]]
        with tempfile.TemporaryDirectory() as tmp:
            archive, plan, packages = [Path(tmp) / name for name in ("app.deb", "plan", "Packages")]
            archive.write_bytes(b"12345")
            plan.write_text(PLAN)
            for total in (49_999_999, 50_000_000, 50_000_001):
                packages.write_text(index().replace("Size: 50", f"Size: {total - 15}"))
                for strict in (False, True):
                    args = ["debian_size.py", str(archive), str(plan), str(packages)]
                    if strict:
                        args.append("--require-under-50mb")
                    with patch("sys.argv", args), redirect_stdout(StringIO()) as output:
                        if strict and total >= 50_000_000:
                            with self.assertRaisesRegex(SystemExit, str(total)):
                                main()
                        else:
                            main()
                    result = json.loads(output.getvalue())
                    self.assertEqual(result["cold_download_bytes"], total)
                    self.assertEqual(result["download_limit_exclusive_bytes"], 50_000_000)
                    self.assertEqual(result["within_download_limit"], total < 50_000_000)
