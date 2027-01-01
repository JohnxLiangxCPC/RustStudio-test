"""Keep EMPTY samples, callback types and rejected clock timelines separate."""
from copy import deepcopy
import unittest

from full_hd_empty_returns import summarize


def fixture():
    cb = dict(count=1, routes=["empty_sized"], wait_ns=5_000_000)
    gap = dict(start=40, frames=256, prior_frames=128, shared_frames=256, driver_step=384,
               empty="positioned", wait_ns=100, empty_span=dict(
                   chunks=1, offset=128, frames=128, overlap=128, uncovered=128, trailing=0),
               dispatch=dict(intervening=1, earlier=dict(callback=cb), poll_ns=dict(wait=0)))
    window = dict(exact=dict(system=0, microphone=0), unique=True, span=384, position=384, omitted=0,
                  partial=dict(system=[], microphone=[]), xruns=dict(system=0, microphone=0),
                  offset_ns=10, span_ns=8_000_000)
    return dict(stage="profile", packets=dict(system=dict(gaps=[gap]), microphone=dict(gaps=[deepcopy(gap)])),
                discontinuity=dict(unaligned=dict(repeat_details=[window])),
                aac_losses=[dict(start=40, frames=256, inputs=dict(system=[0], microphone=[0]))])


def recorder_pair():
    take = fixture()
    del take["discontinuity"]
    take.update(stage="complete", gap_trace=True, profiler=False, capture=dict(both=256))
    for route, track in take["packets"].items():
        gap, = track["gaps"]
        gap.update(driver_minus_raw_start=0, driver_minus_raw_end=0)
        system = route == "system"
        routes = ["peer_empty", "empty_sized"] if system else ["empty_sized", "peer_empty"]
        gap["dispatch"].update(
            intervening=2, callback_cycle_ns=[50_000, 50_050],
            poll_ns=dict(intervening=5_542_000, before=500, wait=2_000_000, after=2500, between_polls=5000),
            earlier=dict(callback=dict(count=2, routes=routes, waits_ns=[5_500_000, 2000],
                                       wait_ns=5_502_000, wall_ns=5_542_000, before_ns=3000, after_ns=37_000,
                                       before_first_ns=5_530_000,
                                       last_route=dict(index=int(system), lead_ns=1000 if system else 15_000))))
    return take


