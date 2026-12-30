import unittest

from lite_callback_windows import compare, frame_clock, paired_rises


def fixture():
    windows = [dict(start=480*i, frames=480, offset_ns=i*10_000_000, elapsed_ns=10_000_000,
                    wait_ns=i*13_000_000, missing=[240, 0, 0], edges=0, xruns=None)
               for i in range(2)]
    gap = dict(start=240, frames=480, overlap=480, callback=1, delivery=1,
               callback_ns=[15_100_000, 15_100_002], delivery_lag_ns=200)
    return dict(windows=windows, skipped=0, loss_spans=dict(system=[[240, 720]], microphone=[]),
                events=[dict(edge=4, kind="boundary", start=240, frames=480,
                             xruns=[2, 0], missing=[480, 0, 0])],
                groups=dict(boundary=dict(edges=1, xruns=[2, 0]), within=dict(edges=0, xruns=[0, 0])),
                callbacks=dict(system=dict(omitted=0, gaps=[gap]), microphone=dict(omitted=0, gaps=[])))


class RecoveryClockTests(unittest.TestCase):
    def test_full_match_with_deferred_worker_wait(self):
        row, = compare(fixture())
        self.assertEqual(row["status"], "matched")
        self.assertEqual((row["onset"], row["recovery"], row["callback"], row["delivery"]), (0, 1, 1, 1))
        self.assertTrue(row["rising"])
        self.assertEqual(row["callback_minus_recovery_ns"], [79_166, 100_002])
        self.assertEqual(row["sample_wait_ns"], 13_000_000)
        self.assertGreater(row["sample_wait_ns"], row["sample_elapsed_ns"])

    def test_callback_bracket_crosses_a_read_and_delivery_does_not(self):
        mix = fixture()
        gap = mix["callbacks"]["system"]["gaps"][0]
        gap.update(callback_ns=[9_999_999, 10_000_000], callback=None)
        row, = compare(mix)
        self.assertIsNone(row["sample_wait_ns"])
        self.assertEqual(row["delivery"], 1)
        self.assertEqual(row["callback_minus_recovery_ns"], [-5_020_835, -5_000_000])

    def test_never_pick_an_arbitrary_raw_gap_or_unknown_clock(self):
        mix = fixture()
        gaps = mix["callbacks"]["system"]["gaps"]
        def status():
            row, = compare(mix)
            return row["status"]
        gaps.append(gaps[0].copy())
        self.assertEqual(status(), "ambiguous")
        gaps.pop()
        gaps[0].update(start=230, frames=490)
        self.assertEqual(status(), "partial")
        gaps[0] = dict(start=240, frames=480, overlap=480, callback=None, delivery=None)
        self.assertEqual(status(), "no_clock")
        gaps[0].update(start=720, overlap=0)
        self.assertEqual(status(), "no_raw_gap")

    def test_incomplete_observation_never_implies_a_return(self):
        mix = fixture()
        mix["loss_spans"]["system"][0][1] = 960
        mix["windows"][1]["missing"][0] = 480
        row, = compare(mix)
        self.assertEqual(row["status"], "cut_off")
        self.assertNotIn("callback_minus_recovery_ns", row)

    def test_every_sample_constrains_the_same_frame_clock(self):
        windows = fixture()["windows"]
        windows[1].update(offset_ns=10_010_000, elapsed_ns=9_990_000)
        self.assertEqual(frame_clock(windows), (480_000_000, 999_999_999))
        windows[1]["offset_ns"] += 11_000
        with self.assertRaisesRegex(ValueError, "mix clock"):
            frame_clock(windows)

    def test_reject_mislabeled_windows_missing_trace_and_bad_overlap(self):
        for bad in (dict(callback=0), dict(delivery=None), dict(delivery_lag_ns=-1),
                    dict(callback_ns=[80, 79]), dict(overlap=0)):
            mix = fixture()
            mix["callbacks"]["system"]["gaps"][0].update(bad)
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                list(compare(mix))
        mix = fixture()
        mix["callbacks"]["system"]["omitted"] = 1
        with self.assertRaisesRegex(ValueError, "incomplete"):
            list(compare(mix))
        del mix["callbacks"]
        with self.assertRaisesRegex(ValueError, "required"):
            list(compare(mix))


class MixerClockTests(unittest.TestCase):
    def test_signed_target_margin_and_observed_read_are_independent(self):
        mix = fixture()
        gap = mix["callbacks"]["system"]["gaps"][0]
        for due in (-100, 0, 50):
            gap["mix"] = dict(accepted=True, block=480, due_ns=due, read_ns=50)
            row, = compare(mix)
            self.assertEqual((row["receipt_to_due_ns"], row["receipt_to_read_ns"]), (due, 50))
            self.assertEqual(row["read_late_ns"], 50-due)
            self.assertTrue(row["accepted"])

    def test_unobserved_read_has_no_margin(self):
        mix = fixture()
        gap = mix["callbacks"]["system"]["gaps"][0]
        gap["mix"] = dict(accepted=False)
        row, = compare(mix)
        self.assertFalse(row["accepted"])
        self.assertNotIn("receipt_to_due_ns", row)

    def test_invalid_read_clock(self):
        mix = fixture()
        gap = mix["callbacks"]["system"]["gaps"][0]
        for change in (dict(due_ns=11), dict(block=0), dict(read_ns=-1), dict(accepted=1)):
            gap["mix"] = dict(accepted=True, block=480, due_ns=2, read_ns=10)
            gap["mix"].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                list(compare(mix))

    def test_two_inputs_require_common_read_and_due_bounds(self):
        mix = fixture()
        first = mix["callbacks"]["system"]["gaps"][0]
        first["mix"] = dict(accepted=True, block=480, due_ns=20, read_ns=30)
        # The microphone reached the consumer 10 ns later. Its own gap
        # starts elsewhere, but the first recovered frame uses the same read.
        second = dict(first, start=600, frames=120, overlap=120, delivery_lag_ns=210,
                      mix=dict(accepted=True, block=480, due_ns=10, read_ns=20))
        mix["callbacks"]["microphone"]["gaps"].append(second)
        mix["loss_spans"]["microphone"] = [[600, 720]]
        mix["windows"][1]["missing"] = [240, 120, 120]
        mix["events"][0]["missing"] = [480, 120, 120]
        self.assertEqual(len(list(compare(mix))), 2)
        for field in ("due_ns", "read_ns"):
            second["mix"][field] += 3
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "conflicting"):
                list(compare(mix))
            second["mix"][field] -= 3


