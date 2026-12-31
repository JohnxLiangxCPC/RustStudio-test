"""Small normal dependency graphs with private paths, aliases and repeat edges."""

import json
import unittest

from cargo_sbom import build, edges, review_paths


TREE = """0|desktop v1 (/private/project)
1|studio-core v1 (/private/project/core)
2|shared v2+3
1|shared v2+3 (*)
1|shared v1
"""
LOCAL = {("desktop", "1"), ("studio-core", "1")}
NORMAL = {("shared", "2+3"), ("shared", "1")}


class CargoSbom(unittest.TestCase):
    def test_repeated_and_versioned_edges(self):
        root, graph = edges(TREE, LOCAL, NORMAL)
        self.assertEqual(root, ("desktop", "1"))
        self.assertEqual(graph[root], NORMAL | {("studio-core", "1")})
        self.assertEqual(graph["studio-core", "1"], {("shared", "2+3")})
        self.assertEqual(graph["shared", "1"], set())

    def test_reject_incomplete_tree_and_unknown_paths(self):
        for bad in ("", TREE + TREE, TREE.replace("2|", "3|"), TREE.replace("desktop", "worker"),
                    TREE.replace("1|shared v1", ""), TREE.replace("studio-core", "other"),
                    TREE.replace("shared v1", "shared v1 (/private/elsewhere)"),
                    TREE + "2|desktop v1 (/path)", TREE + "1|build v1"):
            with self.subTest(tree=bad), self.assertRaises(ValueError):
                edges(bad, LOCAL, NORMAL)

    def test_review_follows_shortest_route_and_retains_other_parents(self):
        packages = [dict(crate=k[0], version=k[1], license="ISC", status="missing" if k[1] == "2+3" else "text",
                         roles={"Debian": "normal"}, sha256="a"*64) for k in NORMAL]
        evidence = dict(packages=packages, platforms=dict(Debian=dict(target="linux", feature="record",
                                                                      notices_sha256="b"*64)))
        bom = build("Debian", TREE, LOCAL, evidence, "c"*64)
        item, = review_paths(bom)
        self.assertEqual(item["via"], ["workspace:desktop@1", "pkg:cargo/shared@2%2B3"])
        self.assertEqual(item["parents"], ["workspace:desktop@1", "workspace:studio-core@1"])
        for edge in bom["dependencies"]:
            if edge["ref"] == "workspace:desktop@1":
                edge["dependsOn"].remove(item["package"])
        self.assertEqual(review_paths(bom)[0]["via"][1], "workspace:studio-core@1")
        bom["dependencies"].append({"ref": "unexpected", "dependsOn": []})
        with self.assertRaisesRegex(ValueError, "unreachable"):
            review_paths(bom)

    def test_licenses_and_graph_are_target_specific(self):
        def row(version, role):
            return dict(crate="shared", version=version, license="MIT / Apache-2.0", status="missing",
                        roles={"Windows": role, "Debian": "normal"}, sha256="a"*64)
        rows = [row("2+3", "normal"), row("1", "normal"), row("9", "build_only")]
        evidence = dict(packages=rows, platforms=dict(Windows=dict(target="x86_64-pc-windows-gnu",
                                                                  feature=None, notices_sha256="b"*64)))
        bom = build("Windows", TREE, LOCAL, evidence, "c"*64)
        rows.reverse()
        self.assertEqual(bom, build("Windows", TREE, LOCAL, evidence, "c"*64))
        self.assertNotIn("/private", json.dumps(bom))
        root = bom["metadata"]["component"]
        self.assertEqual(root["type"], "application")
        self.assertEqual(len(bom["components"]), 3)
        ids = {c["bom-ref"] for c in bom["components"]} | {root["bom-ref"]}
        self.assertEqual(ids, {d["ref"] for d in bom["dependencies"]})
        self.assertTrue(all(set(d["dependsOn"]) <= ids for d in bom["dependencies"]))
        item, = [c for c in bom["components"] if c["version"] == "2+3"]
        self.assertEqual(item["purl"], "pkg:cargo/shared@2%2B3")
        self.assertEqual(item["licenses"], [{"expression": "MIT OR Apache-2.0"}])
        self.assertEqual(item["hashes"][0]["content"], "a"*64)
        self.assertEqual([p["value"] for p in item["properties"]], ["MIT / Apache-2.0", "missing"])
        self.assertEqual(bom["compositions"][0]["aggregate"], "incomplete")
