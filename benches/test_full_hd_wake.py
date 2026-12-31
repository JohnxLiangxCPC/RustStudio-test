import unittest

from full_hd_wake import summarize
from test_full_hd_return_order import gap


def example():
    tracks, pairs = {}, {}
    for name in ("system", "microphone"):
        g = gap(60, 100, 70)
        g["wait_ns"] = 1250
        d = g["dispatch"]
        d.update(callback_cycle_ns=[130, 140], waited_period=False,
                 poll_ns=dict(wait=4000, after=30, first_to_input=30, input_to_dequeue=10))
        d["order"].update(prior_driver_ns=-1200, return_driver_ns=50, prior_input_ns=-1155)
        d["signals"]["preceding"] = dict(cycle=11, exit_minus_signal_ns=[1255, 1265])
        tracks[name] = dict(gaps=[g])
        pairs[name] = [dict(returning_ns=[170, 180], read=dict(capture=[0, 1250]),
                            through_driver_max_ns=1000, after_driver_min_ns=250)]
    return dict(stage="complete", capture=dict(both=128), cycles=tracks, paired_workers=dict(packets=pairs))


class RecorderPeerWaits(unittest.TestCase):
    def setUp(self):
        from full_hd_wake import recorder_peer_returns
        self.parse = recorder_peer_returns
        self.cb = dict(count=1, routes=["peer_pcm"], before_ns=1000, wait_ns=4_500_000,
                       after_ns=9000, wall_ns=4_510_000, before_first_ns=4_507_000)
        self.parts = dict(before=1000, wait=2000, after=5000, first_to_input=70, input_to_dequeue=150,
                          between_polls=10000, intervening=4_510_000)
        self.data = dict(intervening=1, earlier=dict(callback=self.cb), poll_ns=self.parts,
                         callback_cycle_ns=[350_000, 350_100])
        self.gap = dict(start=256, frames=128, prior_frames=128, shared_frames=0, empty="none", driver_step=256,
                        driver_minus_raw_start=-1, driver_minus_raw_end=-1, wait_ns=1300, dispatch=self.data)
        self.loss = dict(gap=0, start=256, frames=128)
        self.take = dict(stage="complete", profiler=False, gap_trace=True, packets=dict(
            microphone=dict(losses=[self.loss], gaps=[self.gap]), system=dict(losses=[], gaps=[])))

    def test_known_order(self):
        row, = self.parse(self.take)
        case, = row["cases"]
        self.assertEqual(row["input"], "microphone")
        self.assertEqual(case["peer_callback_ns"], [329000, 339100])
        self.assertEqual(case["callback_delay_ns"], [11070, 21070])
        self.assertTrue(case["peer"]["missing_inside"])
        self.assertTrue(case["peer"]["return_inside"])
        self.assertFalse(row["final"]["return_inside"])
        self.data["callback_cycle_ns"] = [17000, 17100]
        case, = self.parse(self.take)[0]["cases"]
        self.assertIsNone(case["peer"]["return_inside"])

    def test_ready_order_is_unobserved(self):
        self.data["intervening"] = 2
        self.parts["intervening"] += 1_000_000
        self.data["earlier"]["other"] = dict(count=1, interrupted=0, wall_ns=1_000_000,
            before_ns=2000, wait_ns=990000, after_ns=8000, ready=dict(count=1, wait_ns=990000, wall_ns=1_000_000))
        a, b = self.parse(self.take)[0]["cases"]
        self.assertEqual([a["ready_first"], b["ready_first"]], [False, True])
        self.assertEqual(a["callback_delay_ns"], [1011070, 1021070])
        self.assertEqual(b["callback_delay_ns"], [11070, 21070])
        for case in (a, b):
            self.assertTrue(case["peer"]["missing_inside"])
            self.assertEqual(case["peer"]["return_inside"], case["ready_first"])
            self.assertNotEqual(case["ready"]["return_inside"], case["ready_first"])
        ready = self.data["earlier"]["other"]["ready"]
        for case in (a, b):
            ready["before_callback"] = case["ready_first"]
            self.assertEqual(self.parse(self.take)[0]["cases"], [case])
        ready["before_callback"] = 0
        with self.assertRaisesRegex(ValueError, "ready order"):
            self.parse(self.take)
        del ready["before_callback"]
        ready["wait_ns"] += 1
        with self.assertRaisesRegex(ValueError, "ready poll"):
            self.parse(self.take)

    def test_ready_order_needs_one_callback_and_one_ready(self):
        from full_hd_dispatch import attach_ready
        self.data.update(intervening=2)
        other = dict(count=1, interrupted=0, wall_ns=90, cpu_ns=3)
        self.data["earlier"]["other"] = other
        totals = ("system gap ready: 0 1 polls without audio callback, max result 1, "
                  "elapsed 90 ns, CPU 3 ns, wait 80 ns")
        order = "system gap ready order: 0 before callback\n"
        attach_ready(totals, "system", [self.gap])
        self.assertNotIn("before_callback", other["ready"])
        for word in ("before", "after"):
            attach_ready(order.replace("before", word)+totals, "system", [self.gap])
            self.assertIs(other["ready"]["before_callback"], word == "before")
        for bad in (order+order, order.replace("before", "unknown"), order.replace("0", "1")):
            with self.assertRaisesRegex(ValueError, "ready order"):
                attach_ready(bad+totals, "system", [self.gap])
        self.data["intervening"] = 3
        with self.assertRaisesRegex(ValueError, "ready order"):
            attach_ready(order+totals, "system", [self.gap])

    def test_only_unique_and_complete_coverage(self):
        for obj, key, bad in ((self.loss, "frames", 100), (self.gap, "driver_step", 255),
                              (self.gap, "driver_minus_raw_end", 0), (self.gap, "shared_frames", 10),
                              (self.gap, "empty", "unknown"), (self.cb, "routes", ["peer_empty"]),
                              (self.data, "intervening", 2), (self.parts, "first_to_input", None)):
            original = obj[key]
            obj[key] = bad
            self.assertEqual(self.parse(self.take), [])
            obj[key] = original
        self.take["packets"]["system"]["losses"].append(dict(start=255, frames=2))
        with self.assertRaisesRegex(ValueError, "shared"):
            self.parse(self.take)
        self.take["profiler"] = True
        with self.assertRaisesRegex(ValueError, "recorder-only"):
            self.parse(self.take)


