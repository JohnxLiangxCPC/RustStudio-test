from contextlib import ExitStack
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from probe_pressure import measure, prepare
from probe_pressure_placement import MODES, cases, measurement, priority_cases
from worker_trace_pair import capture_nice, check_encoder_nice, placement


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


class EncoderPriority(unittest.TestCase):
    def test_mirrored_quartets_keep_capture_priority_and_cpu(self):
        rows = priority_cases()
        self.assertEqual(len(rows), 24)
        keys = [(r["pressure_quantum"], r.get("encoder_nice")) for r in rows]
        self.assertEqual(keys[12:], keys[:12][::-1])
        for i in range(0, 24, 4):
            group = rows[i:i+4]
            self.assertEqual({q for q, _ in keys[i:i+4]}, {(512, 256, 128, 128, 256, 512)[i//4]})
            self.assertEqual({n for _, n in keys[i:i+4]}, {None, 0, 10, 19})
            for row in group:
                self.assertEqual(row["mode"], "shared" if "encoder_nice" in row else "idle")
                self.assertEqual((row["capture_frames"], row["worker_nice"]), (960, 0))
                cpus = placement({2, 3}, "shared", row["attempt"], block_size=row["placement_block_size"])
                self.assertEqual(cpus, (2, 2) if i < 12 else (3, 3))

    @patch("probe_pressure.os.sched_getaffinity", return_value={2, 3})
    @patch("probe_pressure.os.getpriority", return_value=0)
    @patch("probe_pressure.sp.Popen")
    def test_lower_only_the_pinned_child_before_ffmpeg_starts(self, popen, priority, affinity):
        with patch("probe_pressure.wait_for"), patch("probe_pressure.stop"), ExitStack() as stack:
            row = priority_cases()[2]
            prepare(row, stack, Path("."))
            self.assertEqual(popen.call_args.args[0][:7], ["taskset", "-c", "2", "nice", "-n", "10", "ffmpeg"])
            for changes in (dict(worker_nice=19), dict(encoder_nice=-1), dict(encoder_nice=False),
                            dict(encoder_nice=20), dict(mode="idle"), dict(mode="separate")):
                with self.assertRaisesRegex(ValueError, "encoder priority"):
                    prepare(dict(row, **changes), stack, Path("."))
            priority.return_value = 1
            with self.assertRaisesRegex(ValueError, "encoder priority"):
                prepare(row, stack, Path("."))
            popen.assert_called_once()

    def test_check_each_encoder_thread_including_idle_helpers(self):
        encoder = Mock(pid=100)
        encoder.poll.return_value = None
        tasks = [Path("100"), Path("103")]
        with (patch("worker_trace_pair.os.getpriority", return_value=10) as nice,
              patch("worker_trace_pair.os.sched_getscheduler", return_value=0) as scheduler):
            check_encoder_nice(encoder, tasks, 10)
            for invalid in ([], tasks[1:]):
                with self.assertRaises(ValueError):
                    check_encoder_nice(encoder, invalid, 10)
            nice.side_effect = lambda _, tid: 10 if tid == 100 else 0
            with self.assertRaisesRegex(ValueError, "priority"):
                check_encoder_nice(encoder, tasks, 10)
            nice.side_effect = None
            scheduler.side_effect = lambda tid: int(tid != 100)
            with self.assertRaisesRegex(ValueError, "policy"):
                check_encoder_nice(encoder, tasks, 10)

    def test_encoder_setting_does_not_relax_worker_check(self):
        probe, encoder = Mock(pid=100), Mock(pid=200)
        probe.poll.return_value = encoder.poll.return_value = None
        path = "/proc/100/task/101/schedstat"
        values = {100: 0, 101: 0, 200: 19}
        with (patch("worker_trace_pair.worker", return_value=path),
              patch("worker_trace_pair.os.getpriority", side_effect=lambda _, tid: values[tid]),
              patch("worker_trace_pair.os.sched_getscheduler", return_value=0)):
            capture_nice(probe, path, encoder, 0, encoder_nice=19)
            with self.assertRaisesRegex(ValueError, "policy"):
                capture_nice(probe, path, encoder, 0)
            values[101] = 19
            with self.assertRaisesRegex(ValueError, "capture priority"):
                capture_nice(probe, path, encoder, 0, encoder_nice=19)
