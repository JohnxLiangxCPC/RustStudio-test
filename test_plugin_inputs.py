from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from plugin_inputs import dependencies, link_objects


class InputTests(unittest.TestCase):
    def test_only_linked_objects(self):
        report = ("plugin.so:\n  input: c_LINKER\n    b.o\n    a.o\n    | runtime.so\n"
                  "    || order.o\n  outputs:\n    next.o")
        self.assertEqual(link_objects(report), ["a.o", "b.o"])
        for bad in ("", "    a.o\n    a.o", "  outputs:\n    a.o"):
            with self.assertRaises(ValueError):
                link_objects(bad)

    def test_local_dependencies_only(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            folder = root / "plugin"
            folder.mkdir()
            for file in ("plugin/a.c", "plugin/a.h", "shared.h"):
                (root / file).touch()
            report = ("a.o: #deps 3, deps mtime 1 (VALID)\n    plugin/a.c\n"
                      "    ./plugin/a.h\n    shared.h")
            self.assertEqual(dependencies(report, "a.o", root, folder), ["a.c", "a.h"])
            for bad in ("", report.replace("VALID", "STALE"), report.replace("a.o", "b.o")):
                with self.assertRaises(ValueError):
                    dependencies(bad, "a.o", root, folder)
