import unittest
from unittest.mock import Mock, patch

from probe_pressure import measure
from probe_pressure_placement import MODES, cases, measurement
from worker_trace_pair import placement


class Placement(unittest.TestCase):
    def test_all_triples_are_mirrored_on_the_other_cpu(self):
        rows = cases()
        self.assertEqual(len(rows), 36)
        expected = {(q, nice, m) for q in (512, 256, 128) for nice in (0, 19) for m in MODES}
        keys = [(r["pressure_quantum"], r["worker_nice"], r["mode"]) for r in rows]
        self.assertEqual(set(keys[:18]), expected)
        self.assertEqual(keys[18:], keys[:18][::-1])
        for i in range(0, 36, 3):
            self.assertEqual(len({k[:2] for k in keys[i:i+3]}), 1)
        for i, row in enumerate(rows):
            self.assertEqual(row["capture_frames"], 960)
            mode = row["mode"]
            cpus = placement({8, 2, 4}, "shared" if mode == "idle" else mode, row["attempt"],
                             block_size=row["placement_block_size"])
            self.assertEqual(cpus[0], 2 if i < 18 else 4)
            self.assertEqual(cpus[0] == cpus[1], mode != "separate")

    def test_apply_nice_only_to_private_idle_worker_and_check_after_sampling(self):
        cli = Mock(pid=17)
        cli.poll.return_value = None
        path = "/proc/17/task/23/schedstat"
        with (patch("probe_pressure.worker", return_value=path),
              patch("probe_pressure.os.sched_getaffinity", side_effect=[{2, 4}, {2, 4}, {4}]),
              patch("probe_pressure.os.sched_setaffinity") as pin,
              patch("probe_pressure.os.getpriority", side_effect=[0, 19, 19]),
              patch("probe_pressure.os.setpriority") as nice,
              patch("probe_pressure.os.sched_getscheduler", return_value=0),
              patch("probe_pressure.observe", return_value=(3, 8, {}))):
            self.assertEqual(measure(cli, dict(worker_nice=19), ((4, 4), None, None)), (3, 8))
            pin.assert_called_once_with(23, {4})
            nice.assert_called_once_with(0, 23, 19)

    def test_wrong_thread_cannot_be_reprioritized(self):
        with (patch("probe_pressure.worker", return_value="/proc/18/task/23/schedstat"),
              patch("probe_pressure.os.setpriority") as nice,
              self.assertRaisesRegex(ValueError, "unexpected idle")):
            cli = Mock(pid=17)
            cli.poll.return_value = None
            measure(cli, dict(worker_nice=19), ((4, 4), None, None))
        nice.assert_not_called()

    def test_encoder_progress_and_slot_are_required(self):
        row = dict(cases()[1], worker_slot=0, encoder_slot=1, worker=dict(inner_ns=25, outer_ns=30),
                   encoder=dict(inner_ns=20, outer_ns=21, active=2, threads=3, cpu_ns=19),
                   encoded_frames=3, stage="complete", calibration="regular",
                   window=dict(any_missing=0, missing=dict(system=0, microphone=0, both=0), peak_change=-2))
        self.assertEqual(measurement(row)["peak_change"], -2)
        for update in (dict(encoder_slot=0), dict(worker_slot=1), dict(encoded_frames=0),
                       dict(encoder=dict(row["encoder"], outer_ns=26)), dict(mode="idle", encoder_slot=None)):
            with self.assertRaises(ValueError):
                measurement(dict(row, **update))

    def test_overflow_keeps_real_loss_and_no_inferred_offset(self):
        row = dict(cases()[0], worker_slot=0, encoder_slot=None, worker=dict(inner_ns=25, outer_ns=30),
                   stage="trace-limit", calibration="rejected",
                   trace_limit=dict(system=dict(missing=1024), microphone=dict(missing=768),
                                    shared=dict(frames=512)),
                   aggregate_pulses=dict(any_missing=1280, omitted_shared_by_second=[0, 0, 128]))
        result = measurement(row)
        self.assertEqual(result["any_missing"], 1280)
        self.assertEqual(result["missing"]["both"], 512)
        self.assertEqual(result["omitted_shared"], [0, 0, 128])
        self.assertNotIn("peak_change", result)