class PairedReads(unittest.TestCase):
    def setUp(self):
        from full_hd_wake import worker_waits
        self.check = worker_waits
        self.take = example()
        for name in ("system", "microphone"):
            gap = self.take["cycles"][name]["gaps"][0]
            gap.update(wait_ns=2_666_700, xrun_delta=1)
            gap["dispatch"]["waited_period"] = True
            p = self.take["paired_workers"]["packets"][name][0]
            p.update(samples_ns=[[-5_200_000, -5_190_000], [200, 220]],
                     read=dict(pair="short_unknown", server=[0, 33], capture=[0, 2_700_000]),
                     through_driver_max_ns=0, after_driver_min_ns=2_666_700)
        self.packet = p

    def test_threshold_uses_both_upper_bounds_and_counts_a_single_gap(self):
        r = self.check(self.take)
        self.assertEqual(r["capture_excess_frames"], 128)
        event, = r["events"]
        self.assertEqual(event["driver_spacing_ns"], 1250)
        self.assertEqual(event["microphone"]["capture_minus_server_ns"], [2_666_667, 2_666_700])
        self.assertEqual(event["system"]["input_residual_ns"], [-2_665_445, -2_665_435])
        self.packet["read"]["server"][1] += 1
        self.assertEqual(self.check(self.take)["capture_excess_frames"], 0)

    def test_worker_counters_survive_ambiguous_driver_edges_without_borrowing_signals(self):
        self.take["cycles"]["system"]["gaps"][0]["dispatch"]["order"]["prior_driver_ns"] = -2_666_665
        self.assertEqual(summarize(self.take)["unmatched"], 128)
        r = self.check(self.take)
        self.assertEqual(r["capture_excess_frames"], 128)
        self.assertNotIn("driver_spacing_ns", r["events"][0])
        for n in ("system", "microphone"):
            self.assertIsNone(r["events"][0][n]["both_driver_signals_inside"])
            self.assertIsNone(r["events"][0][n]["input_residual_ns"])
        self.packet["read"] = None
        self.assertEqual(self.check(self.take)["unmatched"], 128)

    def test_notification_spacing_is_input_specific_and_checked(self):
        from capture_slice_waits import driver_comparison

        for name, size in (("system", 1215), ("microphone", 1220)):
            d = self.take["cycles"][name]["gaps"][0]["dispatch"]
            d["spacing"] = dict(gap=dict(driver_ns=1250, input_ns=size))
            d["order"]["prior_input_ns"] = 60-size
            d["signals"]["preceding"]["exit_minus_signal_ns"] = [40+size, 50+size]

        def inputs():
            return driver_comparison(self.check(self.take)["events"][0])["inputs"]

        self.assertEqual(inputs()["system"], dict(spacing_ns=1215, capture_minus_spacing_ns=2665485,
                                                  inside=True, difference="reaches",
                                                  prior_in_ready=None, return_in_final=True))
        self.assertEqual(inputs()["microphone"]["spacing_ns"], 1220)
        self.packet["read"]["server"] = [0, None]
        self.packet["read"]["pair"] = "unknown_unknown"
        self.assertEqual(inputs()["microphone"]["difference"], "unknown")
        self.packet["read"]["server"] = [2666000, None]
        self.assertEqual(inputs()["microphone"]["difference"], "below")
        d["spacing"]["gap"]["input_ns"] -= 1
        with self.assertRaises(ValueError):
            inputs()
        d["spacing"]["gap"] = None
        self.assertIsNone(inputs()["microphone"])
        self.assertEqual(inputs()["system"]["spacing_ns"], 1215)

    def test_split_notifications_use_driver_reference_and_strict_bounds(self):
        from capture_slice_waits import driver_comparison

        d = self.take["cycles"]["system"]["gaps"][0]["dispatch"]
        d["spacing"] = dict(gap=dict(driver_ns=1250, input_ns=1215))
        d["poll_ns"].update(wait=80, before=2, between_polls=3, intervening=1300)
        ready = dict(count=1, wall_ns=1300, wait_ns=1290)
        d["earlier"] = dict(other=dict(count=1, interrupted=0, before_ns=4, after_ns=6,
                                       wall_ns=1300, wait_ns=1290, ready=ready))

        def read():
            return driver_comparison(self.check(self.take)["events"][0])["inputs"]["system"]

        # Exit [100,110] and a tail of 88 ns give an earlier exit of [9,22].
        self.assertFalse(read()["inside"])
        self.assertTrue(read()["return_in_final"])
        self.assertTrue(read()["prior_in_ready"])
        d["poll_ns"]["intervening"] += 1300
        self.assertIsNone(read()["prior_in_ready"])
        d["poll_ns"]["wait"] = 50
        self.assertIsNone(read()["return_in_final"])

    def test_missing_bound_is_not_a_measured_zero(self):
        self.packet["read"].update(pair="unknown_unknown", server=[0, None])
        r = self.check(self.take)
        self.assertEqual(r["capture_excess_frames"], 0)
        self.assertIsNone(r["events"][0]["microphone"]["capture_minus_server_ns"][0])

    def test_reject_invalid_windows_and_counters(self):
        for change in (dict(server=[1, 0]), dict(server=[0, False]), dict(pair="long_long")):
            with self.assertRaises(ValueError):
                self.packet["read"].update(change)
                self.check(self.take)
            self.packet["read"].update(server=[0, 33], pair="short_unknown")
        self.packet["samples_ns"][0][1] = 200
        with self.assertRaises(ValueError):
            self.check(self.take)

    def test_rejected_clock_never_gets_wait_evidence(self):
        t = self.take
        t.pop("cycles")
        t.update(stage="profile", discontinuity={})
        self.assertEqual(self.check(t), dict(shared=128, unmatched=128, events=[],
                                            continuous_clock=False, capture_excess_frames=0))


