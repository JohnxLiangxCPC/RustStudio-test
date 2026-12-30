from hashlib import sha256
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import obs_collections as obs


class NativeChecks(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "case.json"
        self.path.write_bytes(b"{}")
        self.digest = sha256(b"{}").hexdigest()

    @patch("obs_collections.inspect")
    def test_switches_keep_global_audio_in_both_directions_and_reject_extra_output(self, inspect):
        first = ("scene[0] -> scene[1] recognized_inputs=3 unbound\n"
                 "leaving source[0] Scene Microphone gain=0.25 muted=true\n"
                 "leaving source[1] Scene System gain=1.5 muted=false\n"
                 "shared source[5] Global System gain=0.75 muted=false\n"
                 "Check unresolved sources and effects with --repairs before binding.\n")
        second = first.replace("[0] -> scene[1]", "[1] -> scene[0]").replace("leaving", "entering")
        inspect.side_effect = [first, second]
        obs.check_switches("cli", self.path, self.digest, "audio")
        self.assertEqual([c.args[3:] for c in inspect.call_args_list],
                         [("--scene-switch", "0", "1"), ("--scene-switch", "1", "0")])
        for bad in [second.replace("shared", "entering"), second + "private\n", first,
                    second.replace("source[1]", "source[0]")]:
            inspect.side_effect = [first, bad]
            with self.assertRaisesRegex(obs.CheckFailure, "^scene switch inventory mismatch$"):
                obs.check_switches("cli", self.path, self.digest, "audio")
