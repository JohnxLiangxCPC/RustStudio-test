"""Offline fixtures for the Lite evidence report and document index."""

import copy
import json
import unittest

from cargo_evidence import Evidence
from cargo_notices import check, digest, notices, report, sizes


class CargoNotices(unittest.TestCase):
    def setUp(self):
        self.a, self.b, self.c = ("aa", "1"), ("bb", "2"), ("cc", "3")
        self.normal = {self.b: "MIT", self.a: "ISC"}
        self.full = {**self.normal, self.c: "BSD-3-Clause"}
        self.graphs = {"Debian": (self.normal, self.full), "Windows": ({self.c: "BSD-3-Clause"}, self.full)}
        self.body = "© author\r\n".encode()
        self.data = {
            self.a: Evidence("a"*64, "ISC", "", None, {"LICENSE": self.body, "other/COPYING": b"nested"}),
            self.b: Evidence("b"*64, "MIT", "https://github.com/foo/bar", "1"*40, {}),
            self.c: Evidence("c"*64, "BSD-3-Clause", "", None, {"NOTICE": b"build file"}),
        }
        self.review = {self.a: ("archive", {}), self.b: ("text", {"LICENSE": self.body}),
                       self.c: ("archive", {})}

    def render(self):
        return notices("Debian", self.normal, self.data, self.review)

    def test_identical_files_keep_both_sources_and_exact_bytes(self):
        body = self.render()
        self.assertEqual(body.count(self.body), 1)
        self.assertIn(b"[1] LICENSE", body)
        self.assertIn(b"[1] https://github.com/foo/bar/blob/" + b"1"*40 + b"/LICENSE", body)
        self.assertIn(b"[2] other/COPYING", body)
        self.assertNotIn(b"build file", body)
        self.assertNotIn(b"cc 3", body)
        self.normal = dict(reversed(self.normal.items()))
        self.assertEqual(body, self.render())
        self.review[self.b][1]["LICENSE"] = self.body.replace(b"\r", b"")
        self.assertIn(b"[3] https://", self.render())

    def test_shared_parts_and_duplicate_paths_count_once(self):
        self.data[self.a].documents["vendor/NOTICE"] = self.body
        report = sizes("Debian", self.normal, self.data, self.review)
        self.assertEqual(report["notices_sha256"], digest(self.render()))
        self.assertEqual(report["notice_bytes"], len(self.render()))
        part, = report["shared"]
        self.assertEqual(part["packages"], ["aa@1", "bb@2"])
        self.assertEqual(part["bytes"], len(b"\n----- Document [1] -----\n\n"+self.body+b"\n"))
        packages = report["packages"]
        self.assertEqual(set(packages), {"aa@1", "bb@2"})
        self.assertGreater(packages["aa@1"]["documents"], 0)
        self.assertEqual(packages["bb@2"]["documents"], 0)
        self.assertEqual(report["header"]+sum(sum(r.values()) for r in packages.values())+part["bytes"],
                         len(self.render()))
        self.review[self.b] = "missing", {}
        report = sizes("Debian", self.normal, self.data, self.review)
        self.assertFalse(report["shared"])
        self.assertEqual(report["packages"]["aa@1"]["documents"],
                         packages["aa@1"]["documents"]+part["bytes"])
        self.assertGreater(report["packages"]["bb@2"]["index"], len("Review required (missing)"))
        self.assertEqual(report["notices_sha256"], digest(self.render()))

    def test_unresolved_entries_remain_visible(self):
        for status, docs in (("missing", {}), ("guidance", {"LICENSE.md": b"terms summary"})):
            self.review[self.b] = status, docs
            body = self.render()
            self.assertIn(b"bb 2  (MIT)", body)
            self.assertIn(f"Review required ({status})".encode(), body)
            self.assertEqual(b"terms summary" in body, bool(docs))

    def test_native_check_compares_only_requested_graph_including_build_evidence(self):
        saved = json.loads(json.dumps(report(self.graphs, self.data, self.review)))
        check(saved, report(self.graphs, self.data, self.review), None)
        deb = report({"Debian": self.graphs["Debian"]}, self.data, self.review)
        self.assertEqual(deb["platforms"]["Debian"]["notices_sha256"], digest(self.render()))
        saved["platforms"]["Windows"]["notices_sha256"] = "stale"
        check(saved, deb, "Debian")
        with self.assertRaisesRegex(ValueError, "differs"):
            check(saved, report(self.graphs, self.data, self.review), None)
        for field in ("sha256", "roles", "documents", "status"):
            changed = copy.deepcopy(deb)
            changed["packages"][-1][field] = None
            with self.assertRaisesRegex(ValueError, "differs"):
                check(saved, changed, "Debian")
