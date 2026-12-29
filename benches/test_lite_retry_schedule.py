"""Regression tests for the isolated two-interruption Lite benchmark."""
from copy import deepcopy
import unittest

from lite_retry_schedule import (capture_phases, channel_recovery, check_relink, compare_zero_tail,
                                 copied_return, match_return, pair_schedules, pressure_case, pressure_report,
                                 read_attempts, tone_overlap)


def observation(base, serial, wait):
    # Reuse the two numeric node IDs, as a new client on the same server may do.
    graph = {"Dummy-Driver": (1, 11), "ruststudio-system": (2, serial), "ruststudio-mic": (3, serial+1)}
    points = [(base+t, base+t+1, (i*10, wait*i, i)) for i, t in enumerate((0, 50, 70, 120))]
    return graph, points


def profile(base, initial):
    for i in range(12):
        yield dict(type="info", count=i)
        yield dict(type="clock", nsec=base+5+i*10, rate="1/48000", duration=480, id=1)
        yield dict(type="driver", id=1)
        yield dict(type="follower", name="ruststudio-system", id=2, xrun_count=initial+int(i >= 5))
        if i < 6 or i in (8, 10, 11):
            yield dict(type="follower", name="ruststudio-mic", id=3,
                       xrun_count=initial+int(i >= 3)+2*int(i >= 8))


def report(total, start):
    length = total-start
    return (f"Lite copied Published mix (48000 Hz, end excluded): 0..46400 of {total} stereo frames, "
            f"{total-46400} after the published range\n"
            "Lite copied Before final gap  ·  Microphone  ·  left 480, right 0 consecutive zero frames "
            "(48 kHz, capped at 2400, before volume)\n"
            "Interrupted mix (48 kHz, before volume). May include unsaved audio.\n"
            f"Microphone missing {length} frames ({length//48} ms), longest {length//48} ms "
            f"at 00:00:00.{start//48:03}\n"
            f"Interrupted input coverage: {total} mixed, 0 preroll, {length} incomplete, "
            f"longest {length} from {start} at 48000 Hz\n"
            f"Missing through end of mix  ·  System audio 0 frames (0 ms), microphone {length} frames "
            f"({length//48} ms)\n")


