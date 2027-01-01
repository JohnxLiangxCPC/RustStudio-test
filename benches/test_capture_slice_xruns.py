"""Return, following and unlocated PipeWire increments are disjoint."""
from unittest import TestCase

from capture_slice_xruns import PHASES, cycle_controls, individual, partition, post_start, report
from test_full_hd_repeat_report import rejected_take
from test_capture_slice_report import take


def example():
    phases = {phase: dict(xruns=0, unpaired=0) for phase in PHASES}
    phases["worker"].update(xruns=4, unpaired=1)
    phases["exit"]["xruns"] = 1
    gap = dict(before=9, returning=11, aligned=True, frames=128, prior_frames=128, xrun_delta=2,
               return_window=dict(returning=dict(delta=2, in_worker=True), following=dict(delta=1, in_worker=False)))
    rises = [
        dict(first=1, last=4, delta=1),
        dict(first=6, last=7, delta=1, gaps=[]),
        dict(first=10, last=11, delta=2, gaps=[0]),
        dict(first=11, last=12, delta=1, gaps=[]),
    ]
    return dict(gaps=[gap], rises=rises, xruns=5, worker_xruns=4, xrun_intervals=phases)


def cycle_take():
    row = take(False)
    for key in ("paired_workers", "one_packet", "aac_cuts", "aac_losses"):
        del row[key]
    row.update(gap_trace=True, slice_cycles_only=True,
               capture_schedule=dict(inner_ns=57_000_000_000, outer_ns=57_000_001_000,
                                     cpu_ns=570_000_000, wait_ns=57_000_000, slices=300),
               packet_clocks=dict(matched=128, different=0, unverified=0),
               double_clocks=dict(matched=0, different=0, unverified=0))
    row["capture"].update(system=128, microphone=128, missing=128, both=128)
    row["worker"].update(slices=300, xruns=[4, 4])
    for i, name in enumerate(("system", "microphone")):
        track = row["cycles"][name] = example()
        track["losses"] = [dict(start=500, frames=128, gap=0, cycle=10)]
        track["gaps"][0].update(start=500, shared_frames=128, driver_step=256,
                                driver_minus_raw_start=0, driver_minus_raw_end=0, empty="none",
                                wait_ns=2_666_666+i, dispatch=dict(waited_period=bool(i)))
    return row


