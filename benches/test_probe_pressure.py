import unittest

from probe_pressure import cases, pressure_edges, pressure_totals
from worker_trace_pair import placement


class TraceLimits(unittest.TestCase):
    @staticmethod
    def report(runs, system=1, mic=0):
        rows = [f"Shared mix trace: {min(runs, 64)} intervals, {max(0, runs-64)} omitted",
                f"Both inputs missing: {runs*480} stereo frames",
                "Longest shared gap: 480 stereo frames from 480 at 48000 Hz"]
        rows.extend(f"Shared mix gap: {i} starts {480+i*960} for 480 frames" for i in range(min(runs, 64)))
        for name, n in (("system", system), ("microphone", mic)):
            rows.extend([f"{name} input: 300 packets, forward gaps {n}, widest 480 frames,",
                         f"{name} gap trace: {min(n,64)} intervals, {max(0,n-64)} omitted",
                         f"{name} missing frames: expired 0, holes {runs*480}, underrun 0"])
            rows.extend(f"{name} gap position: {i} starts {480+i*960} for 480 frames" for i in range(min(n,64)))
        return "\n".join(rows)

    def test_last_complete_and_first_omitted_run(self):
        from probe_pressure import trace_limits
        self.assertIsNone(trace_limits(self.report(64, 64, 64)))
        limits = trace_limits(self.report(65, 66, 2))
        self.assertEqual(limits["shared"], dict(retained=64, omitted=1, omitted_frames=480, frames=31200))
        self.assertEqual(limits["system"]["omitted"], 2)
        self.assertEqual(limits["microphone"]["omitted"], 0)

    def test_one_truncated_track_blocks_frame_attribution(self):
        from unittest.mock import patch
        from probe_pressure import require_complete_trace

        row = {"worker": {"wait_ns": 7}}

        def observe(records, lower, upper, nodes, options):
            options["drivers"] = {"system": {"xruns": 4}, "microphone": {"xruns": 5}}

        with patch("probe_pressure.verify", side_effect=observe):
            with self.assertRaisesRegex(ValueError, "omitted gap"):
                require_complete_trace(self.report(2, 0, 66), row, [], 1, 2, {})
        self.assertEqual(row["stage"], "trace-limit")
        self.assertEqual(row["trace_limit"]["microphone"]["omitted"], 2)
        self.assertEqual(row["aggregate_profiles"]["system"]["xruns"], 4)
        self.assertEqual(row["worker"]["wait_ns"], 7)
        self.assertNotIn("shared_scheduling", row)

    def test_inconsistent_prefix_or_totals_are_not_accepted(self):
        from probe_pressure import trace_limits
        report = self.report(65, 65, 65)
        for bad in (report.replace("31200 stereo", "30720 stereo"),
                    report.replace("holes 31200", "holes 31199"),
                    report.replace("forward gaps 65", "forward gaps 66"),
                    report.replace("gap position: 1 ", "gap position: 0 "),
                    report.replace("Shared mix gap: 0 ", "Shared mix gap: 2 ")):
            with self.assertRaises(ValueError):
                trace_limits(bad)

    def pulses(self, runs=65, *, rejected=False):
        missing = runs * 480
        rows = [self.report(runs, system=65, mic=2)]
        for name in ("system", "microphone"):
            rows.append(f"{name}: {144000-missing}/144000 aligned frames, missing {missing}")
            rows.append(f"{name} mix losses: unavailable")
        for i, frames in enumerate((min(missing, 24000), max(0, missing-24000), 0)):
            if rejected:
                line = (f"Rejected pulse second {i}: system missing {frames}, markers {int(i>0)}, "
                        f"microphone missing {frames}, markers 1")
            else:
                line = f"Pulse second {i}: system missing {frames}, microphone missing {frames}"
            rows.append(line + f", both missing {frames}")
        return "\n".join(rows)

    def test_overflow_keeps_measured_seconds_and_driver_deltas_without_assigning_frames(self):
        from probe_pressure import require_complete_trace

        records = []
        nodes = {"Dummy-Driver": (3,), "ruststudio-system": (4,), "ruststudio-mic": (5,)}
        for i in range(3):
            records.extend([dict(type="clock", id=3, nsec=10000000*(i+1), rate="1/48000", duration=480),
                            dict(type="driver", id=3),
                            dict(type="follower", id=4, name="ruststudio-system", xrun_count=20+2*i),
                            dict(type="follower", id=5, name="ruststudio-mic", xrun_count=10+3*i)])
        for rejected in (False, True):
            row = dict(event="pulses", exit=int(rejected))
            with self.assertRaisesRegex(ValueError, "omitted gap"):
                require_complete_trace(self.pulses(rejected=rejected), row, records, 10000000, 30000000, nodes)
            self.assertEqual(row["stage"], "trace-limit")
            self.assertEqual([row["aggregate_profiles"][key]["xruns"] for key in ("system", "microphone")], [4, 6])
            pulse = row["aggregate_pulses"]
            self.assertEqual(pulse["trace"], "rejected" if rejected else "regular")
            self.assertEqual(pulse["any_missing"], 31200)
            self.assertEqual(pulse["retained_shared_by_second"], [24000, 6720, 0])
            self.assertEqual(pulse["omitted_shared_by_second"], [0, 480, 0])
            self.assertEqual(pulse["missing_by_second"][1], dict(system=7200, microphone=7200, both=7200))
            if rejected:
                self.assertEqual(pulse["markers_by_second"][0], dict(system=0, microphone=1))
            self.assertFalse({"offsets", "window", "shared_scheduling"} & row.keys())

    def test_one_input_overflow_keeps_complete_shared_counts(self):
        from probe_pressure import limited_pulse_counts, trace_limits

        text = self.pulses(2)
        counts = limited_pulse_counts(text, trace_limits(text), 0)
        self.assertEqual(counts["retained_shared_by_second"], [960, 0, 0])
        self.assertEqual(counts["omitted_shared_by_second"], [0, 0, 0])

    def test_overflow_does_not_hide_corrupt_counts(self):
        from probe_pressure import limited_pulse_counts, trace_limits

        text = self.pulses()
        rejected = self.pulses(rejected=True)
        # Both variants preserve all totals but change the already observed prefix.
        earlier = text.replace("missing 24000", "missing 24001").replace("missing 7200", "missing 7199")
        later = text.replace("missing 24000", "missing 23999").replace("missing 7200", "missing 7201")
        for bad, code in [(earlier, 0), (later, 0), (text, 1), (rejected, 0),
                          (text.replace("112800/", "112799/"), 0),
                          (text.replace(", both missing 0", ""), 0),
                          (text.replace("Pulse second 1", "Pulse second 2"), 0),
                          (text.replace("system missing 7200", "system missing 7201"), 0),
                          (rejected.replace("markers 1", "markers 100"), 1),
                          (rejected+"\nPulse pair 0: system 24000, microphone 24000", 1)]:
            with self.subTest(code=code, trace=bad[-240:]), self.assertRaises(ValueError):
                limited_pulse_counts(bad, trace_limits(bad), code)

    def test_overflow_checks_the_larger_probe_profile_without_assigning_edges(self):
        from probe_pressure import require_complete_trace, TraceLimit

        nodes = {"Dummy-Driver": (3,), "ruststudio-system": (4,), "ruststudio-mic": (5,)}
        records = []
        for i, n in enumerate((3, 5, 8, 8, 13)):
            records.extend([dict(type="clock", id=3, nsec=10000000*(i+1), rate="1/48000", duration=480),
                            dict(type="driver", id=3),
                            dict(type="follower", id=4, name="ruststudio-system", xrun_count=n),
                            dict(type="follower", id=5, name="ruststudio-mic", xrun_count=1)])

        def inspect(row, span):
            require_complete_trace(self.pulses(), row, records, 20000000, 40000000, nodes, probe_window=span)

        row = dict(event="pulses", exit=0)
        with self.assertRaises(TraceLimit):
            inspect(row, (10000000, 50000000))
        self.assertEqual(row["aggregate_profiles"]["system"]["xruns"], 3)
        self.assertEqual(row["aggregate_probe_profiles"]["system"]["xruns"], 10)
        self.assertEqual(row["aggregate_probe_profiles"]["microphone"]["xruns"], 0)
        self.assertEqual([g["xruns"] for g in row["xrun_intervals"]["system"].values()], [0, 2, 3, 5, 0])
        with self.assertRaisesRegex(ValueError, "outside probe"):
            inspect({}, (21000000, 50000000))
        records[-2]["xrun_count"] = 1
        invalid = dict(event="pulses", exit=0)
        with self.assertRaisesRegex(ValueError, "nonmonotonic"):
            inspect(invalid, (10000000, 50000000))
        self.assertIn("aggregate_pulses", invalid)
        self.assertNotIn("aggregate_probe_profiles", invalid)

    def test_only_validated_overflows_are_accepted_by_the_limit_experiment(self):
        from unittest.mock import patch
        import probe_pressure_limits as experiment
        from probe_pressure import TraceLimit

        rows = experiment.cases()
        settings = [(r["pressure_quantum"], r["worker_nice"]) for r in rows]
        self.assertEqual(set(settings[:6]), {(q, n) for q in (128, 256, 512) for n in (0, 19)})
        self.assertEqual(settings[:6], settings[6:][::-1])
        row = dict(rows[1], stage="trace-limit", aggregate_pulses={"any_missing": 480})
        for key in ("aggregate_profiles", "aggregate_probe_profiles"):
            row[key] = {name: dict(quanta=[512], driver=1, xruns=2) for name in ("system", "microphone")}
        with patch.object(experiment, "trial", side_effect=TraceLimit()):
            experiment.observe(None, row)
            self.assertEqual(row["worker_xruns"], dict(system=2, microphone=2))
            with self.assertRaisesRegex(ValueError, "overflow evidence"):
                experiment.observe(None, dict(row, offsets=[0, 0, 0]))
            with self.assertRaisesRegex(ValueError, "interval mismatch"):
                experiment.observe(None, dict(row, pressure_quantum=256))
        with patch.object(experiment, "trial", side_effect=ValueError("bad prefix")):
            with self.assertRaisesRegex(ValueError, "bad prefix"):
                experiment.observe(None, row)

    def test_boundary_rises_are_not_charged_to_either_neighbor(self):
        from probe_pressure import counter_timeline, xrun_intervals

        # Both worker endpoints are inclusive. Other rises can straddle
        # either endpoint even when no profiler records were dropped.
        cycles = [dict(stamp=i*10000000, duration=480, inputs={"mic": value})
                  for i, value in enumerate((4, 6, 9, 14, 21, 32, 45))]
        changes = counter_timeline(cycles, "mic", [], [], 41)["changes"]
        groups = xrun_intervals(cycles, changes, 20000000, 40000000, 12, 41)
        self.assertEqual({k: g["xruns"] for k, g in groups.items()},
                         dict(before=2, entry=3, worker=12, exit=11, after=13))
        self.assertEqual(sum(g["unpaired"] for g in groups.values()), 0)
        self.assertNotIn("stamp", str(groups))
        for lower, upper, worker, probe in [(4, 4, 0, 41), (20000000, 40000000, 13, 41),
                                            (20000000, 40000000, 12, 42)]:
            with self.assertRaises(ValueError):
                xrun_intervals(cycles, changes, lower, upper, worker, probe)

    def test_missing_follower_at_edges_preserves_only_unpaired_increments(self):
        from probe_pressure import counter_timeline, xrun_intervals

        cycles = [dict(stamp=i*10000000, duration=480, inputs={} if value is None else {"mic": value})
                  for i, value in enumerate((1, None, 4, None, 6, None, 13))]
        changes = counter_timeline(cycles, "mic", [], [], 12)["changes"]
        groups = xrun_intervals(cycles, changes, 10000000, 50000000, 2, 12)
        for key, count in (("entry", 3), ("worker", 2), ("exit", 7)):
            self.assertEqual(groups[key], dict(xruns=count, unpaired=count))
        with self.assertRaisesRegex(ValueError, "entire worker"):
            xrun_intervals(cycles, changes, 21000000, 39000000, 0, 12)

    def test_only_explicit_pressure_rejections_reach_the_limit_diagnostic(self):
        from probe_relink import rejected_pressure_exit

        message = "Incomplete or ambiguous pulse train. Supply one shared pulse."
        row = dict(event="pulses", stall="pressure", worker_nice=0)
        self.assertFalse(rejected_pressure_exit(row, 1, message))
        self.assertTrue(rejected_pressure_exit(dict(row, worker_nice=19), 1, message))
        row["pressure_quantum"] = 128
        self.assertTrue(rejected_pressure_exit(row, 1, message))
        for code, error in [(1, "device disconnected"), (2, message), (0, message), (1, "panicked at " + message)]:
            self.assertFalse(rejected_pressure_exit(row, code, error))
        self.assertFalse(rejected_pressure_exit(dict(row, event="repeat"), 1, message))

    def test_normal_rejection_retains_evidence_but_never_becomes_a_control(self):
        from probe_pressure_limits import calibration_result, is_control

        for stage, key in (("complete", "window"), ("trace-limit", "aggregate_pulses")):
            row = dict(stage=stage, worker_nice=0, exit=1, worker_xruns=dict(system=3, microphone=5))
            row[key] = dict(trace="rejected")
            with self.assertRaisesRegex(ValueError, "normal-priority"):
                calibration_result(row)
            self.assertEqual(row["calibration"], "rejected")
            self.assertEqual(row["worker_xruns"]["microphone"], 5)
            calibration_result(row, observe_rejections=True)
            self.assertFalse(is_control(row))
            for bad in (dict(row, offsets=[0, 0, 0]), dict(row, exit=0), dict(row, exit=2)):
                with self.assertRaisesRegex(ValueError, "inconsistent"):
                    calibration_result(bad, observe_rejections=True)
            row.update(exit=0)
            row[key] = dict(trace="regular")
            calibration_result(row)
            self.assertEqual(is_control(row), stage == "complete")