class RecorderClocks(unittest.TestCase):
    def test_shared_wait_intersects_both_expected_ticks(self):
        from full_hd_empty_returns import recorder_clocks
        take = recorder_pair()
        row = recorder_clocks(take)
        self.assertEqual(row["double_clocks"], dict(matched=256, different=0, unverified=0))
        event, = row["events"]
        self.assertEqual(event["poll"], dict(wait_ns=5_500_000, exit_ns=[-2_000_000, -1_967_950],
                                             first="inside", second="inside", system_ns=[-1_954_000, -1_953_950],
                                             microphone_ns=[-1_968_000, -1_967_950]))
        gap = take["packets"]["microphone"]["gaps"][0]
        gap.update(driver_minus_raw_start=1, driver_minus_raw_end=1)
        event, = recorder_clocks(take)["events"]
        self.assertIsNone(event["poll"])
        self.assertEqual(event["clocks"], "different")
        gap["driver_step"] = 383
        self.assertEqual(recorder_clocks(take)["double_clocks"]["unverified"], 256)

    def test_missing_and_ambiguous_waits_do_not_become_zero(self):
        from full_hd_empty_returns import recorder_clocks
        take = recorder_pair()
        cb = take["packets"]["system"]["gaps"][0]["dispatch"]["earlier"]["callback"]
        cb["waits_ns"] = [5_499_999, 2001]
        self.assertIsNone(recorder_clocks(take)["events"][0]["poll"])
        del cb["waits_ns"]
        self.assertIsNone(recorder_clocks(take)["events"][0]["poll"])
        cb["waits_ns"] = [5_500_000, 2001]
        with self.assertRaisesRegex(ValueError, "callback waits"):
            recorder_clocks(take)

    def split_pair(self):
        from full_hd_empty_returns import recorder_clocks

        take = recorder_pair()
        first, last = (take["packets"][k]["gaps"][0]["dispatch"] for k in ("microphone", "system"))
        first.update(intervening=1, poll_ns=dict(intervening=5_540_000, before=500, wait=2_000_000, after=2500,
                                                between_polls=5000, first_to_input=0))
        first["earlier"]["callback"] = dict(count=1, routes=["empty_sized"], wait_ns=5_500_000,
                                            wall_ns=5_540_000, before_ns=3000, after_ns=37_000,
                                            before_first_ns=5_510_000, last_route=dict(index=0, lead_ns=32_000))
        last.update(callback_cycle_ns=[77_000, 77_050], poll_ns=dict(intervening=7_548_000, before=1000,
                    wait=16_000, after=3000, between_polls=7000, first_to_input=0))
        cb = last["earlier"]["callback"]
        cb.update(routes=["empty_sized", "peer_pcm"], waits_ns=[5_500_000, 2_000_000], wait_ns=7_500_000,
                  wall_ns=7_548_000, before_ns=3500, after_ns=44_500, before_first_ns=7_513_000,
                  last_route=dict(index=0, lead_ns=2_040_000))

        def poll():
            return recorder_clocks(take)["events"][0]["poll"]

        return take, first, last, cb, poll

    def test_prior_peer_and_returning_peer_straddle_one_empty_poll(self):
        take, first, last, cb, poll = self.split_pair()
        first["intervening"] = 2
        first["poll_ns"]["intervening"] += 107_000
        early = first["earlier"]["callback"]
        early.update(count=2, routes=["peer_pcm", "empty_sized"], waits_ns=[100_000, 5_500_000],
                     wait_ns=5_600_000, wall_ns=5_647_000, before_ns=4000, after_ns=43_000,
                     before_first_ns=5_614_000, last_route=dict(index=1, lead_ns=32_000))
        self.assertEqual(poll()["split_pcm"], dict(first="microphone", callback_delay_ns=[26950, 27050],
                                                   prior_peer_wait_ns=100_000))
        self.assertEqual(poll()["exit_ns"], [-1_992_000, -1_991_950])
        self.assertEqual(poll()["wait_ns"], 5_500_000)
        for data, key, bad in ((early, "before_first_ns", 5_610_999), (cb, "before_first_ns", 7_503_000),
                               (early["last_route"], "lead_ns", 50_000), (cb["last_route"], "lead_ns", 2_045_000),
                               (last["poll_ns"], "between_polls", 1000), (early, "routes", ["peer_empty", "empty_sized"])):
            old = data[key]
            data[key] = bad
            self.assertIsNone(poll())
            data[key] = old
        tracks = take["packets"]
        tracks["system"], tracks["microphone"] = tracks["microphone"], tracks["system"]
        self.assertEqual(poll()["split_pcm"]["first"], "system")

    def test_separate_empty_polls_then_separate_pcm_polls(self):
        take, first, last, cb, poll = self.split_pair()
        first["intervening"] = 2
        first["poll_ns"]["intervening"] += 70_000
        early = first["earlier"]["callback"]
        early.update(count=2, routes=["empty_sized", "peer_empty"], waits_ns=[5_500_000, 60_000],
                     wait_ns=5_560_000, wall_ns=5_610_000, before_ns=5000, after_ns=45_000,
                     before_first_ns=5_575_000, last_route=dict(index=0, lead_ns=100_000))
        last["intervening"] = 3
        last["poll_ns"]["intervening"] += 70_000
        cb.update(count=3, routes=["peer_empty", "empty_sized", "peer_pcm"],
                  waits_ns=[5_500_000, 60_000, 2_000_000], wait_ns=7_560_000,
                  wall_ns=7_618_000, before_ns=5500, after_ns=52_500,
                  before_first_ns=7_578_000, last_route=dict(index=1, lead_ns=2_040_000))
        self.assertEqual(poll()["split_pcm"], dict(first="microphone", callback_delay_ns=[26950, 27050],
                                                   first_empty="microphone", second_empty_wait_ns=60_000,
                                                   empty_callback_delay_ns=[69950, 70050]))
        for data, key, bad in ((cb, "before_first_ns", 7_577_999), (cb, "waits_ns", [5_500_001, 59_999, 2_000_000]),
                               (early["last_route"], "lead_ns", 80_000)):
            old = data[key]
            data[key] = bad
            self.assertIsNone(poll())
            data[key] = old
        early["last_route"]["lead_ns"] = 180_000
        with self.assertRaisesRegex(ValueError, "before its poll exit"):
            poll()
        early.update(routes=["peer_empty", "empty_sized"], last_route=dict(index=1, lead_ns=20_000))
        self.assertIsNone(poll())
        cb.update(routes=["empty_sized", "peer_empty", "peer_pcm"], last_route=dict(index=0, lead_ns=2_120_000))
        self.assertEqual(poll()["split_pcm"]["first_empty"], "system")
        self.assertEqual(poll()["split_pcm"]["first"], "microphone")
        tracks = take["packets"]
        tracks["system"], tracks["microphone"] = tracks["microphone"], tracks["system"]
        self.assertEqual(poll()["split_pcm"]["first_empty"], "microphone")
        self.assertEqual(poll()["split_pcm"]["first"], "system")

    def test_peer_pcm_must_match_the_other_routes_final_poll(self):
        take, first, last, cb, poll = self.split_pair()
        self.assertEqual(poll()["split_pcm"], dict(first="microphone", callback_delay_ns=[26950, 27050]))
        self.assertEqual(poll()["wait_ns"], 5_500_000)
        take["packets"]["microphone"], take["packets"]["system"] = (
            take["packets"]["system"], take["packets"]["microphone"])
        self.assertEqual(poll()["split_pcm"]["first"], "system")
        for obj, key, bad in ((cb, "before_first_ns", 7_512_999), (cb, "waits_ns", [5_500_001, 1_999_999]),
                              (first["poll_ns"], "first_to_input", 1), (last, "callback_cycle_ns", [53000, 53050])):
            original = obj[key]
            obj[key] = bad
            self.assertIsNone(poll())
            obj[key] = original

    def test_rounded_clock_and_one_shared_callback(self):
        from full_hd_empty_returns import recorder_clocks
        take = recorder_pair()
        for track in take["packets"].values():
            data = track["gaps"][0]["dispatch"]
            data["intervening"] = 1
            data["callback_cycle_ns"] = [0, 0]
            data["poll_ns"].update(wait=2_663_667, intervening=500_000, between_polls=0)
            data["earlier"]["callback"] = dict(count=1, routes=["empty_sized"], before_ns=5000,
                                                wait_ns=490_000, after_ns=5000, wall_ns=500_000,
                                                before_first_ns=495_000)
        poll = recorder_clocks(take)["events"][0]["poll"]
        self.assertEqual((poll["first"], poll["second"]), ("outside", "uncertain"))

    def test_reject_wrong_scope_and_reused_mix_frames(self):
        from full_hd_empty_returns import recorder_clocks
        for change in (dict(profiler=True), dict(cycles={}), dict(gap_trace=False), dict(stage="profile"),
                       dict(capture=dict(both=255)), dict(double_clocks=dict(matched=0))):
            with self.subTest(change=change), self.assertRaises(ValueError):
                recorder_clocks(dict(recorder_pair(), **change))
        take = recorder_pair()
        for track in take["packets"].values():
            track["gaps"].append(dict(track["gaps"][0], start=41))
        with self.assertRaisesRegex(ValueError, "overlapping"):
            recorder_clocks(take)