def track(*changes):
    return dict(xruns=list(changes), states=["ordered"]*(len(changes)+1),
                wait_ns=[0]*(len(changes)+1))


class RouteEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.mix = fixture()
        self.route = dict(status="matched", first_edge=3, edges=2,
                          capture=track(0, 2), player=track(0, 0), monitor=track(0, 0))
        self.mix["callbacks"]["system"]["gaps"][0]["route"] = self.route

    def route_result(self):
        row, = compare(self.mix)
        return row["route"]

    def test_rise_edge_count_is_separate_from_counter_increment(self):
        self.route["capture"]["states"][2] = "wake_before_signal"
        self.route["capture"]["wait_ns"][2] = None
        result = self.route_result()
        self.assertEqual(result["status"], "capture_only")
        self.assertEqual(result["capture_rises"], [4])
        self.assertEqual(result["xruns"], dict(capture=2, player=0, monitor=0))
        self.assertEqual(result["states_at_rise"]["capture"], ["wake_before_signal"])
        self.route["monitor"]["xruns"][0] = 1
        self.assertEqual(self.route_result()["status"], "both")

    def test_upstream_unknown_and_unmatched_boundaries_are_not_zero(self):
        self.route["player"] = dict(xruns=[None, None], states=["ordered", "absent", "ordered"],
                                    wait_ns=[0, None, 1])
        result = self.route_result()
        self.assertEqual(result["status"], "unknown")
        self.assertIsNone(result["xruns"]["player"])
        self.route.clear()
        self.route["status"] = "unmatched"
        self.assertEqual(self.route_result(), dict(status="unmatched"))

    def test_microphone_source_only_and_neither(self):
        from lite_callback_windows import route_evidence

        route = dict(status="matched", first_edge=4, edges=1, capture=track(0), source=track(1))
        events = {4: self.mix["events"][0]}
        self.assertEqual(route_evidence("microphone", route, events)["status"], "upstream_only")
        route["source"] = track(0)
        self.assertEqual(route_evidence("microphone", route, events)["status"], "neither")

    def test_reject_mislabeled_edges_missing_or_invalid_snapshots(self):
        for field, values in (("xruns", [1, 2]), ("xruns", [0, 1]), ("xruns", [None, 2]),
                              ("wait_ns", [0, None, 0]), ("states", ["ordered"])):
            self.route["capture"] = track(0, 2)
            self.route["capture"][field] = values
            with self.subTest(field=field, values=values), self.assertRaises(ValueError):
                self.route_result()


class PairedRiseTests(unittest.TestCase):
    def setUp(self):
        self.mix = fixture()
        gap = self.mix["callbacks"]["system"]["gaps"][0]
        gap["mix"] = dict(accepted=True)
        gap["route"] = dict(status="matched", first_edge=3, edges=2, capture=track(0, 2),
                            player=track(0, 0), monitor=track(0, 0))
        gap["route"]["capture"].update(states=["ordered", "ordered", "wake_before_signal"],
                                       wait_ns=[7, 12345, None])
        self.mix["events"][0].update(xruns=[2, 1], missing=[480, 240, 240])
        self.mix["groups"]["boundary"]["xruns"][1] = 1
        self.mix["windows"][1]["missing"] = [240, 240, 240]
        self.mix["loss_spans"]["microphone"] = [[480, 720]]
        self.peer = dict(gap, start=480, frames=240, overlap=240,
                         route=dict(status="matched", first_edge=4, edges=1,
                                    capture=track(1), source=track(0)))
        self.mix["callbacks"]["microphone"]["gaps"].append(self.peer)

    def test_different_gap_starts_and_counter_sizes_share_one_edge(self):
        row, = paired_rises(self.mix)
        self.assertEqual((row["edge"], row["xruns"]), (4, [2, 1]))
        self.assertEqual(row["system"]["before_wait_ns"], 12345)
        self.assertIsNone(row["system"]["after_wait_ns"])
        self.assertEqual(row["system"]["prior_delta"], 0)
        self.assertIsNone(row["microphone"]["prior_delta"])

    def test_missing_peer_details_do_not_erase_its_counter(self):
        self.peer["route"] = dict(status="unmatched")
        row, = paired_rises(self.mix)
        self.assertIsNone(row["microphone"])
        self.assertEqual(row["xruns"], [2, 1])

    def test_only_accepted_packets_provide_route_evidence(self):
        self.peer["mix"] = dict(accepted=False)
        row, = paired_rises(self.mix)
        self.assertIsNone(row["microphone"])
        self.mix["callbacks"]["system"]["gaps"][0]["mix"] = dict(accepted=None)
        self.assertEqual(list(paired_rises(self.mix)), [])

    def test_old_recordings_do_not_imply_no_rises(self):
        del self.peer["route"]
        with self.assertRaisesRegex(ValueError, "missing route"):
            list(paired_rises(self.mix))
