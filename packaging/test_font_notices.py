import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from font_notices import CRATE, FONT_FILES, OPTIONAL, VERSION, check_fonts, font_directory, main, notices


class FontNotices(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.directory = Path(work.name)
        for name in FONT_FILES | OPTIONAL:
            data = name.encode()
            if name == "Ubuntu-Light.ttf":
                data += "Copyright 2011 Canonical Ltd.".encode("utf-16-be")
            (self.directory / name).write_bytes(data)
        self.binary = b"ELF" + b"".join((self.directory / name).read_bytes() for name in sorted(FONT_FILES))

    def test_missing_or_unreviewed_fonts_and_changed_copyright_require_review(self):
        check_fonts(self.directory, self.binary)
        for invalid in (self.binary.replace(b"Hack-Regular", b"fake"), self.binary + b"NotoEmoji-Regular.ttf"):
            with self.assertRaises(ValueError):
                check_fonts(self.directory, invalid)
        (self.directory / "Ubuntu-Light.ttf").write_bytes(b"Ubuntu-Light.ttf")
        with self.assertRaisesRegex(ValueError, "copyright"):
            check_fonts(self.directory, self.binary)
        (self.directory / "new.ttf").write_bytes(b"new")
        with self.assertRaisesRegex(ValueError, "font set"):
            check_fonts(self.directory, self.binary)

    def test_missing_or_empty_notices_fail_and_all_three_texts_are_included(self):
        names = ("Hack-Regular.txt", "UFL.txt", "emoji-icon-font-mit-license.txt")
        for name in names:
            with self.assertRaises(FileNotFoundError):
                notices(self.directory)
            (self.directory / name).write_text(name, encoding="utf-8")
        text = notices(self.directory)
        for name in names:
            self.assertEqual(text.count(name), 1)
        (self.directory / names[0]).write_text("", encoding="utf-8")
        with self.assertRaises(ValueError):
            notices(self.directory)

    def test_cli_checks_exact_notice_bytes_even_on_windows(self):
        program = self.directory / "desktop"
        program.write_bytes(self.binary)
        reviewed = self.directory / "reviewed.txt"
        for name in ("Hack-Regular.txt", "UFL.txt", "emoji-icon-font-mit-license.txt"):
            (self.directory / name).write_bytes(b"first\r\nsecond\r\n")
        body = notices(self.directory).encode("utf-8")
        self.assertNotIn(b"\r", body)
        argv = ["font_notices.py", str(program), "--target", "test", "--check", str(reviewed)]
        with patch("font_notices.font_directory", return_value=self.directory), patch("sys.argv", argv):
            reviewed.write_bytes(body)
            main()
            for modified in (body.replace(b"\n", b"\r\n"), body.rstrip(), b"!" + body[1:]):
                reviewed.write_bytes(modified)
                with self.subTest(size=len(modified)), patch("sys.stderr"), self.assertRaises(SystemExit) as error:
                    main()
                self.assertEqual(error.exception.code, 1)

    @patch("font_notices.subprocess.check_output")
    def test_pinned_registry_crate_only(self, output):
        pkg = dict(name=CRATE, version=VERSION, source="registry+https://github.com/rust-lang/crates.io-index",
                   manifest_path=str(self.directory / "Cargo.toml"))
        output.return_value = json.dumps(dict(packages=[pkg]))
        self.assertEqual(font_directory("target"), self.directory / "fonts")
        for packages in ([], [pkg, pkg], [dict(pkg, version="0.39.0")], [dict(pkg, source=None)]):
            output.return_value = json.dumps(dict(packages=packages))
            with self.assertRaises(ValueError):
                font_directory("target")
