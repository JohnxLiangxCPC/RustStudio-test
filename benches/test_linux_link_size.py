"""Synthetic LLD map with aliases, padding, two versions and private host paths."""

import json
import unittest

from linux_link_size import archive_owners, measure, owner, sections


def artifact(package, archive):
    return dict(reason="compiler-artifact", package_id=package, filenames=[archive])


def records():
    registry = "registry+https://github.com/rust-lang/crates.io-index#"
    rows = [artifact(registry+"first-case@1", "/private/libfirst_case-aa.rlib"),
            artifact(registry+"first-case@2", "/private/libfirst_case-bb.rlib"),
            artifact("path+file:///private/helper#1", "/private/libinner-cc.rlib"),
            dict(artifact("path+file:///private/desktop#1", "desktop"), executable="desktop",
                 features=["linux-recording"], target=dict(name="desktop", kind=["bin"])),
            dict(reason="build-finished", success=True)]
    return rows


def line(start, size, content, indent=0):
    return f"{start:16x} {start:16x} {size:8x} {1:5} " + " "*indent + content


MAP = ["             VMA              LMA     Size Align Out     In      Symbol",
       line(16, 16, ".text"),
       line(16, 3, "/private/libfirst_case-aa.rlib(name.o):(.text.first)", 8),
       line(16, 3, "alias", 16),
       line(20, 4, "libinner-cc.rlib(object.o):(.text.helper)", 8),
       line(24, 6, "/private/desktop-ab.cd.rcgu.o:(.text)", 8),
       line(30, 2, "libstd-dd.rlib(x.o):(.text)", 8),
       line(46, 2, ".data"),
       line(46, 2, "libinner-cc.rlib(object.o):(.data)", 8),
       line(48, 12, ".rodata"),
       line(48, 5, "<internal>:(.rodata.str)", 8),
       line(53, 7, "libfirst_case-bb.rlib(name.o):(.rodata)", 8)]
ELF = ["[ 5] .text PROGBITS 10 10 10 00 AX 0 0 1", "[12] .rodata PROGBITS 30 30 0c 00 A 0 0 1"]


def inventory():
    root = {"bom-ref": "workspace:desktop@1"}
    props = [dict(name="ruststudio:target", value="x86_64-unknown-linux-gnu"),
             dict(name="ruststudio:feature", value="linux-recording")]
    refs = ["workspace:helper@1", "pkg:cargo/first-case@1", "pkg:cargo/first-case@2", "pkg:cargo/unused@2"]
    return dict(metadata=dict(component=root, properties=props), components=[{"bom-ref": k} for k in refs])


class LinkSize(unittest.TestCase):
    def test_disjoint_input_bytes_and_unassigned(self):
        report = measure(inventory(), map(json.dumps, records()), ELF, MAP)
        self.assertEqual(report["packages"], {"first-case@1": [3, 0], "first-case@2": [0, 7],
                                              "helper@1": [4, 0], "desktop@1": [6, 0], "unused@2": [0, 0]})
        self.assertEqual(report["other"], {"linker": [0, 5], "unassigned": [1, 0],
                                           "other-rlib": [2, 0], "other-input": [0, 0]})
        self.assertNotIn("/private", json.dumps(report))
        self.assertEqual(owner("crt.o:(.text)", {}, "desktop@1"), "other-input")
        self.assertEqual(owner("desktop.abc-cgu.3.rcgu.o:(.text)", {}, "desktop@1"), "desktop@1")

    def test_mismatched_map(self):
        for i, replacement in ((0, "GNU ld"), (1, line(16, 17, ".text")),
                               (4, line(18, 1, "overlap", 8)), (11, line(53, 8, "overflow", 8)),
                               (9, line(48, 12, ".data"))):
            changed = MAP.copy()
            changed[i] = replacement
            with self.subTest(index=i), self.assertRaises(ValueError):
                measure(inventory(), map(json.dumps, records()), ELF, changed)
        for bad in [ELF[:1], ELF*2]:
            with self.assertRaises(ValueError):
                sections(bad)

    def test_incomplete_and_colliding_cargo_inputs(self):
        rows = records()
        for bad in [rows[:-1], rows[:3]+rows[4:], rows + [dict(rows[1], filenames=rows[0]["filenames"])]]:
            with self.assertRaises(ValueError):
                archive_owners(map(json.dumps, bad))
        bom = inventory()
        bom["components"].pop(2)
        with self.assertRaisesRegex(ValueError, "disagree"):
            measure(bom, map(json.dumps, rows), ELF, MAP)
        bom = inventory()
        bom["metadata"]["properties"][1]["value"] = "default"
        with self.assertRaisesRegex(ValueError, "Linux recording"):
            measure(bom, map(json.dumps, rows), ELF, MAP)
