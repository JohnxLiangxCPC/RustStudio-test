import json
import unittest

from recording_xruns import report


class SavedXruns(unittest.TestCase):
    def setUp(self):
        self.trace = """system gap trace: 1 intervals, 0 omitted
system gap position: 0 starts -24 for 480 frames
system gap cycles: 48000 to 48960, missing 480 input frames
system gap dispatch: 0 elapsed 20000000 ns, CPU 9000 ns, runnable wait 0 ns, timeslices 1
microphone gap trace: 1 intervals, 0 omitted
microphone gap position: 0 starts 2 for 480 frames
microphone gap cycles: 48000 to 48960, missing 480 input frames
microphone gap dispatch: 0 unavailable"""
        self.records = []
        for i in range(3):
            for clock, node in enumerate(("ruststudio-system", "ruststudio-mic"), 1):
                self.records.extend([
                    dict(type="info"),
                    dict(type="clock", nsec=1_000_000_000+i*10_000_000, duration=480,
                         rate="1/48000", id=clock),
                    dict(type="driver", id=clock),
                    dict(type="follower", name="unrelated private stream", id=9, xrun_count=40),
                    dict(type="follower", name=node, id=clock+3, xrun_count=75+i*(clock-1))])
        self.records.append({})

    def test_separate_clocks_no_absolute_stamps_names_or_counter_baselines(self):
        parsed = report(self.trace, self.records)
        system = parsed["system"]
        self.assertEqual(system["gaps"], [dict(start=-24, frames=480, xrun_delta=0,
                                                wait_ns=0, window="matched")])
        mic = parsed["microphone"]
        self.assertEqual(mic["xruns"], 2)
        self.assertIsNone(mic["gaps"][0]["wait_ns"])
        self.assertEqual(mic["counter_timeline"]["spans"], [[0, 2]])
        self.assertEqual([c["gaps"] for c in mic["counter_timeline"]["changes"]], [[0], [0]])
        for private in ("1000000000", "48000", "unrelated", "ruststudio-", "75"):
            self.assertNotIn(private, json.dumps(parsed))

    def test_report_two_edges_without_double_counting_the_endpoint(self):
        for node, clock in (("ruststudio-system", 1), ("ruststudio-mic", 2)):
            self.records[-1:-1] = [
                dict(type="clock", nsec=1_030_000_000, duration=480, rate="1/48000", id=clock),
                dict(type="driver", id=clock),
                dict(type="follower", name=node, id=clock+3, xrun_count=75 if clock == 1 else 79)]
        result = report(self.trace, self.records)
        self.assertEqual(result["system"]["return_cycles"], [dict(cycle=2, returning=0, following=0)])
        mic = result["microphone"]
        self.assertEqual(mic["return_cycles"], [dict(cycle=2, returning=1, following=2)])
        self.assertEqual((mic["gaps"][0]["xrun_delta"], mic["xruns"]), (2, 4))
        self.records[-4]["nsec"] += 10_000_000
        self.assertIsNone(report(self.trace, self.records)["microphone"]["return_cycles"][0]["following"])

    def test_overlapping_unmatched_gap_cannot_lend_a_rise(self):
        extra = """microphone gap position: 1 starts 10 for 480 frames
microphone gap cycles: 48480 to 49440, missing 480 input frames
microphone gap dispatch: 1 unavailable"""
        trace = self.trace.replace("microphone gap trace: 1", "microphone gap trace: 2") + "\n" + extra
        rows = report(trace, self.records)["microphone"]["return_cycles"]
        self.assertEqual(rows, [dict(cycle=2, returning=None, following=None), None])

    def test_missing_middle_observation_never_credits_a_single_cycle(self):
        del self.records[19]
        mic = report(self.trace, self.records)["microphone"]
        self.assertEqual(mic["gaps"][0]["xrun_delta"], 2)
        self.assertEqual(mic["return_cycles"], [dict(cycle=2, returning=None, following=None)])
        self.assertEqual(mic["counter_timeline"]["changes"],
                         [dict(start=0, end=2, frames=960, delta=2, gaps=None)])

    def test_unmatched_clock_keeps_wait_but_does_not_invent_xruns(self):
        system = report(self.trace.replace("48000 to", "47520 to"), self.records)["system"]
        self.assertEqual(system["counter_timeline"]["spans"], [None])
        self.assertEqual(system["return_cycles"], [None])
        self.assertIsNone(system["gaps"][0]["xrun_delta"])
        self.assertEqual(system["gaps"][0]["wait_ns"], 0)

    def test_no_gap_is_distinct_from_incomplete_recording(self):
        empty = "system gap trace: 0 intervals, 0 omitted\nmicrophone gap trace: 0 intervals, 0 omitted"
        mic = report(empty, self.records)["microphone"]
        self.assertEqual(mic["gaps"], [])
        self.assertEqual(mic["return_cycles"], [])
        self.assertEqual(mic["xruns"], 2)
        for text in (self.trace*2, "", self.trace.replace("0 omitted", "1 omitted"),
                     self.trace.replace("for 480", "for 720"), self.trace.replace("dispatch: 0", "dispatch: 2")):
            with self.assertRaises(ValueError):
                report(text, self.records)

    def test_ambiguous_or_invalid_profile_fails_closed(self):
        for index, update in [(14, dict(id=44)), (11, dict(nsec=1_000_000_000)),
                              (11, dict(rate="1/44100")), (12, dict(id=18)),
                              (19, dict(xrun_count=3)), (18, dict(name="ruststudio-mic")),
                              (19, dict(xrun_count=True))]:
            records = self.records.copy()
            records[index] = dict(records[index], **update)
            with self.assertRaises(ValueError):
                report(self.trace, records)
        for records in ([], {}, self.records[:10], [None]):
            with self.assertRaises(ValueError):
                report(self.trace, records)

    def test_wake_and_finish_must_belong_to_the_selected_signal(self):
        for i, (status, awake, finish) in enumerate([("triggered", -2, -1), ("triggered", 4, 3),
                                                     ("finished", 0, 12)]):
            signal = 1_000_000_010+i*10_000_000
            self.records[9+10*i].update(status=status, signal=signal, awake=signal+awake, finish=signal+finish)
        parsed = report(self.trace, self.records)
        self.assertEqual(parsed["system"]["follower_samples"], [])
        samples = parsed["microphone"]["follower_samples"]
        self.assertEqual([(s["cycle"], s["state"], s["finished"], s["signal_ns"], s["wake_ns"], s["work_ns"])
                          for s in samples], [(0, "wake_before_signal", False, 10, None, None),
                                              (1, "finish_before_wake", False, 10, 4, None),
                                              (2, "ordered", True, 10, 0, 12)])
        self.assertNotIn("1000000010", json.dumps(samples))

    def test_repeated_signal_is_not_a_fresh_wake_even_when_status_changes(self):
        from recording_xruns import follower_report

        def observation(t, signal, status="finished"):
            return dict(stamp=t, duration=480, inputs={"node": 0}, followers={"node": dict(
                status=status, signal=signal, awake=signal+10, finish=signal+40)})

        rows = [observation(1, 10_000_020, "triggered"), observation(10_000_001, 10_000_020),
                observation(20_000_001, 10_000_019), observation(30_000_001, 20_000_000),
                observation(40_000_001, 50_000_001), observation(50_000_001, 50_000_002)]
        samples, _ = follower_report(rows, "node", [dict(start=2, end=3), dict(start=3, end=4)])
        self.assertEqual([s["cycle"] for s in samples], [1, 2, 3, 4, 5])
        self.assertEqual([s["signal_state"] for s in samples],
                         ["repeated", "reversed", "early", "late", "current"])
        self.assertTrue(all(s["wake_ns"] is None and s["work_ns"] is None for s in samples[:-1]))
        self.assertEqual((samples[-1]["wake_ns"], samples[-1]["work_ns"]), (10, 30))

    def test_missing_status_and_unfinished_sample_never_create_work_time(self):
        self.records[9]["status"] = "not-triggered"
        self.records[29].update(status="triggered", signal=1_020_000_000, awake=1_020_000_005, finish=1_020_000_008)
        samples = report(self.trace, self.records)["microphone"]["follower_samples"]
        self.assertEqual([s["state"] for s in samples], ["not_triggered", "unknown", "ordered"])
        self.assertEqual([s["wake_ns"] for s in samples], [None, None, 5])
        self.assertTrue(all(s["work_ns"] is None for s in samples))
        self.records[29]["awake"] = True
        with self.assertRaises(ValueError):
            report(self.trace, self.records)

    def test_previous_period_uses_actual_boundaries_not_current_duration(self):
        self.records[16]["duration"] = 96
        self.records[19].update(status="finished", signal=1_000_000_000,
                                awake=1_000_000_003, finish=1_000_000_009)
        self.records[29].update(status="finished", signal=1_010_000_001,
                                awake=1_010_000_003, finish=1_010_000_010)
        mic = report(self.trace, self.records)["microphone"]
        _, first, second = mic["follower_samples"]
        self.assertEqual(first, dict(cycle=1, state="ordered", finished=True, signal_ns=-10_000_000,
                                     signal_state="previous", signal_in_cycle_ns=0, wake_ns=3, work_ns=6))
        self.assertEqual(second["signal_state"], "early")
        self.assertIsNone(second["wake_ns"])
        self.assertIsNone(mic["counter_timeline"]["changes"][1]["gaps"])
        self.assertEqual(mic["counter_timeline"]["changes"][0]["end"], 1)

    def test_no_previous_attribution_across_an_absent_node_or_stale_wake(self):
        self.records[29].update(status="triggered", signal=1_010_000_010,
                                awake=1_010_000_005, finish=1_010_000_009)
        last = report(self.trace, self.records)["microphone"]["follower_samples"][-1]
        self.assertEqual((last["signal_state"], last["signal_in_cycle_ns"]), ("previous", 10))
        self.assertIsNone(last["wake_ns"])
        self.assertIsNone(last["work_ns"])
        self.records[29].update(awake=1_010_000_012, finish=1_010_000_014)
        from recording_xruns import follower_report, profiles

        node = "ruststudio-mic"
        del self.records[19]
        rows = profiles(self.records)[node]
        samples, _ = follower_report(rows, node, [dict(start=0, end=2)])
        self.assertEqual(samples[-1]["signal_state"], "early")
        self.assertIsNone(samples[-1]["wake_ns"])
        self.assertIsNone(samples[-1]["signal_in_cycle_ns"])

    def test_no_rises_still_has_a_wake_distribution(self):
        for i, wait in enumerate((7, 0, 21)):
            signal = 1_000_000_010+i*10_000_000
            self.records[4+10*i].update(status="finished", signal=signal, awake=signal+wait, finish=signal+wait)
        system = report(self.trace, self.records)["system"]
        self.assertEqual(system["follower_samples"], [])
        self.assertEqual(system["wake_stats"], {
            "flat": dict(observations=2, measured=2, p50_ns=0, p95_ns=21, peak_ns=21),
            "rise": dict(observations=0, measured=0, p50_ns=None, p95_ns=None, peak_ns=None),
            "unpaired": dict(observations=1, measured=1, p50_ns=7, p95_ns=7, peak_ns=7)})

    def test_count_observations_not_increments_and_keep_stale_wakes_out(self):
        self.records[19].update(status="triggered", signal=1_000_000_005,
                                awake=1_000_000_004, finish=1_000_000_006)
        self.records[29].update(status="finished", signal=1_010_000_010,
                                awake=1_010_000_012, finish=1_010_000_014, xrun_count=92)
        mic = report(self.trace, self.records)["microphone"]
        self.assertEqual(mic["xruns"], 17)
        self.assertEqual(mic["wake_stats"]["rise"],
                         dict(observations=2, measured=1, p50_ns=2, p95_ns=2, peak_ns=2))
        self.records[16]["duration"] = 240
        stats = report(self.trace, self.records)["microphone"]["wake_stats"]
        self.assertEqual(stats["unpaired"]["observations"], 2)
        self.assertEqual(stats["rise"]["measured"], 0)
        del self.records[19]
        stats = report(self.trace, self.records)["microphone"]["wake_stats"]
        self.assertEqual(stats["unpaired"]["observations"], 3)
        self.assertEqual(stats["flat"]["observations"], 0)

    def test_nearest_rank_at_exact_percentile_boundary(self):
        from recording_xruns import wake_stats
        stats = wake_stats(24, list(range(20, 0, -1)))
        self.assertEqual(stats, dict(observations=24, measured=20, p50_ns=10, p95_ns=19, peak_ns=20))
        self.assertEqual(wake_stats(21, list(range(21)))["p95_ns"], 19)

    def mix_trace(self):
        return self.trace + """
system: 984/1000 aligned frames, missing 16, peak 0.3000
microphone: 990/1000 aligned frames, missing 10, peak 0.3000
Both inputs missing: 6 stereo frames
Longest shared gap: 6 stereo frames from 454 at 48000 Hz
Shared mix trace: 1 intervals, 0 omitted
Shared mix gap: 0 starts 454 for 6 frames
system mix losses: 2 spans
system mix loss: 444 for 12 frames, unseen
system mix loss: 456 for 4 frames, observed
microphone mix losses: 1 spans
microphone mix loss: 454 for 10 frames, unseen"""

    def test_mixer_boundaries_keep_visibility_and_independent_gap_indices(self):
        saved = report(self.mix_trace(), self.records)
        system = dict(packet="unseen", gaps=[0])
        mic = dict(packet="unseen", gaps=[0])
        self.assertEqual(saved["mix_loss"], dict(system_only=10, microphone_only=4, shared=6, ranges=[
            dict(start=444, frames=10, system=system),
            dict(start=454, frames=2, system=system, microphone=mic),
            dict(start=456, frames=4, system=dict(packet="observed", gaps=[]), microphone=mic),
            dict(start=460, frames=4, microphone=mic)]))
        self.assertEqual(saved["system"]["gaps"][0]["wait_ns"], 0)
        self.assertIsNone(saved["microphone"]["gaps"][0]["wait_ns"])

    def test_overlapping_packet_jumps_keep_both_candidates(self):
        text = self.mix_trace().replace("system gap trace: 1", "system gap trace: 2") + """
system gap position: 1 starts 455 for 480 frames
system gap cycles: 48000 to 48960, missing 480 input frames
system gap dispatch: 1 unavailable"""
        ranges = report(text, self.records)["mix_loss"]["ranges"]
        self.assertEqual([(r["start"], r["system"]["gaps"]) for r in ranges if "system" in r],
                         [(444, [0]), (454, [0]), (455, [0, 1]), (456, [1])])

    def test_missing_incomplete_and_empty_mix_evidence_are_distinct(self):
        self.assertIsNone(report(self.trace, self.records)["mix_loss"])
        text = self.mix_trace().split("microphone mix losses:")[0] + "microphone mix losses: unavailable"
        self.assertEqual(report(text, self.records)["mix_loss"],
                         dict(system_only=10, microphone_only=4, shared=6, ranges=None))
        empty = self.trace + """
system: 1000/1000 aligned frames, missing 0
microphone: 1000/1000 aligned frames, missing 0
Both inputs missing: 0 stereo frames
system mix losses: 0 spans
microphone mix losses: 0 spans"""
        self.assertEqual(report(empty, self.records)["mix_loss"]["ranges"], [])

    def test_inconsistent_mix_evidence_fails_closed(self):
        text = self.mix_trace()
        for damaged in [text.replace("984/1000", "980/1000"), text.replace("990/1000", "991/1001"),
                        text.replace("from 454", "from 455").replace("starts 454", "starts 455"),
                        text.replace("loss: 454", "loss: 455"), text.replace("loss: 444", "loss: 445"),
                        text.split("microphone mix losses:")[0], text + "\nBoth inputs missing: 6 stereo frames"]:
            with self.assertRaises(ValueError):
                report(damaged, self.records)

    def test_unclassified_mix_positions_never_claim_packet_visibility(self):
        from audio_gaps import mix_losses

        text = self.mix_trace().split("microphone mix losses:")[0] + """microphone mix losses: unavailable
microphone mix ranges: 1 spans
microphone mix range: 454 for 10 frames"""
        saved = report(text, self.records)
        loss = saved["mix_loss"]
        self.assertEqual(loss["shared"], 6)
        self.assertEqual(loss["ranges"][1]["microphone"], dict(packet="unknown", gaps=[0]))
        self.assertEqual(loss["ranges"][1]["system"], dict(packet="unseen", gaps=[0]))
        legacy = mix_losses(text, dict(system=dict(missing=16), microphone=dict(missing=10)),
                            6, 1000, check_longest=False)
        self.assertEqual(legacy["microphone"], dict(complete=False))
        for damaged in [text.replace("unavailable", "0 spans"), text.replace("ranges: 1", "ranges: 2"),
                        text.replace("454 for 10", "455 for 10"), text + ", observed",
                        text + "\nsystem mix ranges: 0 spans"]:
            with self.assertRaises(ValueError):
                report(damaged, self.records)

    def test_zero_losses_with_unavailable_packets(self):
        text = self.trace + """
system: 1000/1000 aligned frames, missing 0
microphone: 1000/1000 aligned frames, missing 0
Both inputs missing: 0 stereo frames
system mix losses: unavailable
system mix ranges: 0 spans
microphone mix losses: 0 spans"""
        self.assertEqual(report(text, self.records)["mix_loss"]["ranges"], [])
        for broken in [text.replace("system mix losses: unavailable\n", ""),
                       text.replace("system mix ranges: 0", "system mix ranges: 1")]:
            with self.assertRaises(ValueError):
                report(broken, self.records)
