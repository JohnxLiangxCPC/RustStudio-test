"""Require strict separation from both controls and exact clock ownership."""
from copy import deepcopy
import unittest

from full_hd_empty_schedule import analyze, bounds, compare, read_boundaries
from test_full_hd_empty_returns import fixture


def sample(lo, hi):
    def row(ns):
        return None if ns is None else dict(server=[20, ns, 2], capture=[5, 0, 1])

    return dict(inner=row(lo), outer=row(hi), pair="short_short" if hi is not None else "unknown_unknown")


def trial():
    take = fixture()
    window, = take["discontinuity"]["unaligned"]["repeat_details"]
    window.update(offset_ns=12_000_000, steps=[dict(duration=128)]*4,
                  adjacent=dict(before=dict(offset_ns=4_000_000, span_ns=8_000_000, periods=3),
                                after=dict(offset_ns=20_000_000, span_ns=8_000_000, periods=3)))
    control = sample(0, 5)
    take["paired_workers"] = dict(repeats=[dict(
        whole=sample(6, 10), initial=sample(0, 1), before=control, after=sample(1, 6),
        adjacent=dict(before=control, after=deepcopy(control)))])
    return take


class RepeatSchedule(unittest.TestCase):
    def test_first_repeated_tick_is_separate_from_nominal_packet_times(self):
        from test_full_hd_empty_returns import recorder_pair

        take = trial()
        take["packets"] = recorder_pair()["packets"]
        w, = take["discontinuity"]["unaligned"]["repeat_details"]
        # The callback trace requires a measured repeated clock, not just nominal periods.
        with self.assertRaisesRegex(ValueError, "invalid repeated driver steps"):
            analyze(take)

        def locate(distance):
            w["steps"] = [dict(duration=128, elapsed_ns=t) for t in (8_000_000-distance, 0, 0, distance)]
            return analyze(take)["pairs"][0]["empty_poll"]

        poll = locate(2_666_666)
        self.assertEqual(poll["exit_from_repeat_ns"], [656248, 709134])
        self.assertEqual((poll["first_repeat"], poll["first"], poll["second"]), ("inside", "inside", "inside"))
        self.assertEqual(locate(1_000_000)["first_repeat"], "outside")
        self.assertEqual(locate(2_000_000)["first_repeat"], "uncertain")
        self.assertEqual(locate(7_700_000)["first_repeat"], "outside")

    def test_split_wait_does_not_sum_shared_upper_bounds(self):
        from full_hd_empty_schedule import split_wait

        self.assertEqual(split_wait([5, 5], [0, 5], [0, 5])["placement"], "unresolved")
        self.assertEqual(split_wait([5, 5], [0, 5], [0, 0]),
                         dict(before_ns=[5, 5], after_ns=[0, 0], placement="before"))
        self.assertEqual(split_wait([5, 5], [0, 0], [0, 5])["placement"], "after")
        self.assertEqual(split_wait([5, 5], [0, 2], [0, 4])["placement"], "both")
        self.assertEqual(split_wait([0, 0], [0, 4], [0, 4])["placement"], "none")
        self.assertIsNone(split_wait([5, 5], [None, 5], [0, 0]))
        for bad in ([2, 4], [11, 12], [True, 3], [5, 4]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                split_wait(bad, [3, 5], [2, 5])

    def test_repeat_callback_offsets_and_charge_evidence_are_independent(self):
        from full_hd_empty_schedule import callback_evidence

        gap = dict(prior_frames=128, dispatch=dict(
            intervening=1, callback_cycle_ns=[58464, 58514],
            earlier=dict(callback=dict(count=1, routes=["empty_sized"], wall_ns=5413457, before_first_ns=5402531)),
            poll_ns=dict(intervening=5413457, between_polls=7351, before=2354, wait=2554090, after=5468)))
        w = dict(span_ns=8000000, steps=[dict(elapsed_ns=t) for t in (5333334, 0, 0, 2666666)])
        old = callback_evidence(gap, {}, w)
        self.assertEqual(old["from_first_repeat_ns"], [134523, 173686])
        self.assertIsNone(old["waits"])
        def measure(x):
            return dict(server=[x, x], capture=[0, 0], pair="short_short")
        recorded = dict(before=measure(12), after=measure(0), offset_ns=old["offset_ns"])
        packet = dict(dequeue=measure(12), empty_callback=recorded)
        result = callback_evidence(gap, packet)
        self.assertNotIn("from_first_repeat_ns", result)
        self.assertEqual(result["waits"]["server"]["placement"], "before")
        self.assertEqual(result["waits"]["capture"]["placement"], "none")
        recorded["before"]["pair"] = "long_short"
        with self.assertRaisesRegex(ValueError, "wait label"):
            callback_evidence(gap, packet)
        recorded["offset_ns"][0] += 1
        with self.assertRaisesRegex(ValueError, "position"):
            callback_evidence(gap, packet)
        w["steps"][1]["elapsed_ns"] = 1
        with self.assertRaisesRegex(ValueError, "driver steps"):
            callback_evidence(gap, {}, w)

    def test_repeat_charge_requires_strict_order_and_two_overlapping_intervals(self):
        from full_hd_empty_schedule import repeat_charges

        prior = dict(before_ns=[6, 10], after_ns=[0, 2])
        event = dict(waits=dict(server=prior, capture=None), offset_ns=[-1900000, -1800000],
                     from_first_repeat_ns=[750000, 900000])
        packet = dict(prior_ns=[-7950000, -7940000], returning_ns=[20000, 21000])
        def check():
            return repeat_charges(event, packet, 8000000, 5333334,
                                  bounds(sample(2, 3), 128), bounds(sample(12, 13), 128))

        self.assertEqual(check(), dict(server=[7, 10], capture=None))
        prior.update(before_ns=[12, 14])
        self.assertEqual(check()["server"], [9, 11])
        prior.update(before_ns=[15, 18])
        with self.assertRaisesRegex(ValueError, "inconsistent repeated"):
            check()
        prior.update(before_ns=[6, 10])
        for key, value in (("prior_ns", [-7990000, -7900000]), ("prior_ns", [-3000000, -2670000]),
                           ("returning_ns", [10000, 11000])):
            old, packet[key] = packet[key], value
            self.assertIsNone(check())
            packet[key] = old
        event["from_first_repeat_ns"][0] = 0
        self.assertIsNone(check())
        event["from_first_repeat_ns"][0] = 750000
        event["offset_ns"][1] = -10418
        self.assertIsNone(check())

    def test_indexed_pair_reconstructs_order_and_charges_on_a_shared_driver_clock(self):
        take = trial()
        w, = take["discontinuity"]["unaligned"]["repeat_details"]
        w["steps"] = [dict(duration=128, elapsed_ns=t) for t in (5333334, 0, 0, 2666666)]
        schedule = take["paired_workers"]
        schedule["repeats"][0].update(whole=sample(10, 10), initial=sample(0, 0))
        reads = schedule["packets"] = {}

        def measure(x):
            return dict(server=[x, x], capture=[0, 0], pair="short_short")

        for name, lead, charge in (("system", 24000, 7), ("microphone", 21000, 9)):
            gap, = take["packets"][name]["gaps"]
            cb = gap["dispatch"]["earlier"]["callback"]
            cb.update(wall_ns=5100000, before_first_ns=5070000, last_route=dict(index=0, lead_ns=lead))
            gap["dispatch"].update(callback_cycle_ns=[100000, 100050],
                                   poll_ns=dict(before=1000, wait=2500000, after=2000,
                                                between_polls=0, intervening=5100000))
            reads[name] = [dict(prior_ns=[-7900000, -7899950], returning_ns=[110000, 110050],
                                dequeue=measure(10), empty_callback=dict(
                                    before=measure(charge), after=measure(10-charge),
                                    offset_ns=[-2403000-lead, -2402950-lead]))]
        pair, = analyze(take)["pairs"]
        order = pair["callback_order"]
        self.assertEqual(order["first"], "system")
        self.assertEqual(order["microphone_minus_system_ns"], [2950, 3050])
        self.assertEqual(order["workers"]["server"], dict(through_first_ns=[7, 7], between_ns=[2, 2]))
        cb["last_route"]["lead_ns"] += 1
        with self.assertRaisesRegex(ValueError, "callback position"):
            analyze(take)

    def test_compare_callback_charges_once_against_a_shared_tick(self):
        from full_hd_empty_schedule import shared_charges

        events = dict(system=dict(offset_ns=[-100, -50]), microphone=dict(offset_ns=[-45, -5]))
        charges = dict(system=dict(server=[4, 8], capture=None), microphone=dict(server=[7, 11], capture=[0, 4]))
        result = shared_charges(events, charges)
        self.assertEqual(result["first"], "system")
        self.assertEqual(result["microphone_minus_system_ns"], [5, 95])
        self.assertEqual(result["workers"]["server"], dict(through_first_ns=[4, 8], between_ns=[0, 7]))
        self.assertIsNone(result["workers"]["capture"])
        events["microphone"]["offset_ns"] = [-180, -150]
        charges["microphone"]["server"] = [1, 2]
        result = shared_charges(events, charges)
        self.assertEqual(result["first"], "microphone")
        self.assertEqual(result["workers"]["server"], dict(through_first_ns=[1, 2], between_ns=[2, 7]))
        charges["microphone"]["server"] = [9, 12]
        with self.assertRaisesRegex(ValueError, "regressing wait"):
            shared_charges(events, charges)
        events["microphone"]["offset_ns"] = [-150, -100]
        result = shared_charges(events, charges)
        self.assertIsNone(result["first"])
        self.assertEqual(result["workers"]["server"], dict(through_first_ns=[4, 8], between_ns=[1, 8]))
        charges.update(microphone=None)
        self.assertIsNone(shared_charges(events, charges)["workers"]["server"])
        events.update(microphone=None)
        self.assertIsNone(shared_charges(events, charges))

    def test_charge_before_first_read_excludes_the_shared_window(self):
        packet = dict(samples_ns=[[-4_566_242, -4_556_955], [84_479, 90_961]],
                      read=dict(capture=[373_644, 3_769_972]))
        whole = dict(capture=dict(wait_ns=[3_746_719, 3_769_972]))
        def result():
            return read_boundaries(packet, 8_000_000, 396_897, whole)

        self.assertEqual(result()["before_first_read_min_ns"], 3_349_822)
        self.assertEqual(result()["after_driver_min_ns"], 0)
        packet["through_driver_max_ns"] = 380_000
        self.assertEqual(result()["after_driver_min_ns"], 16_897)
        self.assertEqual(result()["before_first_read_min_ns"], 3_366_719)
        packet["read"]["capture"][0] = 400_000
        with self.assertRaisesRegex(ValueError, "read bounds"):
            result()

    def test_partial_or_uncertain_read_order_stays_unknown(self):
        whole = dict(capture=dict(wait_ns=[0, 100]))
        packet = dict(samples_ns=[[-80_000, -50_000], [50_000, 80_000]],
                      read=dict(capture=[0, 2_000]))
        self.assertEqual(read_boundaries(packet, 100_000, 180, whole)["after_driver_min_ns"], 80)
        self.assertIsNone(read_boundaries(packet, 90_000, 180, whole))
        self.assertIsNone(read_boundaries(packet, 100_000, None, whole))
        for a, b in ((-10_418, 50_000), (-50_000, 10_418)):
            packet["samples_ns"] = [[-80_000, a], [b, 80_000]]
            self.assertIsNone(read_boundaries(packet, 100_000, 180, whole))

    def test_separate_adjacent_and_shifted_comparisons(self):
        result = analyze(trial())
        self.assertFalse(result["continuous_clock"])
        pair, = result["pairs"]
        self.assertEqual(pair["adjacent"]["change"]["server"]["wait_ns"], "higher")
        self.assertEqual(pair["separated"]["change"]["server"]["wait_ns"], "unresolved")
        self.assertEqual(pair["separated"]["change"]["capture"]["wait_ns"], "equal")

    def test_unknown_and_one_sided_limits(self):
        center = bounds(sample(None, 3), 128)
        side = bounds(sample(5, None), 128)
        self.assertEqual(compare(center, side, side)["server"]["wait_ns"], "lower")
        self.assertEqual(compare(center, side, None)["server"]["wait_ns"], "unknown")
        self.assertEqual(compare(side, center, side)["server"]["wait_ns"], "unknown")
        with self.assertRaises(ValueError):
            bounds(sample(8, 4), 128)

    def test_reject_misaligned_or_missing_samples(self):
        for key in ("metadata", "samples", "edge", "period", "missing", "negative", "initial"):
            t = trial()
            w, = t["discontinuity"]["unaligned"]["repeat_details"]
            s, = t["paired_workers"]["repeats"]
            if key == "metadata":
                del w["adjacent"]
            elif key == "samples":
                del t["paired_workers"]["repeats"]
            elif key == "edge":
                w["adjacent"]["after"]["offset_ns"] += 1
            elif key == "period":
                w["steps"][0]["duration"] += 1
            elif key == "missing":
                w["adjacent"]["before"] = None
            elif key == "initial":
                s["initial"] = sample(11, 15)
            else:
                s["whole"]["inner"]["server"][1] = -1
            with self.subTest(key=key), self.assertRaises(ValueError):
                analyze(t)