class SignalWindows(unittest.TestCase):
    def setUp(self):
        from full_hd_wake import signal_windows
        self.analyze = signal_windows
        self.take = example()
        for side in self.take["cycles"].values():
            g, = side["gaps"]
            g["xrun_delta"] = 1
            g["dispatch"]["spacing"] = dict(gap=dict(input_ns=1215, driver_ns=1250))

    def test_short_wait_can_cover_actual_spacing_with_no_paired_reads(self):
        p, = self.take["paired_workers"]["packets"]["system"]
        p["read"] = None
        self.assertEqual(summarize(self.take)["unmatched"], 128)
        result = self.analyze(self.take)
        self.assertEqual(result["paired_frames"], 0)
        self.assertEqual(result["unmatched"], 0)
        self.assertEqual(result["shorter_than_period_frames"], 128)
        self.assertEqual(result["reaches_signal_spacing_frames"], 128)
        row, = result["events"]
        self.assertTrue(row["microphone"]["paired_read"])
        self.assertFalse(row["system"]["paired_read"])
        self.assertIsNone(row["system"]["after_driver_min_ns"])
        self.assertEqual(row["system"]["wait_minus_input_spacing_ns"], 35)
        self.assertEqual(row["system"]["cycle_position"], "uncertain")
        p["returning_ns"][0] -= 1
        with self.assertRaisesRegex(ValueError, "anchor"):
            self.analyze(self.take)

    def test_local_only_preserves_unknown_and_rejects_changed_cycle_or_counter(self):
        del self.take["paired_workers"]
        g, = self.take["cycles"]["microphone"]["gaps"]
        d = g["dispatch"]
        d["spacing"]["gap"] = None
        result = self.analyze(self.take)
        self.assertEqual(result["reaches_signal_spacing_frames"], 0)
        self.assertIsNone(result["events"][0]["microphone"]["wait_minus_input_spacing_ns"])
        d["wait_cycle"] = {}
        with self.assertRaisesRegex(ValueError, "stored wait cycle"):
            self.analyze(self.take)
        del d["wait_cycle"]
        g["xrun_delta"] = True
        with self.assertRaisesRegex(ValueError, "xrun"):
            self.analyze(self.take)

    def test_single_route_peer_poll_keeps_slack_and_separates_tick_from_signal(self):
        gap, = self.take["cycles"]["system"]["gaps"]
        gap["shared_frames"] = 0
        d = gap["dispatch"]
        cb = dict(count=1, routes=["peer_pcm"], wait_ns=1300, before_ns=10, after_ns=20,
                  wall_ns=1330, before_first_ns=1325)
        d.update(earlier=dict(callback=cb), intervening=1)
        d["poll_ns"].update(wait=40, before=10, intervening=1330, between_polls=3)
        loss = dict(inputs=dict(system=[0]), start=480, frames=128)
        self.take.update(aac_losses=[loss], capture=dict(both=0))

        def events():
            return self.analyze(self.take)["single_peer_returns"]

        event, = events()
        self.assertEqual(event["peer_poll"], dict(wait_ns=1300, exit_ns=[27, 40], first_callback_ns=[42, 55],
                                                   prior_input_inside=True, return_input_inside=False,
                                                   return_tick_inside=True, return_driver_inside=False))
        self.assertEqual(event["dequeue_minus_exit_ns"], 70)
        self.take["aac_losses"].append(loss)
        with self.assertRaisesRegex(ValueError, "duplicate"):
            events()
        self.take["aac_losses"].pop()
        cb["routes"] = ["empty_sized+peer_pcm"]
        self.assertEqual(events(), [])
        cb["routes"] = ["peer_pcm"]
        cb["before_first_ns"] = 1309
        with self.assertRaisesRegex(ValueError, "peer poll"):
            events()
        cb["before_first_ns"] = 1325
        d["intervening"] = 2
        self.assertEqual(events(), [])
        d["intervening"] = 1
        loss["frames"] = 127
        self.assertEqual(events(), [])

    def test_prior_lateness_uses_actual_offset_only_for_the_same_two_gaps(self):
        result, = self.analyze(self.take)["events"]
        self.assertEqual(result["driver_delay"]["return_ns"], 50)
        self.assertEqual(result["driver_delay"]["prior_ns"], [2655049, 2675884])
        sample = dict(start=480, frames=128, indices=dict(system=0, microphone=0),
                      matched=True, driver=dict(gap=dict(offset_ns=2665466)))
        self.take["one_packet"] = [sample]
        result, = self.analyze(self.take)["events"]
        self.assertEqual(result["driver_delay"]["prior_minus_return_ns"], [2665416, 2665416])
        sample["indices"]["system"] = 1
        with self.assertRaisesRegex(ValueError, "different input"):
            self.analyze(self.take)
        sample["indices"]["system"] = 0
        sample["driver"]["gap"]["offset_ns"] = 2655048
        with self.assertRaisesRegex(ValueError, "prior signal"):
            self.analyze(self.take)
        sample["matched"] = False
        self.assertEqual(self.analyze(self.take)["events"][0]["driver_delay"]["prior_ns"], [2655049, 2675884])

    def test_control_advantage_needs_two_independent_measurements(self):
        d = self.take["cycles"]["system"]["gaps"][0]["dispatch"]
        d["spacing"]["before"] = dict(driver_ns=1500, input_ns=1500)
        def check():
            return self.analyze(self.take)["events"][0]["system"]["shorter_than_controls_ns"]
        self.assertIsNone(check())
        d["spacing"]["after"] = dict(driver_ns=1400, input_ns=1214)
        self.assertEqual(check(), dict(driver_ns=150, input_ns=-1))
        d["spacing"]["after"]["input_ns"] = False
        with self.assertRaisesRegex(ValueError, "control signal"):
            check()

    def test_require_two_strictly_inside_notification_pairs(self):
        g, = self.take["cycles"]["system"]["gaps"]
        d = g["dispatch"]
        d["poll_ns"]["wait"] = 1265
        self.assertEqual(self.analyze(self.take)["reaches_signal_spacing_frames"], 0)
        d["poll_ns"]["wait"] += 1
        self.assertEqual(self.analyze(self.take)["reaches_signal_spacing_frames"], 128)
        self.take.pop("cycles")
        self.take.update(stage="profile", discontinuity={})
        self.assertEqual(self.analyze(self.take)["unmatched"], 128)