class ConnectedPressure(unittest.TestCase):
    def test_pinned_request_pairs(self):
        from probe_pressure import periods

        rows = periods()
        pairs = [(r["capture_frames"], r["worker_nice"]) for r in rows]
        self.assertEqual(set(pairs[:6]), {(n, nice) for n in (960, 1024, 2048) for nice in (0, 19)})
        self.assertEqual(pairs[6:], pairs[:6][::-1])
        self.assertTrue(all(r["fixed"] and r["trace_fixed"] and r["mode"] == "shared" for r in rows))

    def test_cpu_roles_reverse_between_blocks(self):
        rows = cases()
        self.assertEqual(len(rows), 8)
        for a, b in zip(rows[:4], rows[:3:-1], strict=True):
            self.assertEqual((a["mode"], a["worker_nice"]), (b["mode"], b["worker_nice"]))
            for row, cpu in ((a, 1), (b, 3)):
                mode = row["mode"]
                self.assertIsNone(row["cut"])
                if mode != "idle":
                    self.assertEqual(placement({1, 3}, mode, row["attempt"]),
                                     (cpu, cpu if mode == "shared" else 4-cpu))

    def setUp(self):
        self.output = """system gap position: 0 starts 20 for 480 frames
system gap cycles: 480 to 1440, missing 480 input frames
system gap native: 0 packet 4 driver 960, available 0 to 0, discontinuity false to true, reasons none to empty_sized, empty 1 chunks 480 frames at 0
system gap buffer: 0 prior 480 frames held 40 ns, next dequeue 20000000 ns after return
system gap handoff: 0 prior producer 5 ns consumer 10 ns, next held 40 ns producer 6 ns consumer 20 ns
system gap dispatch: 0 elapsed 20000000 ns, CPU 100 ns, runnable wait 18000000 ns, timeslices 2"""
        self.cycles = [dict(stamp=n*10_000_000, duration=480, inputs={"ruststudio-system": int(n == 3)})
                       for n in (1, 2, 3)]

    def read(self):
        return pressure_edges(self.output, "system", dict(jumps=1), self.cycles, {20, 21, 600})

    def test_detector_point_joins_only_a_unique_half_open_gap(self):
        from probe_pressure import locate_gap

        (edge,), _ = self.read()
        self.assertEqual(locate_gap([edge], 19), dict(status="unmatched"))
        self.assertEqual(locate_gap([edge], 500), dict(status="unmatched"))
        self.assertEqual(locate_gap([edge, edge], 21), dict(status="ambiguous"))
        self.assertEqual(locate_gap([dict(edge, start=-10)], 0)["offset"], 10)
        for wait, expected in [(None, None), (0, False), (9_999_999, False), (10_000_000, True)]:
            gap = locate_gap([dict(edge, wait_ns=wait)], 499)
            self.assertIs(gap["waited_period"], expected)

    def test_detector_cycle_visibility_and_empty_are_independent(self):
        # One 480-frame gap split across unequal cycles. The declaration
        # ends and the follower reappears at different positions.
        self.cycles[1].update(duration=192, inputs={})
        self.cycles.insert(2, dict(stamp=24_000_000, duration=288, inputs={"ruststudio-system": 0}))
        output = self.output.replace("480 frames at 0", "200 frames at 0")
        points = {n: dict(missing=n) for n in (20, 211, 212, 219, 220, 499)}
        pressure_edges(output, "system", dict(jumps=1), self.cycles, set(), boundaries=points)
        for n, point in points.items():
            gap = point["gap"]
            self.assertEqual(gap["cycle"]["visible"], n >= 212)
            self.assertEqual(gap["cycle"]["start"], 192 if n >= 212 else 0)
            self.assertEqual(gap["declared_empty"], n < 220)
            self.assertEqual((gap["wait_ns"], gap["xrun_delta"]), (18_000_000, 1))

    def test_unavailable_profile_keeps_the_independent_wait(self):
        points = {"reset": dict(missing=20)}
        for output, cycles, aligned, delta in (
                (self.output, self.cycles[1:], None, None),
                (self.output.replace("driver 960", "driver unknown"), self.cycles, False, 1)):
            pressure_edges(output, "system", dict(jumps=1), cycles, {20}, boundaries=points)
            gap = points["reset"]["gap"]
            self.assertNotIn("cycle", gap)
            self.assertIs(gap["aligned"], aligned)
            self.assertEqual((gap["wait_ns"], gap["xrun_delta"]), (18_000_000, delta))

    def test_joint_loss_partitions_missing_positions_and_separates_clocks(self):
        from probe_pressure import joint_loss

        def edge(delta, wait):
            return dict(prior_frames=480, wait_ns=wait, xrun_delta=delta, aligned=True)

        owners = {0: None, 2: 0, 3: 1, 4: 2, 5: 2, 6: 3}
        clocks = [(10, 20), (20, 30), (30, 40), (40, 50)]
        left = [dict(aligned=False), edge(1, 0), edge(2, 10_000_000), edge(None, None)]
        right = [edge(0, 1), edge(1, 0), edge(0, 9_999_999), edge(0, 0)]
        links = dict(system=(owners, clocks, left),
                     microphone=(owners.copy(), [clocks[0], (21, 30), *clocks[2:]], right))
        result = joint_loss(set(range(7)), links)
        self.assertEqual(result.pop("groups"), [
            dict(xruns=["rise", "flat"], waits=["long", "short"], frames=2),
            dict(xruns=["unknown", "flat"], waits=["unknown", "zero"], frames=1)])
        self.assertEqual(result, dict(ambiguous=1, unmatched=1, unaligned=1, different_cycles=1, paired=3))

    def test_group_duplicate_positions_are_never_credited_twice(self):
        from probe_pressure import joint_loss

        links = {}
        for name in ("system", "microphone"):
            text = self.output.replace("system", name)
            cycles = [dict(c, inputs={"ruststudio-system": 0, "ruststudio-mic": 0}) for c in self.cycles]
            pressure_edges(text, name, dict(jumps=1), cycles, {19, 20, 499, 500}, links=links)
        result = joint_loss({19, 20, 499, 500}, links)
        self.assertEqual((result["paired"], result["unmatched"]), (2, 2))
        self.assertEqual(result["groups"], [dict(xruns=["flat", "flat"], waits=["long", "long"], frames=2)])
        self.assertEqual(joint_loss(set(), links)["groups"], [])

    def test_full_span_keeps_worker_evidence_and_restores_only_observed_counters(self):
        from probe_pressure import compare_windows

        (outer,), _ = self.read()
        self.cycles.pop(0)
        (inner,), _ = self.read()
        self.assertEqual(compare_windows([inner], [outer]), dict(new_intervals=1, outside=0, mismatched=0))
        self.assertIsNone(inner["xrun_delta"])
        self.assertEqual(compare_windows([inner], [inner])["outside"], 2)
        self.assertEqual(compare_windows([inner], [dict(outer, aligned=False)])["mismatched"], 2)
        for other in (inner, dict(outer, wait_ns=None), dict(outer, xrun_delta=0),
                      dict(outer, start=21), dict(outer, shared=1)):
            with self.assertRaises(ValueError):
                compare_windows([outer], [other])
        with self.assertRaises(ValueError):
            compare_windows([inner], [])

    def test_aligned_gap_and_independent_mixer_loss(self):
        (edge,), shared = self.read()
        self.assertEqual(edge["coverage"]["visible_empty"], 480)
        self.assertEqual((edge["xrun_delta"], edge["wait_ns"]), (1, 18_000_000))
        self.assertEqual(shared, dict(rise=2, ambiguous=0, unmatched=1))

    def test_no_counter_inference_across_window_or_absent_endpoint(self):
        self.cycles[0]["inputs"].clear()
        (edge,), shared = self.read()
        self.assertIsNone(edge["xrun_delta"])
        self.assertEqual(shared["unknown"], 2)
        self.cycles.pop(0)
        (edge,), _ = self.read()
        self.assertEqual(edge["window"], "unmatched")
        self.assertNotIn("coverage", edge)

    def test_missing_clock_is_not_a_missing_follower(self):
        self.cycles.pop(1)
        with self.assertRaises(ValueError):
            self.read()

    def test_totals_separate_the_visibility_of_frames_from_counter_availability(self):
        (edge,), _ = self.read()
        self.assertTrue(edge["aligned"])
        groups = pressure_totals([edge, dict(edge, empty="none", wait_ns=10_000_000),
                                  dict(edge, xrun_delta=0, empty="untraced", absent=120, wait_ns=None),
                                  dict(edge, xrun_delta=None, aligned=False)])
        rise = groups["rise"]
        self.assertEqual((rise["frames"], rise["visible_plain"], rise["visible_declared"]), (960, 480, 480))
        self.assertEqual((rise["long_waits"], rise["waits"]), (2, 2))
        flat = groups["flat"]
        self.assertEqual((flat["waits"], flat["visible_uncertain"], flat["absent"]), (0, 360, 120))
        self.assertEqual(groups["unknown"]["unaligned"], 480)
        for bad in (dict(absent=481), dict(absent=1)):
            with self.assertRaises(ValueError):
                pressure_totals([dict(edge, **bad)])

    def test_missing_driver_position_retains_xrun_without_inferred_visibility(self):
        self.output = self.output.replace("driver 960", "driver unknown")
        group = pressure_totals(self.read()[0])["rise"]
        self.assertEqual((group["unaligned"], group["visible_declared"]), (480, 0))
        self.assertEqual(pressure_totals([]), {})


