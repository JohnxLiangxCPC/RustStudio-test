"""Exercise the opt-in Debian variant without installing it."""

import io
import os
from pathlib import Path
import shlex
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import build
import local_plugins


class LocalPlugins(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.archive = self.root / "lite.deb"
        self.program = self.root / "desktop"
        self.program.write_bytes(b'#!/bin/sh\necho "RustStudio Lite 0.1.0 (linux x86_64) recording=enabled"\n')
        self.sources = (self.root / "upstream.deb", self.root)
        self.enterContext(patch("build.cargo_notices", return_value=b"Cargo"))

    def package(self):
        build.package(self.program, "0.1.0", self.archive, 1798618804, plugin_sources=self.sources)

    @patch.dict(os.environ, {"CFLAGS": "-Wall", "CXXFLAGS": "-O2 -Wextra"})
    def test_map_both_compiler_paths_and_preserve_flags(self):
        source = self.root / "source's copy"
        env = local_plugins.compiler_environment(source, self.root / "a" / "b")
        maps = [f"-ffile-prefix-map={base}/=gst-plugins-bad1.0/"
                for base in (source, "../../source's copy")]
        self.assertEqual(shlex.split(env["CFLAGS"]), ["-Wall", *maps])
        self.assertEqual(shlex.split(env["CXXFLAGS"]), ["-O2", "-Wextra", *maps])
        self.assertEqual(os.environ["CFLAGS"], "-Wall")
        self.assertEqual(os.environ["CXXFLAGS"], "-O2 -Wextra")

    @patch("local_plugins.plugin_notices.inspect", return_value={"version": "unreviewed"})
    @patch("local_plugins.subprocess.run")
    def test_review_precedes_meson(self, run, inspect):
        with self.assertRaisesRegex(ValueError, "review changed"):
            self.package()
        run.assert_not_called()
        self.assertFalse(self.archive.exists())

    @patch("build.subprocess.check_output")
    def test_scan_both_plugins_and_keep_the_default_collection(self, query):
        sources = [self.root / "one", self.root / "two"]
        deps = "shlibs:Depends=libgstreamer1.0-0, libpipewire-0.3-0t64"
        query.return_value = deps
        self.assertIn("gstreamer1.0-plugins-bad", build.dependencies(self.root, self.program))
        for i, extra in enumerate(("", ", libopenh264-8", ", libvo-aacenc0",
                                   ", libvo-aacenc0, libopenh264-8, gstreamer1.0-plugins-bad")):
            work = self.root / str(i)
            work.mkdir()
            query.return_value = deps + extra
            with self.assertRaisesRegex(ValueError, "two system codec libraries"):
                build.dependencies(work, self.program, sources)
        work = self.root / "ok"
        work.mkdir()
        query.return_value = deps + ", libopenh264-8 (>= 2.6), libvo-aacenc0"
        result = build.dependencies(work, self.program, sources)
        self.assertNotIn("gstreamer1.0-plugins-bad", result)
        self.assertIn("gstreamer1.0-plugins-base", result)
        for key in ("libopenh264-8", "libvo-aacenc0"):
            self.assertEqual(result.count(key), 1)
        for path in [self.program, *sources]:
            self.assertIn("-e" + str(path), query.call_args.args[0])

    @patch("local_plugins.rebuild")
    @patch("build.dependencies", return_value="libopenh264-8, libvo-aacenc0")
    def test_only_private_plugins_and_reviewed_notices(self, deps, rebuild):
        plugins = {}
        for key in ("libgstopenh264.so", "libgstvoaacenc.so"):
            path = self.root / key
            path.write_bytes(key.encode())
            plugins[key] = path
        for bad, notice in [({}, b"text"), (plugins, b""), ({**plugins, "../extra": self.program}, b"text")]:
            rebuild.return_value = bad, notice
            with self.assertRaisesRegex(ValueError, "both codec plugins"):
                self.package()
            self.assertFalse(self.archive.exists())
        rebuild.return_value = plugins, b"plugin notices"
        self.package()
        self.assertEqual(len(deps.call_args.args[2]), 2)
        self.assertEqual(subprocess.check_output(
            ["dpkg-deb", "-f", self.archive, "Version"], text=True).strip(), "0.1.0~prototype1+localcodecs2")
        raw = subprocess.check_output(["dpkg-deb", "--fsys-tarfile", self.archive])
        with tarfile.open(fileobj=io.BytesIO(raw)) as tree:
            launcher = "./usr/bin/ruststudio-lite"
            self.assertEqual(tree.getmember(launcher).mode, 0o755)
            self.assertEqual(tree.extractfile(launcher).read(), local_plugins.LAUNCHER)
            program = "./usr/lib/ruststudio-lite/desktop"
            self.assertEqual(tree.getmember(program).mode, 0o755)
            self.assertEqual(tree.extractfile(program).read(), self.program.read_bytes())
            so = [entry for entry in tree if entry.name.endswith(".so")]
            self.assertEqual(len(so), 2)
            for entry in so:
                self.assertEqual(entry.mode, 0o644)
                self.assertEqual(Path(entry.name).parent, local_plugins.DIRECTORY)
                self.assertEqual(tree.extractfile(entry).read(), plugins[Path(entry.name).name].read_bytes())
            self.assertTrue(tree.extractfile("./usr/share/doc/ruststudio-lite/copyright").read()
                            .endswith(b"Cargo\n\nplugin notices"))

    def test_do_not_build_inside_or_patch_the_original_source(self):
        with self.assertRaisesRegex(ValueError, "outside"):
            local_plugins.prepare_source(None, self.root, self.root / "copy", {})

    @patch("local_plugins.plugin_notices.inspect")
    def test_reject_inventory_changes_outside_the_edited_encoder(self, inspect):
        source = self.root / "original"
        path = source / local_plugins.ENCODER
        path.parent.mkdir(parents=True)
        path.write_bytes(b"original")
        file = {"sha256": local_plugins.plugin_notices.sha(path)}
        inventory = {"plugins": {"openh264": {"files": {local_plugins.ENCODER: file}}}}
        destination = self.root / "copy"
        with patch("local_plugins.remove_null_drain", return_value=b"altered"):
            inspect.return_value = {"unexpected": True}
            with self.assertRaisesRegex(ValueError, "licensing evidence"):
                local_plugins.prepare_source(None, source, destination, inventory)
        self.assertEqual(path.read_bytes(), b"original")
        self.assertEqual((destination / local_plugins.ENCODER).read_bytes(), b"altered")
        self.assertEqual(file["sha256"], local_plugins.plugin_notices.sha(path))

    def test_unrecognized_callback_is_not_modified(self):
        with self.assertRaisesRegex(ValueError, "review changed"):
            local_plugins.remove_null_drain(b"unrecognized")