class CycleControls(TestCase):
    def test_count_shared_range_once_and_keep_distinct_window_totals(self):
        take = cycle_take()
        row, = cycle_controls([take])
        self.assertTrue(row["continuous_clock"])
        self.assertEqual(row["other_shared"], 0)
        self.assertEqual(row["events"], [dict(start=500, frames=128, cycle=11, waited_period=[False, True],
                                              coverage=dict(returning="inside", following="outside"),
                                              gap=[2, 2], returning=[2, 2], following=[1, 1], signals=None)])
        self.assertEqual(row["counters"]["system"]["worker_following"], 0)
        gap = take["cycles"]["system"]["gaps"][0]
        gap["return_window"]["following"] = None
        self.assertEqual(cycle_controls([take])[0]["events"][0]["following"], [None, 1])
        gap["return_window"] = None
        gap["aligned"] = False
        row, = cycle_controls([take])
        self.assertEqual(row["events"], [])
        self.assertEqual(row["other_shared"], 128)

    def test_post_start_only_counts_single_returns_inside_the_checkpoints(self):
        takes = [cycle_take() for _ in range(4)]
        for i in (0, 3):
            takes[i]["capture_slice"].update(mode="short", active_ns=500000)
        for i in (1, 2):
            takes[i]["capture_slice"].update(mode="100us", active_ns=100000)
        takes[0]["worker"]["wait_us"] = takes[0]["capture_schedule"]["wait_ns"] = 0
        for track in takes[1]["cycles"].values():
            track["gaps"][0]["return_window"]["returning"] = None
        broken = takes[2]
        del broken["worker"], broken["cycles"], broken["packet_clocks"], broken["double_clocks"]
        broken.update(stage="profile", discontinuity=dict(schedule=broken["capture_schedule"], clock_step_ns=0))
        a, b, c, d = post_start(takes)
        self.assertEqual(a["single_return_frames"], dict(inside=128, outside=0, unknown=0))
        self.assertEqual(b["single_return_frames"]["unknown"], 128)
        self.assertNotIn("single_return_frames", c)
        self.assertIsNone(a["rates"]["wait_ms_s"])
        self.assertEqual(c["rates"]["cpu_ms_s"], [9.999, 10.0])
        self.assertEqual(d["rates"]["slices_s"], [5.263, 5.264])
        with self.assertRaisesRegex(ValueError, "balanced"):
            post_start([takes[i] for i in (0, 1, 3, 2)])
        with self.assertRaisesRegex(ValueError, "four"):
            post_start(takes[:3])
        takes[0]["capture_slice"]["baseline_ns"] += 1
        with self.assertRaisesRegex(ValueError, "workloads"):
            post_start(takes)

    def test_disagreeing_checkpoint_flags_cannot_classify_a_shared_return(self):
        take = cycle_take()
        gap = take["cycles"]["system"]["gaps"][0]
        gap["return_window"]["following"]["in_worker"] = True
        with self.assertRaisesRegex(ValueError, "worker coverage"):
            cycle_controls([take])

    def test_post_start_changes_require_the_exact_observed_slice(self):
        for mode, ns in (("100us", 100000), ("short", 500000)):
            take = cycle_take()
            config = take["capture_slice"]
            config.update(mode=mode, active_ns=ns)
            self.assertEqual(cycle_controls([take])[0]["mode"], mode)
            config["active_ns"] = 600000-ns
            with self.assertRaisesRegex(ValueError, "unverified"):
                cycle_controls([take])
            config.update(active_ns=ns, leader_ns=2100000)
            with self.assertRaisesRegex(ValueError, "external"):
                cycle_controls([take])

    def test_short_wait_can_cover_both_notification_intervals(self):
        from test_full_hd_wake import example as wake
        row = cycle_take()
        for name, track in wake()["cycles"].items():
            gap = row["cycles"][name]["gaps"][0]
            dispatch = track["gaps"][0]["dispatch"]
            gap.update(wait_ns=1250, dispatch=dispatch)
            dispatch["signals"]["preceding"]["cycle"] = 10
            dispatch["signals"]["returning"]["cycle"] = 11
            dispatch["spacing"] = dict(gap=dict(driver_ns=1250, input_ns=1215))

        def signals():
            event, = cycle_controls([row])[0]["events"]
            self.assertEqual(event["waited_period"], [False, False])
            return event["signals"]

        self.assertEqual(signals(), dict(driver_ns=1250, input_ns=[1215, 1215],
                                         inside=[True, True], wait_minus_input_ns=[35, 35],
                                         both_reached=True))
        dispatch["poll_ns"]["wait"] = 1255
        self.assertEqual(signals()["inside"], [True, None])
        self.assertIsNone(signals()["both_reached"])
        dispatch["poll_ns"]["wait"] = 1200
        self.assertFalse(signals()["both_reached"])
        dispatch["poll_ns"]["wait"] = 4000
        gap["wait_ns"] = 1214
        self.assertEqual(signals()["wait_minus_input_ns"], [35, -1])
        self.assertFalse(signals()["both_reached"])
        dispatch["spacing"]["gap"]["input_ns"] += 1
        with self.assertRaisesRegex(ValueError, "adjacent input"):
            signals()
        dispatch.pop("spacing")
        self.assertEqual(signals()["input_ns"], [1215, None])
        self.assertIsNone(signals()["both_reached"])
        gap["driver_minus_raw_start"] = gap["driver_minus_raw_end"] = 1
        row["packet_clocks"].update(matched=0, different=128)
        self.assertEqual(cycle_controls([row])[0]["events"], [])

    def test_double_control_uses_three_periods_and_reconciles_both_halves(self):
        from test_full_hd_empty_returns import recorder_pair
        take = cycle_take()
        take["packet_clocks"]["matched"] = 0
        take["double_clocks"]["matched"] = 256
        take["capture"].update(system=256, microphone=256, missing=256, both=256)
        for name, track in recorder_pair()["packets"].items():
            target = take["cycles"][name]
            gap = target["gaps"][0]
            gap.update(track["gaps"][0], before=8)
            gap["dispatch"].update(waited_period=False)
            target["losses"] = [dict(start=40, frames=128, gap=0, cycle=9),
                                dict(start=168, frames=128, gap=0, cycle=10)]
        row, = cycle_controls([take])
        self.assertEqual(row["events"][0]["frames"], 256)
        self.assertEqual(row["other_shared"], 0)
        gap["before"] = 9
        self.assertEqual(cycle_controls([take])[0]["other_shared"], 256)

    def test_inconsistent_counters_do_not_validate_a_profile(self):
        for change in (dict(paired_workers={}), dict(aac_cuts={}), dict(profiler=False),
                       dict(slice_cycles_only=False), dict(discontinuity={}), dict(stage="decoding")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                cycle_controls([cycle_take() | change])
        t = cycle_take()
        track = t["cycles"]["system"]
        for obj, key, bad in ((t["worker"], "xruns", [2, 4]), (t["worker"], "cpu_us", 10),
                              (t["packet_clocks"], "matched", 0), (track["losses"][0], "start", 501),
                              (track["gaps"][0]["dispatch"], "waited_period", True)):
            old = obj[key]
            obj[key] = bad
            with self.subTest(key=key), self.assertRaises(ValueError):
                cycle_controls([t])
            obj[key] = old

    def test_repeat_uses_only_unique_endpoints_without_continuous_sampling(self):
        from test_full_hd_empty_returns import recorder_pair
        row = cycle_take()
        del row["cycles"], row["worker"]
        row["capture"].update(both=256, missing=256, system=256, microphone=256)
        broken = rejected_take()["discontinuity"]
        broken["schedule"] = row["capture_schedule"]
        data = broken["unaligned"]
        data["local"] = dict(windows=dict(system=[None], microphone=[None]),
                             mix_frames=dict(flat=0, two_rises=0, unknown=256, other=0))
        w, = data["repeat_details"]
        w["exact"]["microphone"] = 0
        w["partial"]["microphone"] = []
        data["gap_bounds"] = {n: [dict(minimum=x, maximum=x, observations=[1, 1])]
                              for n, x in w["xruns"].items()}
        row.update(stage="profile", discontinuity=broken, packets=recorder_pair()["packets"])
        result, = cycle_controls([row])
        self.assertFalse(result["continuous_clock"])
        self.assertEqual(result["repeats"]["groups"][0]["waits"], "unknown_unknown")
        hit, = result["double_windows"]
        self.assertEqual(hit["xruns"], dict(system=0, microphone=2))
        self.assertEqual(hit["poll"]["first_repeat"], "inside")
        self.assertNotIn("returning", hit)
        data["gap_bounds"]["system"][0]["observations"] = [2, 1]
        with self.assertRaisesRegex(ValueError, "endpoint"):
            cycle_controls([row])

    def repeated_return(self):
        row = cycle_take()
        row["packets"] = row.pop("cycles")
        del row["worker"], row["packet_clocks"], row["double_clocks"]
        broken = rejected_take()["discontinuity"]
        broken["schedule"] = row["capture_schedule"]
        data = broken["unaligned"]
        w, = data["repeat_details"]
        w["exact"]["system"] = None
        w["partial"]["system"] = [0]
        for step in w["steps"]:
            step["position"] = step["clock"]
        data["local"] = dict(windows=dict(system=[None], microphone=[None]),
                             mix_frames=dict(flat=0, two_rises=0, unknown=128, other=0))
        data["gap_bounds"] = {n: [dict(minimum=0, maximum=x, observations=[1, 2])]
                              for n, x in w["xruns"].items()}
        row.update(stage="profile", discontinuity=broken, rejections={})
        for name, track in row["packets"].items():
            track["gaps"][0].update(aligned=False, xrun_delta=None, return_window=None)
            row["rejections"][name] = dict(omitted=0, omitted_frames=0, rows=[])
            row["input_sizes"][name]["rejected_frames"] = 0
        row["input_sizes"]["system"]["rejected_frames"] = 128
        row["rejections"]["system"]["rows"].append(
            dict(start=628, frames=128, start_step=0, cycle_step=0, reasons=[], mix_overlap=0,
                 observations=2, neighbors=[dict(gap=0, role="following")]))
        return row

    def test_two_return_observations_bound_the_rise_without_choosing_a_packet(self):
        t = self.repeated_return()
        row, = cycle_controls([t])
        self.assertFalse(row["continuous_clock"])
        event, = row["single_returns"]
        self.assertEqual(event["observation_deltas"], dict(system=[0, 0, 0], microphone=[0, 2, 0]))
        self.assertEqual(event["gap_bounds"]["microphone"], [0, 2])
        self.assertEqual(event["rejected_followup"], dict(system=True, microphone=False))
        self.assertNotIn("returning", event)
        bound = t["discontinuity"]["unaligned"]["gap_bounds"]["microphone"][0]
        bound.update(minimum=1, maximum=1)
        event, = cycle_controls([t])[0]["single_returns"]
        self.assertEqual(event["observation_deltas"]["microphone"], [1, 0, 1])
        bound["maximum"] = 3
        with self.assertRaisesRegex(ValueError, "bounds"):
            cycle_controls([t])

    def test_partial_returns_keep_unknowns_and_require_matching_clocks(self):
        t = self.repeated_return()
        data = t["discontinuity"]["unaligned"]
        t["rejections"]["system"]["omitted"] = 1
        event, = cycle_controls([t])[0]["single_returns"]
        self.assertIsNone(event["rejected_followup"]["system"])
        data["repeat_details"][0]["steps"][0]["position"] = 255
        self.assertEqual(cycle_controls([t])[0]["single_returns"], [])
        t = self.repeated_return()
        t["packets"]["system"]["gaps"][0].update(driver_minus_raw_start=1, driver_minus_raw_end=1)
        self.assertEqual(cycle_controls([t])[0]["single_returns"], [])

    def test_inconsistent_rejection_or_observation_counts_are_invalid(self):
        for change in (dict(observations=1), dict(start=627), dict(mix_overlap=1), dict(frames=127)):
            t = self.repeated_return()
            t["rejections"]["system"]["rows"][0].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                cycle_controls([t])
        t = self.repeated_return()
        t["discontinuity"]["unaligned"]["gap_bounds"]["system"][0]["observations"] = [1, 1]
        with self.assertRaisesRegex(ValueError, "counts disagree"):
            cycle_controls([t])

    def test_read_limit_includes_whole_mixer_blocks_and_excludes_unverified_returns(self):
        from capture_slice_xruns import read_bound

        self.assertEqual(read_bound(2_096_812, 0),
                         dict(max_pictures=1310, max_read_end=2_096_160, min_unread_gap=128))
        self.assertEqual(read_bound(2_688_928, 0),
                         dict(max_pictures=1680, max_read_end=2_688_000, min_unread_gap=128))
        # First picture commits 1,920 samples. It may bisect the
        # preceding gap or the return, even though only 1,600 were sent.
        self.assertEqual(read_bound(1856, 0)["min_unread_gap"], 64)
        self.assertEqual(read_bound(1791, 0)["max_pictures"], 0)
        self.assertEqual(read_bound(1791, 1)["min_unread_gap"], 0)
        for start, lost in ((-1, 0), (2_880_000-255, 0), (1000, 128), (1000, 130)):
            self.assertIsNone(read_bound(start, lost))
        for invalid in (False, -1, 0.0):
            with self.assertRaises(ValueError):
                read_bound(1000, invalid)

    def test_bound_matches_enumerated_picture_fills_at_every_phase(self):
        from capture_slice_xruns import read_bound

        cursors = [0]
        for n in range(1, 8):
            cursor = cursors[-1]
            while cursor < 1600*n:
                cursor += 480
            cursors.append(cursor)
        for start in range(4800, 9600):
            for unavailable in (0, 1, 32, 64, 96, 127):
                latest = max(c for c in cursors if c-start-128 <= unavailable)
                result = read_bound(start, unavailable)
                self.assertEqual(result["max_read_end"], latest)
                self.assertEqual(result["min_unread_gap"], max(0, min(128, start+128-latest)))

    def test_buffered_sample_totals_do_not_assign_audio_to_individual_repeats(self):
        from capture_slice_xruns import repeat_samples

        take = cycle_take()
        take["input_sizes"]["system"].update(packets=100, rejected_frames=256)
        take["rejections"] = dict(system=dict(omitted=0, omitted_frames=0, rows=[]))
        history = take["rejections"]["system"]
        gaps = take["cycles"]["system"]["gaps"]
        gaps.append(gaps[0] | dict(start=1500, wait_ns=None))
        for i, start in enumerate((628, 1628)):
            history["rows"].append(dict(packet=3+i*8, frames=128, start=start, start_step=0,
                                        reasons=[], cycle_step=128, mix_overlap=0,
                                        neighbors=[dict(gap=i, role="following")]))
        self.assertIsNone(repeat_samples(take, "system")["positions"])
        pcm = dict(equal=24, different=120, unavailable=112)
        history["repeated_returns"] = dict(reported=2, located=2, upper=2, positions=pcm)
        out = repeat_samples(take, "system")
        self.assertEqual(out["positions"], pcm)
        a, b = out["events"]
        self.assertNotIn("positions", a)
        self.assertEqual(a["gap_xruns"], [2, 2])
        self.assertFalse(a["gap_waited_period"])
        self.assertIsNone(b["gap_waited_period"])
        windows = dict(open=224, occupied=0, unavailable=32, intact=1)
        self.assertNotIn("windows", out)
        live = history["repeated_returns"]
        live["windows"] = windows
        out = repeat_samples(take, "system")
        self.assertEqual(out["windows"], windows)
        self.assertTrue(all("windows" not in event for event in out["events"]))
        for change in (dict(open=223), dict(occupied=False), dict(intact=2),
                       dict(open=100, occupied=124), dict(extra=1)):
            live["windows"] = windows | change
            with self.assertRaises(ValueError):
                repeat_samples(take, "system")
        live["windows"] = dict(open=256, occupied=0, unavailable=0, intact=0)
        live["positions"] = dict(equal=0, different=255, unavailable=1)
        with self.assertRaises(ValueError):
            repeat_samples(take, "system")
        del live["windows"]
        for bad in (dict(equal=True), dict(extra=0), dict(different=119)):
            history["repeated_returns"]["positions"] = pcm | bad
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "sample|integer"):
                repeat_samples(take, "system")

    def test_repeated_clock_keeps_bounds_and_validates_complete_rejection_history(self):
        from capture_slice_xruns import repeat_samples

        take = self.repeated_return()
        take["input_sizes"]["system"]["packets"] = 40
        history = take["rejections"]["system"]
        row, = history["rows"]
        row["packet"] = 10
        take["discontinuity"]["unaligned"]["gap_bounds"]["system"][0]["maximum"] = 1
        event, = repeat_samples(take, "system")["events"]
        self.assertEqual(event["gap_xruns"], [0, 1])
        for bad in (dict(packet=1), dict(start=627), dict(mix_overlap=128),
                    dict(neighbors=row["neighbors"]*2)):
            history["rows"] = [row | bad]
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                repeat_samples(take, "system")
        history["rows"] = [row]
        history["repeated_returns"] = dict(reported=1, located=1, upper=2)
        with self.assertRaisesRegex(ValueError, "count"):
            repeat_samples(take, "system")
        history["omitted"] = 1
        with self.assertRaisesRegex(ValueError, "complete"):
            repeat_samples(take, "system")

    def test_prior_loss_and_rejected_repeat_cover_different_mix_intervals(self):
        from capture_slice_xruns import repeat_samples

        t = self.repeated_return()
        t["input_sizes"]["system"]["packets"] = 12
        row, = t["rejections"]["system"]["rows"]
        row["packet"] = 8
        t["packets"]["system"]["losses"] = [dict(start=500, frames=64), dict(start=564, frames=72)]
        row["mix_overlap"] = 8
        for peer, shared in [([], 0), ([dict(start=500, frames=128)], 128),
                             ([dict(start=480, frames=32), dict(start=620, frames=12)], 20)]:
            t["packets"]["microphone"]["losses"] = peer
            event, = repeat_samples(t, "system")["events"]
            self.assertEqual(event["gap_mix"], dict(input_only=128-shared, shared=shared))
            self.assertEqual(event["mix_overlap"], 8)
        t["packets"]["microphone"]["losses"] = [dict(start=500, frames=80), dict(start=579, frames=1)]
        with self.assertRaisesRegex(ValueError, "mixer loss order"):
            repeat_samples(t, "system")

    def test_rejected_neighbor_or_marked_packet_excludes_the_repeat(self):
        from capture_slice_xruns import repeat_samples

        take = self.repeated_return()
        take["input_sizes"]["system"].update(packets=40, rejected_frames=256)
        history = take["rejections"]["system"]
        row, = history["rows"]
        row.update(packet=10)
        for previous in (8, 9):
            history["rows"] = [dict(packet=previous, frames=128, neighbors=[]), row]
            self.assertEqual(repeat_samples(take, "system")["events"], [])
        history["rows"][0]["packet"] = 7
        self.assertEqual(len(repeat_samples(take, "system")["events"]), 1)
        row["reasons"] = ["header"]
        self.assertEqual(repeat_samples(take, "system")["events"], [])

    def test_full_clock_failure_preserves_only_independent_inner_counters(self):
        t = cycle_take()
        t["packets"] = t.pop("cycles")
        t["stage"] = "cycles"
        with self.assertRaisesRegex(ValueError, "incomplete profile"):
            cycle_controls([t])
        t["discontinuity"] = dict(scope="input_ticks", offset_ns=-42, clock_step_ns=1, tick_step=0)
        row, = cycle_controls([t])
        self.assertFalse(row["continuous_clock"])
        self.assertNotIn("events", row)
        self.assertEqual(row["interval_xruns"], dict(system=4, microphone=4))
        for step in (-1, 1, True):
            t["discontinuity"]["tick_step"] = step
            with self.assertRaisesRegex(ValueError, "rejected driver tick"):
                cycle_controls([t])
        t["discontinuity"]["tick_step"] = 0
        t["cycles"] = t["packets"]
        with self.assertRaisesRegex(ValueError, "rejected driver tick"):
            cycle_controls([t])

    def test_repeated_clock_stays_rejected(self):
        t = cycle_take()
        del t["worker"], t["cycles"], t["packet_clocks"], t["double_clocks"]
        t.update(stage="profile", discontinuity=dict(schedule=t["capture_schedule"], clock_step_ns=0,
                 unaligned=dict(repeated_edges=2, xruns=dict(system=9, microphone=8))))
        row, = cycle_controls([t])
        self.assertFalse(row["continuous_clock"])
        self.assertEqual(row["interval_xruns"], dict(system=9, microphone=8))
        self.assertNotIn("events", row)
        self.assertNotIn("counters", row)


