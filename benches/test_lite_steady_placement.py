import unittest

from lite_steady import INPUTS, run
from lite_steady_placement import compare, order


def take(mode, n):
    return dict(stage="complete", attempt=4, worker_nice=19, mode=mode, capture_cpu=2,
                encoder_cpu=2 if mode == "shared" else 3, encoder_frames=40, lite_steady=512,
                trace=True, tones=True, restart=False,
                schedule=dict(worker=dict(elapsed_ns=1_000_000*n, wait_ns=50_000),
                              xruns=dict(within=[n, 2*n], across=[0, n], skipped=[n, 0])),
                inputs={k: dict(missing=i*n) for i, k in enumerate(INPUTS)},
                decoded=dict(tone_path={k: dict(aac=n) for k in INPUTS}))


class Placement(unittest.TestCase):
    def test_mirror_order_and_subtract_normalized_wait_after_matching(self):
        self.assertEqual([order(i)[0] for i in range(3, 7)], ["shared", "separate", "shared", "separate"])
        pair = [take("separate", 1), take("shared", 2)]
        self.assertEqual(compare(4, pair), dict(xruns=[2, 3], missing=[0, 1], weak=[1, 1], wait_ms_per_s=-25))
        with self.assertRaises(ValueError):
            compare(4, pair[::-1])

    def test_reject_changed_placement_priority_or_missing_load(self):
        for change in (dict(worker_nice=0), dict(capture_cpu=4), dict(encoder_cpu=2), dict(encoder_frames=0),
                       dict(attempt=5), dict(stage="steady-driver"), dict(tones=False)):
            with self.assertRaises(ValueError):
                compare(4, [dict(take("separate", 1), **change), take("shared", 2)])
        with self.assertRaises(ValueError):
            run(None, None, 512, trace=True, separate_encoder=True)
        with self.assertRaises(ValueError):
            run(None, None, 512, trace=True, pressure=3, separate_encoder=1)

    def test_cannot_change_driver_assignment_within_pair(self):
        pair = [dict(take("separate", 1), second_driver="system"), take("shared", 2)]
        with self.assertRaises(ValueError):
            compare(4, pair)
        pair[1]["second_driver"] = "system"
        self.assertEqual(compare(4, pair)["xruns"], [2, 3])
        for route in ("both", "shared", False):
            with self.assertRaises(ValueError):
                run(None, None, 512, trace=True, pressure=4, second_driver=route)

    def test_quanta_and_modal_steps_must_match_the_assigned_source(self):
        from lite_steady import check_periods

        row = dict(lite_steady=512, second_driver="system", second_period=128)
        primary = dict(quanta=[512], step_frames=512, other_steps=1, cycles=8)
        secondary = dict(quanta=[128], step_frames=128, other_steps=2, cycles=7)
        check_periods(row, dict(system=secondary, microphone=primary))
        for bad in (primary, dict(secondary, quanta=[128, 512]), dict(secondary, step_frames=512),
                    dict(secondary, other_steps=3)):
            with self.assertRaises(ValueError):
                check_periods(row, dict(system=bad, microphone=primary))
        for driver, period in [(None, 128), ("system", 256), ("microphone", 128.0)]:
            with self.assertRaises(ValueError):
                run(None, None, 512, trace=True, pressure=3, second_driver=driver, second_period=period)

    def test_inherited_load_never_pins_the_worker(self):
        from pathlib import Path
        from unittest.mock import patch
        from pipewire_retry_recording import pressure_placement

        path = Path("/proc/101/task/102/schedstat")
        load = ((1, 1), None, None)
        with (patch.object(Path, "read_bytes", return_value=b"pipewire-audio\n"),
              patch("os.sched_getaffinity", return_value={1, 2}) as affinity,
              patch("os.sched_setaffinity") as pin):
            self.assertEqual(pressure_placement(path, load, apply=True, pin=False), {1, 2})
            affinity.side_effect = [{1, 2}, {1, 2}, {1}]
            with self.assertRaises(ValueError):
                pressure_placement(path, load, pin=False)
            pin.assert_not_called()

    def test_default_worker_pair_reverses_order_and_checks_load(self):
        from unittest.mock import patch
        from lite_steady_placement import inherited_pair

        def trial(*args, inherited_load, pressure, **kwargs):
            row = dict(mode="inherited", attempt=pressure, worker_nice=0, stage="complete",
                       second_driver="system", second_period=128, capture_cpu=None, capture_cpus=[4, 6],
                       inherited_load=inherited_load, encoder_cpu=None)
            if inherited_load == "active":
                row.update(encoder_frames=120, encoder_cpu=4 if pressure == 3 else 6)
            return row

        with patch("lite_steady_placement.run", side_effect=trial):
            active, idle = inherited_pair(None, None, 3, "system")
            pair = inherited_pair(None, None, 6, "system")
            self.assertEqual([r["encoder_cpu"] for r in pair], [None, 6])
        for bad in (dict(capture_cpus=[4, 5]), dict(encoder_cpu=6), dict(encoder_frames=0),
                    dict(capture_cpu=4), dict(worker_nice=19)):
            with patch("lite_steady_placement.run", side_effect=[dict(active, **bad), idle]):
                with self.assertRaises(ValueError):
                    inherited_pair(None, None, 3, "system")
        for bad in (dict(pressure=5), dict(pressure=6, separate_encoder=True), dict(pressure=3, pause_encoder=True)):
            with self.assertRaises(ValueError):
                run(None, None, 512, trace=True, wide=True, inherited_load="idle", **bad)

    def test_sustained_mask_comparison_requires_matching_allowed_cpus_and_encoder(self):
        from unittest.mock import patch
        from lite_steady_placement import affinity_pair, period_pair

        def trial(*args, pressure, inherited_load, **options):
            cpu = 4 if pressure == 3 else 6
            active = inherited_load == "active"
            row = take("inherited" if active else "shared", 18000)
            row.update(allowed_cpus=[4, 6], capture_cpus=[4, 6], capture_cpu=None if active else cpu,
                       worker_nice=0, encoder_cpu=cpu, attempt=pressure, pause_encoder=False,
                       encoder=dict(inner_ns=18_001_000_000, cpu_ns=15_000_000_000), **options)
            return row

        with patch("lite_steady_placement.run", side_effect=trial):
            a, b = affinity_pair(None, None, 3, "system")
            self.assertEqual([a["capture_cpu"], b["capture_cpu"]], [4, None])
            pair = affinity_pair(None, None, 6, "microphone")
            self.assertEqual([r["capture_cpu"] for r in pair], [None, 6])
            x, y = period_pair(None, None, 3, "system")
            self.assertEqual([x["second_period"], y["second_period"]], [128, 512])
            pair = period_pair(None, None, 6, "microphone")
            self.assertEqual([r["second_period"] for r in pair], [512, 128])
            self.assertEqual([r["capture_cpu"] for r in pair], [6, 6])
            for attempt, periods in [(3, [128, 512]), (6, [512, 128])]:
                pair = period_pair(None, None, attempt, "system", inherited=True)
                self.assertEqual([r["second_period"] for r in pair], periods)
                self.assertEqual([r["capture_cpu"] for r in pair], [None, None])
                self.assertTrue(all(r["mode"] == "inherited" for r in pair))
        for invalid in (1, "shared", None):
            with self.assertRaises(ValueError):
                period_pair(None, None, 3, "system", inherited=invalid)
        for bad in (dict(capture_cpus=[4]), dict(capture_cpu=6), dict(mode="shared")):
            with patch("lite_steady_placement.run", side_effect=[pair[0], dict(pair[1], **bad)]):
                with self.assertRaises(ValueError):
                    period_pair(None, None, 6, "system", inherited=True)
        for bad in (dict(second_period=128), dict(second_driver="microphone"), dict(lite_steady=128),
                    dict(mode="inherited"), dict(wide=False), dict(tones=False)):
            with patch("lite_steady_placement.run", side_effect=[x, dict(y, **bad)]):
                with self.assertRaises(ValueError):
                    period_pair(None, None, 3, "system")
        for bad in (dict(allowed_cpus=[4, 5], capture_cpus=[4, 5]), dict(capture_cpus=[4]),
                    dict(encoder_nice=10), dict(capture_cpu=4), dict(encoder_cpu=6),
                    dict(encoder=dict(inner_ns=17_999_999_999, cpu_ns=100)), dict(encoder_frames=0)):
            with patch("lite_steady_placement.run", side_effect=[a, dict(b, **bad)]):
                with self.assertRaises(ValueError):
                    affinity_pair(None, None, 3, "system")
        for load, nice in (("idle", 0), ("active", 10)):
            with self.assertRaises(ValueError):
                run(None, None, 512, pressure=3, trace=True, tones=True, second_driver="system",
                    second_period=128, wide=True, sustained=True, encoder_nice=nice, inherited_load=load)
