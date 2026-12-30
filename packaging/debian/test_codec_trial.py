"""Keep registry selection isolated while switching between system and local plugins."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import codec_trial


class CodecTrial(unittest.TestCase):
    @patch.dict(os.environ, {"GST_REGISTRY": "/not-used", "GST_PLUGIN_PATH_1_0": "/other"})
    @patch("codec_trial.encode")
    @patch("codec_trial.system_pair")
    def test_use_one_disposable_registry_across_all_processes(self, system, encode):
        def prime(env):
            registry = Path(env["GST_REGISTRY_1_0"])
            self.assertNotIn("GST_PLUGIN_PATH_1_0", env)
            self.assertNotIn("GST_REGISTRY", env)
            registry.write_bytes(b"cache")
            return {"audio": "a", "video": "v"}

        system.side_effect = prime
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve()
            result = codec_trial.trial(folder, coexist=True)
            self.assertEqual(result["system_plugins"], {"audio": "a", "video": "v"})
            self.assertEqual(system.call_count, 2)
            self.assertEqual(encode.call_count, 2)
            registry = system.call_args.args[0]["GST_REGISTRY_1_0"]
            self.assertEqual(system.call_args_list[0].args[0]["GST_REGISTRY_1_0"], registry)
            for call in encode.call_args_list:
                env = call.args[2]
                self.assertEqual(env["GST_REGISTRY_1_0"], registry)
                self.assertEqual(env["GST_PLUGIN_PATH_1_0"], str(folder))
            self.assertFalse(Path(registry).exists())
            self.assertEqual(os.environ["GST_PLUGIN_PATH_1_0"], "/other")

    @patch("codec_trial.encode")
    @patch("codec_trial.system_pair")
    def test_reject_cold_cache_or_changed_system_modules(self, system, encode):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            with self.assertRaisesRegex(ValueError, "populate"):
                codec_trial.trial(folder, coexist=True)
            encode.assert_not_called()

            def change(env):
                registry = Path(env["GST_REGISTRY_1_0"])
                result = {"video": "new" if registry.exists() else "old"}
                registry.write_bytes(b"cache")
                return result

            system.side_effect = change
            with self.assertRaisesRegex(ValueError, "changed"):
                codec_trial.trial(folder, coexist=True)

    @patch("codec_trial.subprocess.check_output")
    def test_distinguish_same_named_system_and_local_plugin(self, inspect):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            path = folder / "libgstopenh264.so"
            path.write_bytes(b"local")
            for names in ([codec_trial.SYSTEM / path.name], [path, path], []):
                inspect.return_value = "".join(f"  Filename  {name}\n" for name in names)
                with self.assertRaisesRegex(ValueError, "plugin path"):
                    codec_trial.inspect_plugin(folder, {}, "openh264", "openh264enc")

    @patch("codec_trial.video_trial")
    def test_drain_comparison_requires_a_diagnostic_control_and_unchanged_frames(self, video):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            original = root / "original"
            original.mkdir()
            candidate = root / "candidate"
            candidate.mkdir()

            def sample(directory, _work, env, n):
                self.assertEqual(env["GST_PLUGIN_PATH_1_0"], str(directory))
                before = directory == original.resolve()
                row = dict(bytes=10, stream={"nb_read_frames": str(n)}, encoded_sha256="encoded",
                           decoded_sha256="decoded", plugin_sha256="before" if before else "after",
                           openh264_drain_diagnostics=int(before))
                if n == 31 and not before:
                    row.update(fault)
                return row

            video.side_effect = sample
            fault = {}
            result = codec_trial.compare_drain(original, candidate)
            self.assertEqual(sorted(result["original"]), [1, 2, 29, 30, 31, 59, 60, 61])
            for fault in ({"encoded_sha256": "other"}, {"decoded_sha256": "other"}, {"bytes": 9},
                          {"plugin_sha256": "before"}, {"openh264_drain_diagnostics": 1}):
                with self.subTest(fault=fault), self.assertRaises(ValueError):
                    codec_trial.compare_drain(original, candidate)
            fault = {}
            with self.assertRaises(ValueError):
                codec_trial.compare_drain(candidate, original)