class EmptyPair(unittest.TestCase):
    def test_packet_geometry_is_not_a_measured_late_arrival(self):
        from full_hd_empty_returns import pending_returns

        sizes = dict(min_frames=128, max_frames=128, size_changes=0, raw=1280, packets=10, rejected_frames=0)
        take = dict(input_sizes=dict.fromkeys(("system", "microphone"), sizes), capture=dict(frames=1),
                    aac_losses=[dict(start=214, frames=266, inputs=dict(system=[0], microphone=[])),
                                dict(start=480, frames=118, inputs=dict(system=[0]))])
        left = dict(start=214, frames=256)
        right = dict(start=598, frames=1408, prior_frames=128)
        tracks = dict(system=dict(gaps=[]), microphone=dict(gaps=[left, right]))
        reads = [dict(start=470, frames=10, microphone=dict(state="underrun", packet_gap=None))]
        def get():
            return pending_returns(take, tracks, reads)
        self.assertIsNone(get()[0]["confirmed"])
        split = left["late_prefix"] = dict(start=470, cursor=480, end=598, late_in_mix=10, available=118)
        self.assertTrue(get()[0]["confirmed"])
        split["available"] -= 1
        with self.assertRaisesRegex(ValueError, "decoded positions"):
            get()
        split["start"] -= 1
        self.assertFalse(get()[0]["confirmed"])
        for key in ("size_changes", "rejected_frames", "max_frames"):
            sizes[key] += 1
            self.assertEqual(get(), [])
            sizes[key] -= 1
        take["aac_losses"][1]["inputs"]["microphone"] = []
        self.assertEqual(get(), [])
        self.assertIsNone(pending_returns(take, tracks, None))

        # The final cursor can be the second block edge inside a long packet.
        sizes.update(min_frames=512, max_frames=512, raw=5120)
        right.update(start=982, prior_frames=512)
        left.pop("late_prefix")
        reads[0]["frames"] = 490
        take["aac_losses"] = [dict(start=470, frames=490, inputs=dict(system=[0], microphone=[]))]
        self.assertEqual(get()[0]["available"], 22)
        reads[0]["start"] += 1
        self.assertEqual(get(), [])
        reads[0].update(start=470, frames=512)
        take["aac_losses"][0]["frames"] = 512
        self.assertEqual(get(), [dict(input="microphone", gap=0, start=470, pending=512,
                                      available=0, confirmed=None, timing=None)])
        edge = left["adjacent_return"] = dict(packet=4, accepted=True, late_bins=[32, 480, 0])
        self.assertEqual(get()[0]["delivery"], dict(packet=4, late_bins=[32, 480, 0], late_minus_pending=0))
        self.assertIsNone(get()[0]["confirmed"])
        edge["late_bins"][1] -= 1
        self.assertEqual(get()[0]["delivery"]["late_minus_pending"], -1)
        edge["accepted"] = False
        with self.assertRaisesRegex(ValueError, "without rejections"):
            get()

    def test_whole_pending_confirmation_compares_the_end_not_the_later_cursor(self):
        from full_hd_empty_returns import pending_returns

        sizes = dict(min_frames=128, max_frames=128, size_changes=0, raw=1280000, packets=10000, rejected_frames=0)
        take = dict(input_sizes=dict.fromkeys(("system", "microphone"), sizes), capture=dict(frames=1800),
                    aac_losses=[dict(start=1201751, frames=128, inputs=dict(system=[], microphone=[2]))])
        edge = dict(packet=9394, accepted=True, late_bins=[128, 0, 0])
        left = dict(start=1199703, frames=2048, adjacent_return=edge)
        right = dict(start=1201879, frames=1408, prior_frames=128)
        tracks = dict(system=dict(gaps=[left, right]), microphone=dict(gaps=[]))
        reads = [dict(start=1201751, frames=128, system=dict(state="underrun", packet_gap=None))]
        def get():
            return pending_returns(take, tracks, reads)[0]
        self.assertIsNone(get()["confirmed"])
        whole = left["late_whole"] = dict(packet=9394, start=1201751, end=1201879, cursor=1201920,
                                         late_in_mix=128, available=0, timing=dict(delivery_ns=12))
        self.assertTrue(get()["confirmed"])
        self.assertEqual(get()["timing"], dict(delivery_ns=12))
        whole.update(start=1201752, end=1201880)
        self.assertFalse(get()["confirmed"])
        self.assertIsNone(get()["timing"])
        edge["packet"] += 1
        with self.assertRaisesRegex(ValueError, "adjacent gaps"):
            get()

    def test_return_context_separates_poll_timeouts_from_runnable_wait_on_each_side(self):
        from full_hd_empty_returns import return_context

        a = dict(prior_frames=128, wait_ns=9755, dispatch=dict(waited_period=False, counts=dict(timeouts=10),
                 earlier=dict(timeout=dict(count=10, wait_ns=100677538))))
        b = dict(prior_frames=128, wait_ns=2666667, dispatch=dict(counts=dict(timeouts=0)))
        tracks = dict(system=dict(gaps=[a, b]))
        bound = dict(minimum=1, maximum=2, observations=[1, 2])
        data = dict(uninterrupted=dict(gap_bounds=dict(system=[bound, None])))
        take = dict(stage="profile", discontinuity=data)
        def get():
            return return_context(take, tracks, [dict(input="system", gap=0, start=1199868)])[0]
        self.assertEqual(get()["before"], dict(xruns=[1, 2], runnable_ns=9755, reached_period=False,
                                               timeouts=10, timeout_wait_ns=100677538))
        self.assertEqual(get()["after"], dict(xruns=None, runnable_ns=2666667, reached_period=True,
                                              timeouts=0, timeout_wait_ns=None))
        self.assertIsNone(return_context(take, tracks, None))
        a["dispatch"]["counts"]["timeouts"] -= 1
        with self.assertRaisesRegex(ValueError, "timeout evidence"):
            get()
        a.update(dispatch={}, wait_ns=None, xrun_delta=0)
        self.assertIsNone(get()["before"]["reached_period"])
        self.assertIsNone(get()["before"]["timeouts"])
        take = dict(stage="complete")
        self.assertEqual(get()["before"]["xruns"], [0, 0])
        b["dispatch"]["waited_period"] = False
        with self.assertRaisesRegex(ValueError, "runnable wait"):
            get()

    def test_packet_counters_separate_unavailable_from_unresolved_rises(self):
        take = fixture()
        take["capture"] = dict.fromkeys(("system", "microphone"), 256)
        take["packets"]["microphone"]["gaps"][0]["wait_ns"] = 2_666_667
        bounds = dict(system=[dict(minimum=0, maximum=1, observations=[1, 2])], microphone=[None])
        data = dict(gap_bounds=bounds, skips=[dict(offset_ns=123, span_ns=10, missing=1)])
        take["discontinuity"] = dict(uninterrupted=data)

        def check():
            from full_hd_empty_returns import counter_coverage
            return counter_coverage(take, take["packets"])

        self.assertEqual(check()["system"]["uncertain"]["below"], 256)
        self.assertEqual(check()["microphone"]["unknown"]["reached"], 256)
        bounds["system"][0]["maximum"] = 0
        bounds["microphone"][0] = dict(minimum=1, maximum=2, observations=[2, 2])
        self.assertEqual(check()["system"]["flat"]["below"], 256)
        self.assertEqual(check()["microphone"]["rise"]["reached"], 256)
        take["aac_losses"] *= 2
        with self.assertRaisesRegex(ValueError, "counter interval"):
            check()
        take["aac_losses"].pop()
        bounds["microphone"][0]["observations"] = [1, 1]
        with self.assertRaisesRegex(ValueError, "xrun range"):
            check()
        take["discontinuity"]["unaligned"] = data
        with self.assertRaisesRegex(ValueError, "conflicting"):
            check()
        del take["discontinuity"]["unaligned"]
        data["skips"][0]["missing"] = 0
        with self.assertRaisesRegex(ValueError, "skipped sequence"):
            check()

    def test_read_waits_cross_markers_and_preserve_raw_packet_holes(self):
        take = fixture()
        tracks = take["packets"]
        self.assertIsNone(summarize(take)["reads_outside_holes"])
        tracks["shared_empty"] = dict(both=128, system_only=0, microphone_only=0, neither=128, unknown=0)
        tracks["buffered_holes"] = [dict(start=200, frames=96)]
        tracks["other_reads"] = [dict(start=40, frames=160, system="underrun", microphone="hole")]
        loss, = take["aac_losses"]
        loss.update(buffered_holes=96, empty_windows=[
            dict(marked="neither", start=40, frames=128, buffered_holes=0),
            dict(marked="both", start=168, frames=128, buffered_holes=96)])
        tracks["system"]["gaps"][0]["shared_frames"] -= 1
        rows = summarize(take)["reads_outside_holes"]
        self.assertEqual([(r["marked"], r["frames"]) for r in rows], [("neither", 128), ("both", 32)])
        self.assertEqual(rows[1]["system"]["state"], "underrun")
        self.assertEqual(rows[1]["system"]["packet_gap"]["wait_ns"], 100)
        self.assertIsNone(rows[1]["microphone"]["packet_gap"]["xrun_delta"])
        loss["inputs"]["system"] = []
        loss.pop("empty_windows")
        tracks["shared_empty"].update(both=0, neither=0, unknown=256)
        row, = summarize(take)["reads_outside_holes"]
        self.assertIsNone(row["system"]["packet_gap"])
        self.assertEqual(row["marked"], "unknown")
        span, = tracks["other_reads"]
        for change in (dict(start=41), dict(start=39), dict(frames=159), dict(system="hole"),
                       dict(microphone="invalid")):
            tracks["other_reads"] = [dict(span, **change)]
            with self.subTest(change=change), self.assertRaises(ValueError):
                summarize(take)

    def test_replay_holes_against_positions_even_when_the_half_totals_balance(self):
        from full_hd_empty_returns import buffered_coverage

        take = fixture()
        tracks = take["packets"]
        losses = take["aac_losses"]
        loss, = losses
        self.assertIsNone(buffered_coverage(tracks, losses))
        tracks["buffered_holes"] = [dict(start=96, frames=200)]
        tracks["shared_empty"] = dict(both=128, system_only=0, microphone_only=0, neither=128, unknown=0)
        loss.update(buffered_holes=200, empty_windows=[
            dict(marked="neither", start=40, frames=128, buffered_holes=72),
            dict(marked="both", start=168, frames=128, buffered_holes=128)])
        self.assertEqual(buffered_coverage(tracks, losses), dict(tracks["shared_empty"], neither=72))
        tracks["buffered_holes"][0]["start"] -= 1
        with self.assertRaisesRegex(ValueError, "decoded part"):
            buffered_coverage(tracks, losses)
        tracks["buffered_holes"][0]["start"] += 1
        tracks["buffered_holes"].append(dict(start=300, frames=1))
        with self.assertRaisesRegex(ValueError, "incomplete"):
            buffered_coverage(tracks, losses)
        tracks["buffered_holes"].pop()
        loss["empty_windows"][1]["marked"] = "unknown"
        with self.assertRaisesRegex(ValueError, "boundaries"):
            buffered_coverage(tracks, losses)
        loss.pop("empty_windows")
        tracks["system"]["gaps"][0]["empty"] = "untraced"
        tracks["shared_empty"].update(neither=0, both=0, unknown=256)
        self.assertEqual(buffered_coverage(tracks, losses)["unknown"], 200)

    def test_keep_unknown_levels_and_validate_each_decoded_speaker(self):
        take = fixture()
        self.assertIsNone(summarize(take)["pairs"][0]["decoded"])
        loss, = take["aac_losses"]

        def window(level, restart, delta):
            return dict(restart_frames=restart, max_difference=delta,
                        independent=dict(rms=[level, .25]), continuous=dict(rms=[.25, level]))

        loss["missing"] = window(2**-.5, 35, 1)
        loss["empty_windows"] = [
            dict(start=40, frames=128, marked="neither", **window(0, 0, .25)),
            dict(start=168, frames=128, marked="both", **window(1, 35, 1))]
        def read():
            return summarize(take)["pairs"][0]["decoded"]

        self.assertEqual(read()["marked"]["restart_frames"], 35)
        a, b = loss["empty_windows"]
        for field, value in (("marked", "system_only"), ("start", 167), ("restart_frames", 34),
                             ("max_difference", .5), ("continuous", dict(rms=[.25, .75])),
                             ("independent", dict(rms=[float("nan"), .25])), ("buffered_holes", 1)):
            with self.subTest(field=field), self.assertRaises(ValueError):
                loss["empty_windows"][1] = dict(b, **{field: value})
                read()
        loss["empty_windows"][1] = b
        a["buffered_holes"], b["buffered_holes"], loss["buffered_holes"] = 0, 128, 128
        self.assertEqual(read()["unmarked"]["buffered_holes"], 0)
        a["buffered_holes"] = 1
        with self.assertRaisesRegex(ValueError, "inconsistent buffered"):
            read()

    def test_preserve_failure_and_measured_zero(self):
        take = fixture()
        row = summarize(take)
        self.assertFalse(row["continuous_clock"])
        pair, = row["pairs"]
        self.assertEqual(pair["repeat"]["xruns"]["system"], 0)
        self.assertEqual(pair["waits"]["microphone"], dict(earlier_ns=5_000_000, runnable_ns=100, final_ns=0))
        take["discontinuity"]["unaligned"]["repeat_details"][0]["exact"]["system"] = None
        self.assertIsNone(summarize(take)["pairs"][0]["repeat"])
        take["stage"] = "complete"
        with self.assertRaises(ValueError):
            summarize(take)
        del take["discontinuity"]
        take["cycles"] = take.pop("packets")
        self.assertTrue(summarize(take)["continuous_clock"])

    def test_multiple_polls_or_only_one_route(self):
        take = fixture()
        gap = take["packets"]["system"]["gaps"][0]
        gap["dispatch"]["intervening"] = 2
        self.assertIsNone(summarize(take)["pairs"][0]["waits"]["system"]["earlier_ns"])
        gap["empty_span"]["offset"] = 0
        report = summarize(take)
        self.assertEqual(report["pairs"], [])
        self.assertEqual(report["candidates"], dict(system=0, microphone=1))

    def test_callback_waits_follow_the_reported_order_on_each_route(self):
        from full_hd_dispatch import attach_callback_waits

        take = fixture()
        for name, routes in (("system", ["peer_empty", "empty_sized"]),
                             ("microphone", ["empty_sized", "peer_empty"])):
            gaps = take["packets"][name]["gaps"]
            data = gaps[0]["dispatch"]
            data["intervening"] = 2
            cb = data["earlier"]["callback"]
            cb.update(count=2, routes=routes)
            line = f"{name} gap callback waits: 0 5000000 0 ns"
            for invalid in (line.replace("5000000", "4999999"), line+"\n"+line,
                            line.replace("0 5000000", "1 5000000"), line.replace(" 0 ns", " 0 0 ns")):
                with self.assertRaises(ValueError):
                    attach_callback_waits(invalid, name, gaps)
            attach_callback_waits(line, name, gaps)
            result = summarize(take)["pairs"][0]["waits"][name]
            self.assertIsNone(result["earlier_ns"])
            self.assertEqual(result["callbacks"], [dict(route=routes[0], wait_ns=5_000_000),
                                                    dict(route=routes[1], wait_ns=0)])
            cb["waits_ns"][0] -= 1
            with self.assertRaises(ValueError):
                summarize(take)
            cb["waits_ns"][0] += 1

    def test_stale_indices_or_ambiguous_clock(self):
        for mode in ("decoded", "repeat", "position", "gap"):
            take = fixture()
            details = take["discontinuity"]["unaligned"]["repeat_details"]
            if mode == "decoded":
                take["aac_losses"][0]["inputs"]["microphone"] = [1]
            elif mode == "repeat":
                details *= 2
            elif mode == "position":
                details[0]["position"] -= 1
            else:
                take["packets"]["system"]["gaps"] *= 2
            with self.assertRaises(ValueError):
                summarize(take)
