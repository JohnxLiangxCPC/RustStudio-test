import os
import unittest
from unittest.mock import patch

from rotation_delay import DELAY_NS, STAGES, VARIABLE, check, plans, run


class RotationDelay(unittest.TestCase):
    def test_same_load_in_reverse_order(self):
        rows = list(plans())
        self.assertEqual(len(rows), 10)
        self.assertEqual([r["pause"] for r in rows[:5]], [None, *STAGES])
        self.assertEqual([r["pause"] for r in rows[:5]], [r["pause"] for r in rows[:4:-1]])
        self.assertEqual({(r["fps"], r["external_nice"]) for r in rows}, {(30, 0)})

    def test_requires_the_selected_stage_and_inclusive_floor(self):
        rotation = dict(segment=1, next_queue_ns=0, output_ns=DELAY_NS, trailer_ns=0,
                        sync_ns=DELAY_NS, publication_ns=0, other_output_ns=0)
        row = dict(pause="sync", rotation=rotation, over_budget=1, residence=dict(over_100_ms=2))
        check(row)
        for change in (dict(pause="publication"), dict(over_budget=0), dict(residence=dict(over_100_ms=0)),
                       dict(rotation=dict(rotation, trailer_ns=1)), dict(rotation=dict(rotation, segment=2)),
                       dict(rotation=dict(rotation, next_queue_ns=None)),
                       dict(rotation=dict(rotation, sync_ns=DELAY_NS-1, publication_ns=1))):
            with self.subTest(change=change), self.assertRaises(ValueError):
                check(dict(row, **change))

    def test_capture_failure_restores_control_environment(self):
        with patch.dict(os.environ, {}, clear=True), patch("rotation_delay.capture") as capture:
            def fail(*args):
                self.assertEqual(os.environ[VARIABLE], "trailer")
                raise RuntimeError("interrupted")
            capture.side_effect = fail
            with self.assertRaises(RuntimeError):
                run(None, None, dict(pause="trailer"))
            self.assertNotIn(VARIABLE, os.environ)
            os.environ[VARIABLE] = "sync"
            with self.assertRaisesRegex(ValueError, "inherited"):
                run(None, None, dict(pause=None))
            self.assertEqual(os.environ[VARIABLE], "sync")