class RetrySchedule(unittest.TestCase):
    def setUp(self):
        self.observations = [observation(0, 51, 7), observation(200, 57, 2)]
        self.data = [*profile(0, 45), *profile(200, 0)]

    def test_copied_return_matches_millis_bounds_and_decoded_boundary(self):
        prefix = "Lite copied Both channels after longest one-sided input  ·  Microphone  ·  "
        row = prefix+"50 ms from 00:00:00.100 (mix frame range 4800..7200)"
        self.assertEqual(copied_return(row, 7200), ("confirmed", 4800))
        self.assertEqual(copied_return(prefix+"50 ms not confirmed", 7200), ("unconfirmed", None))
        self.assertEqual(copied_return(row.replace("Microphone", "System audio"), 7200), ("absent", None))
        for bad in (row+"\n"+row, row.replace(".100", ".101"), row.replace("7200", "7199"),
                    row.replace("4800..7200", "4848..7248").replace(".100", ".101")):
            with self.assertRaises(ValueError):
                copied_return(bad, 8000)
        with self.assertRaises(ValueError):
            copied_return(row, 7199)
        for delta in (-480, 0, 480):
            matched = match_return(dict(stereo_return=4800), dict(recovered_at=4800+delta))
            self.assertEqual(matched["decoded_minus_mix"], delta)
        for first in (None, 3840, 5760):
            with self.assertRaises(ValueError):
                match_return(dict(stereo_return=first), dict(recovered_at=4800))

    def test_only_the_disconnected_port_may_change(self):
        system = dict(FL=1, FR=2)
        before = dict(system=system, microphone=dict(FL=3, FR=4))
        during = dict(system=system, microphone=dict(FL=3))
        after = dict(system=system, microphone=dict(FL=3, FR=5))
        check_relink("FR", before, during, after)
        check_relink("FR", before, during, during, sustained=True)
        with self.assertRaises(ValueError):
            check_relink("FR", before, during, after, sustained=True)
        for missing, final in ((before, after), (during, before), (during, dict(after, system=dict(FL=6, FR=2))),
                               (during, dict(after, microphone=dict(FL=7, FR=5)))):
            with self.assertRaises(ValueError):
                check_relink("FR", before, missing, final)

    def test_single_channel_phases_require_a_visible_capture_follower(self):
        graph = self.observations[0][0]
        points = [(t, t+1, (i*10, i, i)) for i, t in enumerate((0, 20, 24, 44, 48, 69, 73, 120))]
        records = list(profile(0, 0))
        records.insert(next(i for i, r in enumerate(records) if r.get("count") == 7),
                       dict(type="follower", name="ruststudio-mic", id=3, xrun_count=1))
        result = capture_phases(records, graph, points)
        self.assertEqual(result["microphone"]["phases"]["single"]["xruns"], 1)
        self.assertEqual(result["worker"]["restored"]["wait_ns"], 1)
        with self.assertRaises(ValueError):
            capture_phases(list(profile(0, 0)), graph, points)

    def test_recovery_uses_whole_windows_outside_the_final_guard(self):
        start = 20*480+79
        def trial(indices, **changes):
            row = dict(gap_start=start, other_mic_loss=0, system_loss=0, zero_frames=dict(left=512, right=0),
                       preceding_frames=dict(microphone_left=[start-(i+1)*480 for i in indices]))
            return dict(row, **changes)

        take = trial([5, 6, 7, 8, 9, 19])
        self.assertEqual(channel_recovery(take, "FL"),
                         dict(side="left", weak_start=2400, recovered_at=4800, weak_windows=5, restored_windows=5))
        with self.assertRaises(ValueError):
            channel_recovery(take, "FR")
        for bad in (trial([]), trial(range(4, 10)), trial(range(5, 11)), trial([5, 6, 7, 9, 10]),
                    dict(take, system_loss=1), dict(take, other_mic_loss=1),
                    dict(take, zero_frames=dict(left=2400, right=0)),
                    dict(take, preceding_frames=dict(take["preceding_frames"], system_right=[79+480*7]))):
            with self.assertRaises(ValueError):
                channel_recovery(bad, "FL")

    def test_sustained_cut_requires_explicit_negative_on_the_matching_take(self):
        line = "Lite copied Both channels after longest one-sided input  ·  Microphone  ·  50 ms not confirmed\n"
        first = "Lite first failure: interrupted\n"+line+report(76800, 33600)
        retry = "Lite second failure: interrupted\n"+report(81600, 38400)
        marker = "Lite finished first attempt.\n"
        a, b = read_attempts(first+marker+retry)
        self.assertEqual([a["return_status"], b["return_status"]], ["unconfirmed", "absent"])
        with self.assertRaises(ValueError):
            read_attempts(line+first+marker+retry)

    def test_sustained_cut_checks_the_last_complete_window_even_at_an_unaligned_end(self):
        start = 15*480+23
        ends = [start-(i+1)*480 for i in range(5, 15)]
        row = dict(gap_start=start, system_loss=0, other_mic_loss=0, stereo_return=None,
                   return_status="unconfirmed", zero_frames=dict(left=0, right=2400),
                   preceding_frames=dict(microphone_right=ends))
        self.assertEqual(channel_recovery(row, "FR", sustained=True),
                         dict(side="right", weak_start=2400, recovered_at=None, weak_windows=10, restored_windows=0))
        for bad in (dict(row, return_status="absent"), dict(row, stereo_return=2400),
                    dict(row, zero_frames=dict(left=480, right=2400)), dict(row, system_loss=1),
                    dict(row, zero_frames=dict(left=0, right=2399)),
                    dict(row, preceding_frames=dict(microphone_right=ends[:-1])),
                    dict(row, preceding_frames=dict(microphone_right=ends, microphone_left=[23]))):
            with self.assertRaises(ValueError):
                channel_recovery(bad, "FR", sustained=True)

    def test_worker_sampling_without_a_relink_has_no_restored_phase(self):
        graph = self.observations[0][0]
        points = [(t, t+1, (i*10, i, i)) for i, t in enumerate((0, 20, 24, 60, 70, 120))]
        trace = capture_phases(list(profile(0, 0)), graph, points)
        self.assertEqual(list(trace["worker"]), ["connected", "unlink", "single", "disconnect", "disconnected"])
        self.assertEqual(trace["microphone"]["phases"]["single"]["visible"], 4)
        self.assertEqual(trace["microphone"]["phases"]["single"]["xruns"], 1)

    def test_pressure_pairs_reverse_on_the_second_cpu(self):
        from worker_trace_pair import placement
        rows = [pressure_case(i) for i in range(1, 7)]
        self.assertEqual([r["mode"] for r in rows], ["idle", "separate", "shared", "shared", "separate", "idle"])
        self.assertEqual([placement({4, 9}, "shared" if r["mode"] == "idle" else r["mode"], r["attempt"])
                          for r in rows], [(4, 4), (4, 9), (4, 4), (9, 9), (9, 4), (9, 9)])
        for pair in (0, 7):
            with self.assertRaises(ValueError):
                pressure_case(pair)

    def test_pressure_checks_both_takes_and_cpu_relationship(self):
        row = dict(mode="shared", capture_cpu=2, encoder_cpu=2, connected_frames=[9, 17])
        self.assertEqual([pressure_report(row, i)["frames"] for i in (1, 2)], [9, 17])
        self.assertEqual(pressure_report(dict(row, mode="separate", encoder_cpu=4), 1)["encoder_cpu"], 4)
        idle = dict(row, mode="idle", encoder_cpu=None, connected_frames=[None, None])
        self.assertIsNone(pressure_report(idle, 1)["frames"])
        for bad in (dict(row, mode="separate"), dict(row, encoder_cpu=4), dict(row, encoder_cpu=None),
                    dict(row, connected_frames=[0, 10]), dict(row, connected_frames=[10, 0]),
                    dict(row, connected_frames=[10]), dict(idle, connected_frames=[0, 0]), dict(idle, encoder_cpu=2)):
            with self.assertRaises(ValueError):
                pressure_report(bad, 1)

    def test_fresh_counters_and_unobserved_edges(self):
        first, second = pair_schedules(self.data, self.observations)
        self.assertEqual([s["worker"]["connected"]["wait_ns"] for s in (first, second)], [7, 2])
        for take in (first, second):
            mic = take["microphone"]
            self.assertEqual(mic["xruns"], 3)
            self.assertEqual(mic["phases"]["connected"]["xruns"], 1)
            self.assertIsNone(mic["phases"]["disconnect"]["xruns"])
            self.assertEqual(mic["phases"]["disconnected"], dict(visible=3, absent=2, edges=1, xruns=0))
            self.assertEqual(mic["unassigned"], 2)
            self.assertEqual(take["system"]["unassigned"], 1)

    def test_skipped_cycle_is_not_a_measured_xrun_edge(self):
        data = deepcopy(self.data)
        for row in data:
            if row["type"] == "info" and row["count"] >= 3:
                row["count"] += 1
        first, _ = pair_schedules(data, self.observations)
        mic = first["microphone"]
        self.assertEqual(mic["skipped_cycles"], 1)
        self.assertEqual(mic["phases"]["connected"]["xruns"], 0)
        self.assertEqual(mic["unassigned"], 3)
        data[5]["count"] = 0
        with self.assertRaises(ValueError):
            pair_schedules(data, self.observations)
        with self.assertRaises(ValueError):
            pair_schedules(self.data[1:], self.observations)

    def test_missing_follower_is_not_a_zero(self):
        data = [r for r in self.data if not (r.get("id") == 3 and r["xrun_count"] == 48)]
        first, _ = pair_schedules(data, self.observations)
        gone = first["microphone"]["phases"]["disconnected"]
        self.assertEqual(gone, dict(visible=0, absent=5, edges=0, xruns=None))

    def test_wrong_graph_stale_node_or_overlapping_worker_windows(self):
        for name in self.observations[0][0]:
            pair = deepcopy(self.observations)
            pair[1][0][name] = (1, 99) if name == "Dummy-Driver" else pair[0][0][name]
            with self.assertRaises(ValueError):
                pair_schedules(self.data, pair)
        with self.assertRaises(ValueError):
            pair_schedules(self.data, self.observations[::-1])

    def test_reject_counter_regression_or_incomplete_playback(self):
        altered = deepcopy(self.data)
        altered[9]["xrun_count"] = 1
        with self.assertRaises(ValueError):
            pair_schedules(altered, self.observations)
        with self.assertRaises(ValueError):
            pair_schedules(self.data[:3]+self.data[4:], self.observations)
        pair = deepcopy(self.observations)
        pair[0][1][-1] = (120, 121, (0, 0, 0))
        with self.assertRaises(ValueError):
            pair_schedules(self.data, pair)

    def test_decoded_window_intersection_ignores_incomplete_tail(self):
        channel = dict(left=[0, 2, 3], right=[2, 3])
        audio = dict(windows=4, independent=dict(system=dict(left=[], right=[]), microphone=channel))
        audio["continuous"] = deepcopy(audio["independent"])
        self.assertEqual(tone_overlap(audio, 1050, 2000)["weak"]["microphone"],
                         dict(left=[1, 1, 1], right=[0, 1, 1]))
        self.assertEqual(tone_overlap(audio, 960, 2000)["weak"]["microphone"]["left"], [1, 0, 2])
        self.assertEqual(tone_overlap(audio, 1940, 2000)["full_gap_windows"], 0)
        channel["left"].append(4)
        with self.assertRaises(ValueError):
            tone_overlap(audio, 960, 2000)

    def test_preceding_weak_windows_keep_channel_and_exact_end_distance(self):
        weak = dict(system=dict(left=[], right=[1]), microphone=dict(left=[0, 2, 3], right=[3]))
        audio = dict(windows=5, independent=weak, continuous=deepcopy(weak))
        exact = tone_overlap(audio, 1440, 2400)
        self.assertEqual(exact["preceding_frames"], dict(microphone_left=[960, 0], system_right=[480]))
        self.assertEqual(exact["weak"]["microphone"]["left"], [2, 0, 1])
        crossing = tone_overlap(audio, 1439, 2400)
        self.assertEqual(crossing["preceding_frames"], dict(microphone_left=[959], system_right=[479]))
        self.assertEqual(crossing["weak"]["microphone"]["left"], [1, 1, 1])

    def test_weak_windows_against_exact_zeros_and_non_aligned_cutoff(self):
        ends = dict(microphone_left=[1050, 570, 90], microphone_right=[90], system_right=[90])
        out = compare_zero_tail(2010, dict(left=571, right=90), ends)
        self.assertEqual(out["left"], dict(windows=1, weak_full=1, weak_partial=1, weak_outside=1))
        self.assertEqual(out["right"], dict(windows=0, weak_full=0, weak_partial=0, weak_outside=1))
        exact = compare_zero_tail(2400, dict(left=2400, right=0), dict(microphone_left=[0]))
        self.assertEqual(exact["left"]["windows"], 5)
        self.assertEqual(exact["left"]["weak_full"], 1)
        self.assertEqual(exact["right"]["windows"], 0)
        for start, frames in ((3000, 2401), (479, 480), (480, -1)):
            with self.assertRaises(ValueError):
                compare_zero_tail(start, dict(left=frames, right=0), {})

    def test_missing_or_repeated_microphone_tail_is_not_silence(self):
        a = "Lite first failure: interrupted\n" + report(76800, 33600)
        b = "Lite second failure: interrupted\n" + report(81600, 38400)
        marker = "Lite finished first attempt.\n"
        row = next(line for line in a.splitlines() if "Before final gap" in line)
        for bad in ("", row+"\n"+row, row.replace("Microphone", "System audio"), row.replace("48 kHz", "44 kHz")):
            with self.assertRaises(ValueError):
                read_attempts(a.replace(row, bad)+marker+b)

    def test_clipboard_and_terminal_mixer_coverage_must_agree(self):
        a = "Lite first failure: interrupted\n" + report(76800, 33600)
        b = "Lite second failure: interrupted\n" + report(81600, 38400)
        marker = "Lite finished first attempt.\n"
        pair = read_attempts(a+marker+b)
        self.assertEqual([s["saved_gap"] for s in pair], [12800, 8000])
        for bad in (a+b, a+marker+marker+b, b+marker+a, a+marker+b.replace("35200", "30400"),
                    a+marker+b.replace("81600 stereo", "76800 stereo")):
            with self.assertRaises(ValueError):
                read_attempts(bad)
