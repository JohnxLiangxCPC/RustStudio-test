"""Synthetic observations exercise the reporting rules only."""
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import lite_first_use as study


class FirstUse(unittest.TestCase):
    def setUp(self):
        self.program = Path(self.enterContext(tempfile.TemporaryDirectory())) / "Lite program"
        self.program.write_bytes(b"test")
        self.query = self.enterContext(patch("lite_first_use.subprocess.check_output"))
        self.query.return_value = "RustStudio Lite 0.1.0 (linux x86_64) recording=enabled\n"

    def sheet(self):
        data = study.prepare(self.program)
        for row in data["observations"]:
            row.update(first_use=True, assisted=False, audible=True, found_file=True)
            row["first"].update(actions=3, elapsed_ms=60000, picker_steps=2, picker_ms=13000,
                                permission_steps=1, permission_ms=1000)
            row["repeat"].update(actions=1, picker_steps=1, picker_ms=500,
                                 permission_steps=0, permission_ms=0)
        return data

    def test_query_only_the_named_program_and_leave_out_paths(self):
        for target in ("linux x86_64", "windows x86_64", "macos aarch64"):
            self.query.return_value = f"RustStudio Lite 1.2.3 ({target}) recording=enabled\n"
            blank = study.prepare(self.program)
            self.query.assert_called_with([self.program.resolve(), "--version"], timeout=10, text=True)
            self.assertEqual(blank["binary_sha256"], hashlib.sha256(b"test").hexdigest())
            self.assertNotIn(self.program.name, json.dumps(blank))
            with self.assertRaises(ValueError):
                study.summarize(blank)

    def test_reject_idle_wrong_architecture_and_failed_launch(self):
        good = self.query.return_value
        for value in (good.replace("enabled", "disabled"), good.replace("linux", "macos"), good * 2):
            self.query.return_value = value
            with self.assertRaises(ValueError):
                study.prepare(self.program)
        self.query.side_effect = subprocess.TimeoutExpired("Lite", 10)
        with self.assertRaises(subprocess.TimeoutExpired):
            study.prepare(self.program)

    def test_sixty_seconds_includes_dialogs_and_four_is_enough(self):
        data = self.sheet()
        rows = data["observations"]
        rows[0]["first"]["elapsed_ms"] += 1
        result = study.summarize(data)
        self.assertTrue(result["four_of_five"])
        self.assertEqual(result["unassisted_within_60s"], [2, 3, 4, 5])
        self.assertEqual(result["first_actions_max"], 3)
        self.assertEqual(result["repeat_over_one"], 0)
        for key in ("assisted", "audible", "found_file"):
            with self.subTest(key):
                rows[1][key] = not rows[1][key]
                self.assertFalse(study.summarize(data)["four_of_five"])
                rows[1][key] = not rows[1][key]

    def test_actions_are_independent_of_outcomes_and_missing_repeats(self):
        data = self.sheet()
        first, second, third, *_ = data["observations"]
        first["first"]["actions"] = 4
        second["repeat"]["actions"] = 2
        third.update(repeat=None, audible=False, found_file=False)
        third["first"]["actions"] = 0
        self.query.reset_mock()
        result = study.summarize(data)
        self.query.assert_not_called()
        self.assertTrue(result["four_of_five"])
        self.assertEqual(result["completed_audible_first_and_found"], 4)
        self.assertEqual(result["first_over_three"], 1)
        self.assertEqual(result["repeats_observed"], 4)
        self.assertEqual(result["repeat_over_one"], 1)

    def test_reject_incomplete_duplicate_and_non_novice_groups(self):
        data = self.sheet()
        data["observations"].pop()
        with self.assertRaises(ValueError):
            study.summarize(data)
        for key, value in (("slot", 2), ("slot", True), ("first_use", False),
                           ("assisted", 0), ("audible", None), ("name", "participant")):
            data = self.sheet()
            data["observations"][0][key] = value
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                study.summarize(data)
        with self.assertRaises(ValueError):
            json.loads('{"assisted": true, "assisted": false}', object_pairs_hook=study.unique_fields)

    def test_reject_invalid_times_and_steps(self):
        for phase, key, value in (("first", "elapsed_ms", 13999), ("first", "permission_ms", 0),
                                  ("first", "picker_steps", 0), ("first", "actions", 0),
                                  ("repeat", "actions", 0), ("repeat", "actions", True),
                                  ("repeat", "picker_ms", -1), ("repeat", "picker_steps", 1.5)):
            data = self.sheet()
            data["observations"][0][phase][key] = value
            with self.subTest(phase=phase, key=key, value=value), self.assertRaises(ValueError):
                study.summarize(data)