class WakeTiming(unittest.TestCase):
    def test_return_uses_own_callback_and_signed_calibration_bounds(self):
        take = example()
        d = take["cycles"]["system"]["gaps"][0]["dispatch"]
        d["signals"]["returning"].update(observed=13, wake_ns=100)
        row, = summarize(take)["events"]
        self.assertEqual(row["system"]["delivery"],
                         dict(state="ordered", signal_to_awake_ns=100, exit_minus_signal_ns=[40, 50],
                              awake_minus_exit_ns=[50, 60], dequeue_minus_awake_ns=[10, 20],
                              callback_minus_awake_ns=[0, 10], callback_to_dequeue_ns=10))
        self.assertEqual(row["microphone"]["delivery"]["state"], "no_wake")

    def test_inconsistent_or_uncertain_order_is_not_a_fast_return(self):
        t = example()
        d = t["cycles"]["system"]["gaps"][0]["dispatch"]
        s = d["signals"]["returning"]
        for awake, state in ((99, "outside"), (100, "uncertain"), (110, "ordered"), (164, "uncertain"),
                             (170, "uncertain"), (190, "outside")):
            s.update(observed=12, wake_ns=awake-60)
            event, = summarize(t)["events"]
            self.assertEqual(event["system"]["delivery"]["state"], state)
        self.assertEqual(event["system"]["delivery"]["dequeue_minus_awake_ns"], [-20, -10])
        d["poll_ns"] = dict(wait=4000, after=30, callback_to_dequeue=40)
        self.assertEqual(summarize(t)["events"][0]["system"]["delivery"]["state"], "unsplit")
        del d["order"]["return_input_ns"]
        d["signals"]["returning"] = None
        self.assertEqual(summarize(t)["events"][0]["system"]["delivery"], dict(state="no_signal"))

    def test_group_return_wakes_without_borrowing_from_peer(self):
        from full_hd_wake import delivery_summary
        t = example()
        d = t["cycles"]["system"]["gaps"][0]["dispatch"]
        d["signals"]["returning"].update(observed=13, wake_ns=100)
        result = delivery_summary(t)
        self.assertTrue(result["continuous_clock"])
        self.assertEqual(result["unmatched"], 0)
        system, = result["system"]
        self.assertFalse(system["waited_period"])
        self.assertEqual(system["states"], {"ordered": 1})
        self.assertEqual(system["min_awake_to_dequeue_ns"], 10)
        self.assertEqual(system["max_awake_to_dequeue_ns"], 20)
        self.assertEqual(system["max_exit_to_dequeue_ns"], 70)
        mic, = result["microphone"]
        self.assertEqual(mic["states"], {"no_wake": 1})
        self.assertNotIn("max_awake_to_dequeue_ns", mic)
        t["discontinuity"] = {}
        with self.assertRaises(ValueError):
            delivery_summary(t)
        t.pop("cycles")
        t["stage"] = "profile"
        self.assertEqual(delivery_summary(t), dict(shared=128, unmatched=128, continuous_clock=False))

    def test_invalid_return_measurements(self):
        for change in (dict(wake_ns=-1), dict(wake_ns=True), dict(observed=14), dict(observed=False)):
            t = example()
            s = t["cycles"]["microphone"]["gaps"][0]["dispatch"]["signals"]["returning"]
            s.update(observed=13, wake_ns=89)
            s.update(change)
            with self.assertRaisesRegex(ValueError, "returning wake"):
                summarize(t)
        t = example()
        d = t["cycles"]["system"]["gaps"][0]["dispatch"]
        d["signals"]["returning"].update(observed=12, wake_ns=60)
        d["poll_ns"].update(callback_to_dequeue=40, first_to_input=42)
        with self.assertRaisesRegex(ValueError, "callback timing"):
            summarize(t)

    def test_driver_and_input_clocks_are_distinct(self):
        take = example()
        d = take["cycles"]["system"]["gaps"][0]["dispatch"]
        d["order"].pop("prior_input_ns")
        row, = summarize(take)["events"]
        self.assertNotIn("input_residual_ns", row["system"])
        mic = row["microphone"]
        self.assertEqual(mic["driver_residual_ns"], [50, 60])
        self.assertEqual(mic["input_residual_ns"], [5, 15])
        self.assertEqual(mic["exit_minus_return_ns"], [50, 60])
        self.assertEqual(mic["dequeue_minus_exit_ns"], 70)
        self.assertTrue(mic["both_inside"])
        self.assertTrue(mic["compressed"])

    def test_no_guess_at_touching_or_unobserved_boundaries(self):
        take = example()
        d = take["cycles"]["system"]["gaps"][0]["dispatch"]
        d["poll_ns"]["wait"] = 1300
        self.assertIsNone(summarize(take)["events"][0]["system"]["both_inside"])
        d["poll_ns"]["wait"] = 1299
        self.assertFalse(summarize(take)["events"][0]["system"]["both_inside"])
        d["order"]["prior_driver_ns"] = -2_666_665
        self.assertEqual(summarize(take)["unmatched"], 128)
        take = example()
        take["paired_workers"]["packets"]["microphone"][0]["read"] = None
        self.assertEqual(summarize(take)["unmatched"], 128)
        take["discontinuity"] = {}
        self.assertEqual(summarize(take)["events"], [])

    def test_only_ready_poll_can_have_callbacks_on_either_side(self):
        from full_hd_wake import earlier_ready
        ready = dict(count=1, wall_ns=100, wait_ns=90)
        other = dict(count=1, interrupted=0, before_ns=4, after_ns=6, ready=ready,
                     wait_ns=90, wall_ns=100)
        parts = dict(intervening=120, between_polls=3, before=2, wait=5)
        d = dict(order={}, earlier=dict(other=other), poll_ns=parts)

        def read(b):
            return earlier_ready(d, [100, 101], -1, b)

        self.assertEqual(read(63), dict(wait_ns=90, both_inside=True, exit_minus_return_ns=[1, 25]))
        self.assertIsNone(read(64)["both_inside"])
        self.assertFalse(read(89)["both_inside"])
        parts["intervening"] = 100
        d["order"]["ready_exit_ns"] = [84, 88]
        self.assertTrue(read(83)["both_inside"])
        parts["intervening"] = 101
        with self.assertRaisesRegex(ValueError, "exit"):
            read(63)
        parts["intervening"] = 99
        with self.assertRaisesRegex(ValueError, "duration"):
            read(63)
        other["count"] = 2
        self.assertIsNone(read(63))
        other["count"] = 1
        ready["wait_ns"] = None
        self.assertIsNone(read(63))

    def test_reject_inconsistent_records(self):
        for key, value in (("prior_driver_ns", -2000), ("prior_input_ns", -1000), ("exit_ns", [101, 111])):
            take = example()
            take["cycles"]["system"]["gaps"][0]["dispatch"]["order"][key] = value
            with self.assertRaises(ValueError):
                summarize(take)
        for key, value in (("read", dict(capture=[0, 1249])), ("returning_ns", [171, 181]),
                           ("after_driver_min_ns", 251)):
            take = example()
            take["paired_workers"]["packets"]["system"][0][key] = value
            with self.assertRaises(ValueError):
                summarize(take)

    def test_exact_half_is_not_compressed_and_negative_differences_survive(self):
        take = example()
        take["capture"]["both"] = 480
        for name in ("system", "microphone"):
            g = take["cycles"][name]["gaps"][0]
            g.update(prior_frames=480, frames=480, shared_frames=480, driver_step=960, wait_ns=5_000_100)
            g["dispatch"]["order"]["prior_driver_ns"] = -4_999_950
            p = take["paired_workers"]["packets"][name][0]
            p["read"]["capture"] = [0, None]
            p["after_driver_min_ns"] = 4_999_100
        row, = summarize(take)["events"]
        self.assertFalse(row["system"]["compressed"])
        self.assertEqual(row["system"]["driver_residual_ns"], [-50, -40])
