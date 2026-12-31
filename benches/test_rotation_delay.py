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

    def test_sync_delay_must_belong_to_the_right_file_and_phase(self):
        plans_by_sync = list(plans(sync_phases=True))
        self.assertEqual([p["pause"] for p in plans_by_sync],
                         [None, "sync1", "sync2", "sync3", "sync3", "sync2", "sync1", None])
        rotation = dict(segment=1, next_queue_ns=1, output_ns=1000, trailer_ns=0,
                        sync_ns=1000, publication_ns=0, other_output_ns=0)
        phases = dict(encoding=dict(segments=1, segment=1, peak_us=1),
                      drain=dict(segments=2, segment=2, peak_us=206608))
        row = dict(rotation=rotation, syncs=phases, pause="sync2", over_budget=0,
                   residence=dict(over_100_ms=0))
        check(row)
        with self.assertRaisesRegex(ValueError, "wrong sync"):
            check(dict(row, pause="sync3"))
        phases["drain"]["peak_us"] -= 1
        with self.assertRaisesRegex(ValueError, "duration"):
            check(row)
        phases["encoding"]["peak_us"] = 206608
        with self.assertRaisesRegex(ValueError, "in-frame"):
            check(dict(row, pause="sync1"))

    def test_sleep_and_spin_need_different_evidence(self):
        cases = list(plans(sync_thread=True))
        order = [None, "sync1", "cpu-sync1", "sync3", "cpu-sync3"]
        self.assertEqual([p["pause"] for p in cases], order + order[::-1])
        rotation = dict(segment=1, next_queue_ns=1, output_ns=1000, trailer_ns=0,
                        sync_ns=1000, publication_ns=0, other_output_ns=0)
        cost = dict(cpu_ns=0, unexplained_ns=206608000)
        phases = dict(encoding=dict(segments=1), drain=dict(segments=2, segment=3, peak_us=206608, thread=cost))
        row = dict(rotation=rotation, syncs=phases)
        check(dict(row, **cases[3]))
        with self.assertRaisesRegex(ValueError, "spin CPU"):
            check(dict(row, **cases[4]))
        cost.update(cpu_ns=200000000, unexplained_ns=6608000)
        check(dict(row, **cases[4]))
        with self.assertRaisesRegex(ValueError, "residual"):
            check(dict(row, **cases[3]))
        cost["unexplained_ns"] = None
        with self.assertRaisesRegex(ValueError, "missing sync counters"):
            check(dict(row, **cases[3]))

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