class CounterReport(TestCase):
    def test_count_magnitude_separately_from_gap_patterns_and_boundaries(self):
        row = partition(example())
        self.assertEqual([row[k] for k in ("profile", "returning", "following", "unpaired", "other")],
                         [5, 2, 1, 1, 1])
        self.assertEqual([row[k] for k in ("worker", "worker_returning", "worker_following",
                                            "worker_unpaired", "worker_other")], [4, 2, 0, 1, 1])
        self.assertEqual((row["one_packet"], row["one_packet_both"], row["both"]), (1, 1, 1))

    def test_no_return_attribution_to_a_neighbour_or_unknown_edge(self):
        data = example()
        data["gaps"].append(dict(before=11, returning=13))
        data["rises"][-1]["gaps"] = [1]
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            partition(data)
        data["gaps"][0]["return_window"]["following"] = None
        row = partition(data)
        self.assertEqual((row["returning"], row["following"], row["incomplete"], row["other"]), (2, 0, 2, 2))
        self.assertEqual(row["one_packet"], 0)

    def test_flat_requires_two_observed_edges(self):
        data = example()
        gap = data["gaps"][0]
        data["rises"] = data["rises"][:2]
        data["xruns"] = data["worker_xruns"] = data["xrun_intervals"]["worker"]["xruns"] = 2
        data["xrun_intervals"]["exit"]["xruns"] = 0
        gap["xrun_delta"] = 0
        for edge in gap["return_window"].values():
            edge["delta"] = 0
        self.assertEqual(partition(data)["flat"], 1)
        gap["return_window"]["returning"] = None
        self.assertEqual(partition(data)["flat"], 0)

    def test_refuse_corrupted_counts_ownership_and_time_order(self):
        for key, value in (("delta", 0), ("delta", True), ("gaps", []), ("first", 6), ("last", 12)):
            data = example()
            data["rises"][2][key] = value
            with self.subTest(field=key), self.assertRaises(ValueError):
                partition(data)
        for key, value in (("delta", 1), ("in_worker", 1), ("in_worker", False)):
            data = example()
            data["gaps"][0]["return_window"]["returning"][key] = value
            with self.subTest(field=key), self.assertRaises(ValueError):
                partition(data)

    def test_unpaired_rise_cannot_hide_a_flat_transition(self):
        data = example()
        data["rises"][2] = dict(first=9, last=11, delta=2)
        data["xrun_intervals"]["worker"]["unpaired"] += 2
        data["gaps"][0]["return_window"]["returning"]["delta"] = 0
        with self.assertRaisesRegex(ValueError, "unverified"):
            partition(data)

    def test_keep_failed_clock_separate_from_verified_profile(self):
        good = take(False)
        for track in good["cycles"].values():
            track.update(xruns=0, rises=[], xrun_intervals={k: dict(xruns=0, unpaired=0) for k in PHASES})
        bad = take(True)
        del bad["cycles"]
        saved = rejected_take()
        saved["capture"] = bad["capture"] | saved["capture"] | dict(system=384, microphone=256, both=256)
        bad.update(saved, gap_trace=True)
        rows = individual([bad, good])
        self.assertEqual([(r["take"], r["continuous_clock"], r["missing_frames"]) for r in rows],
                         [(1, False, 384), (2, True, 0)])
        self.assertNotIn("system", rows[0])
        self.assertNotIn("inside", rows[1])
        with self.assertRaisesRegex(ValueError, "broken clock"):
            report([good, bad, bad, good])
        bad["capture"]["both"] = 0
        with self.assertRaisesRegex(ValueError, "union"):
            individual([bad])
        with self.assertRaises(ValueError):
            individual([])

    def test_aggregate_preserves_both_tracks_and_requires_four_verified_takes(self):
        rows = [take(False), take(True), take(True), take(False)]
        for row in rows:
            for track in row["cycles"].values():
                track.update(xruns=0, rises=[], xrun_intervals={k: dict(xruns=0, unpaired=0) for k in PHASES})
        self.assertEqual(report(rows)["short"]["microphone"]["profile"], 0)
        self.assertEqual(report(rows)["inherited"]["system"]["worker"], 0)
        with self.assertRaises(ValueError):
            report(rows[:3])
