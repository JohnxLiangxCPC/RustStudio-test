import unittest

from plugin_notices import coverage, matches, rules


class NoticeTests(unittest.TestCase):
    def test_dep5_paths(self):
        self.assertTrue(matches("*", "ext/path/foo.c"))
        self.assertTrue(matches("ext/?/*.c", "ext/x/foo.c"))
        self.assertFalse(matches("ext/?/*.c", "ext/xy/foo.c"))
        self.assertTrue(matches(r"file[1]\?\*\\", "file[1]?*\\"))
        self.assertFalse(matches("file[1]", "file1"))
        with self.assertRaises(ValueError):
            matches("bad\\", "bad")

    def test_order_and_continuations(self):
        text = ("Files: *\nLicense: base\n\nFiles: ext/a/*\n ext/b/*\nLicense: second\n"
                " see file\n\nFiles: ext/b/*.h\nLicense: third")
        self.assertEqual(coverage(list(rules(text)), "ext/b/file.h"),
                         [["*", "base"], ["ext/b/*", "second"], ["ext/b/*.h", "third"]])

    def test_missing_information(self):
        with self.assertRaises(ValueError):
            list(rules("Files: *\nCopyright: Example"))
        with self.assertRaises(ValueError):
            coverage([], "example.c")
