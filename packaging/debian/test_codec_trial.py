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