class CounterTimeline(unittest.TestCase):
    def timeline(self, values, pairs, total, *, skip=False):
        from probe_pressure import counter_timeline

        cycles = [dict(stamp=(i + int(skip and i > 0))*10_000_000, duration=480,
                       inputs={} if n is None else {"mic": n}) for i, n in enumerate(values)]
        edges = [dict(window="unmatched" if left < 0 else "matched") for left, _ in pairs]
        return counter_timeline(cycles, "mic", pairs, edges, total)

    def test_assign_each_rise_once_and_keep_overlaps(self):
        result = self.timeline([8, 9, 11, 11, 14, 15],
                               [(480, 960), (960, 1920), (1440, 1920), (-480, 0)], 7)
        self.assertEqual(result["spans"], [[1, 2], [2, 4], [3, 4], None])
        self.assertEqual(result["changes"], [
            dict(start=0, end=1, frames=480, delta=1, gaps=[]),
            dict(start=1, end=2, frames=480, delta=2, gaps=[0]),
            dict(start=3, end=4, frames=480, delta=3, gaps=[1, 2]),
            dict(start=4, end=5, frames=480, delta=1, gaps=[])])

    def test_absence_and_clock_skip_keep_unassigned_increments(self):
        missing = self.timeline([4, None, 10, 11], [(0, 1440)], 7)
        self.assertEqual(missing["changes"][0], dict(start=0, end=2, frames=960, delta=6, gaps=None))
        self.assertEqual(missing["changes"][1]["gaps"], [0])
        skipped = self.timeline([1, 3], [], 2, skip=True)
        self.assertIsNone(skipped["changes"][0]["gaps"])
        self.assertEqual(self.timeline([None, 9, 9, None], [], 0)["changes"], [])

    def test_reject_changed_totals_resets_and_impossible_endpoints(self):
        for values, pairs, total in [([1, 2], [], 3), ([4, None, 1], [], 0),
                                     ([1, 2], [(0, 960)], 1), ([1, 2], [(480, 0)], 1)]:
            with self.assertRaises(ValueError):
                self.timeline(values, pairs, total)
