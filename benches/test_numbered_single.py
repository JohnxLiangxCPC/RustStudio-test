"""Check local-only input timing without promoting a discontinuous recording."""
from copy import deepcopy
from unittest import TestCase

from full_hd_schedule import ROUNDING_NS
from numbered_single import input_window, single_window


def fixture():
    parts = dict(wait=5_000_000, after=2000, first_to_input=200, input_to_dequeue=60)
    dispatch = dict(poll_ns=parts, callback_cycle_ns=[102_000, 102_025], waited_period=False)
    gap = dict(start=90, frames=128, shared_frames=128, prior_frames=128, driver_step=256,
               driver_minus_raw_start=10, driver_minus_raw_end=10, returning=21,
               dispatch=dispatch, wait_ns=600_000)
    prior = dict(signal_state="previous", signal_ns=-500_000, wake_ns=None)
    following = dict(signal_state="previous", signal_in_cycle_ns=30_000, wake_ns=71_000)
    rows = [dict(offset=t, samples=[dict(system=s, microphone=deepcopy(s))])
            for t, s in zip((-128, 0, 128), ({}, prior, following), strict=True)]
    return gap, dict(timing=rows)


def continuous(gap):
    d = gap["dispatch"]
    d["order"] = dict(prior_driver_ns=-2_000_000, return_driver_ns=10_000, scheduled_ns=500,
                      prior_input_ns=-499_500, return_input_ns=30_500, exit_ns=[100_000, 100_025],
                      dequeue_ns=[102_260, 102_285])
    d["signals"] = dict(preceding=dict(cycle=20, exit_minus_signal_ns=[599_500, 599_525]),
                        returning=dict(cycle=21, observed=22, exit_minus_signal_ns=[69_500, 69_525],
                                       wake_ns=71_000))
    d["spacing"] = dict(gap=dict(driver_ns=2_010_000, input_ns=530_000))


class Single(TestCase):
    def test_common_origin_and_rounding(self):
        gap, event = fixture()
        row = input_window(gap, event, "system")
        self.assertEqual(row["source"], "local")
        self.assertEqual(row["spacing_ns"], 530_000)
        self.assertEqual(row["runnable_minus_spacing_ns"], 70_000)
        self.assertIs(row["both_inside"], True)
        self.assertEqual(row["exit_minus_prior_minus_runnable_ns"], [-ROUNDING_NS, 25+ROUNDING_NS])
        self.assertEqual(row["awake_minus_exit_ns"], [975-ROUNDING_NS, 1000+ROUNDING_NS])
        self.assertEqual(row["callback_minus_awake_ns"], [1200-ROUNDING_NS, 1225+ROUNDING_NS])
        gap["dispatch"]["poll_ns"]["wait"] = 600_025+ROUNDING_NS
        self.assertIsNone(input_window(gap, event, "system")["both_inside"])

    def test_continuous_outside_local_window_and_cross_check(self):
        gap, event = fixture()
        continuous(gap)
        row = input_window(gap, None, "system")
        self.assertEqual(row["source"], "continuous")
        self.assertEqual(row["callback_minus_awake_ns"], [700, 725])
        self.assertEqual(input_window(gap, event, "system"), dict(row, source="both"))
        event["timing"][1]["samples"][0]["system"]["signal_ns"] += 1
        with self.assertRaises(ValueError):
            input_window(gap, event, "system")

    def test_repeated_or_missing_tick_cannot_supply_a_pair(self):
        for i in range(3):
            gap, event = fixture()
            samples = event["timing"][i]["samples"]
            samples *= 2
            self.assertIsNone(input_window(gap, event, "system"))
            samples.clear()
            self.assertIsNone(input_window(gap, event, "system"))

    def test_missing_wake_and_unrelated_peer(self):
        gap, event = fixture()
        sample = event["timing"][-1]["samples"][0]
        sample["system"]["wake_ns"] = None
        sample["microphone"]["signal_state"] = "current"
        pair = single_window(gap, [gap], event)
        self.assertIsNone(pair["microphone"])
        self.assertIsNone(pair["system"]["callback_minus_awake_ns"])
        self.assertIsNone(pair["system"]["awake_minus_exit_ns"])
        self.assertEqual(pair["system"]["spacing_ns"], 530_000)
        self.assertIsNone(single_window(gap, [gap, gap], event))
        for change in (dict(start=91), dict(shared_frames=70), dict(driver_step=384),
                       dict(driver_minus_raw_end=11), dict(driver_minus_raw_start=11, driver_minus_raw_end=11)):
            self.assertIsNone(single_window(gap, [dict(gap, **change)], event))

    def test_unavailable_or_bad_poll(self):
        gap, event = fixture()
        d = gap["dispatch"]
        d["wait_cycle"] = dict(exit_ns=[100_000, 100_025], position="inside", to_dequeue_ns=2000)
        with self.assertRaises(ValueError):
            input_window(gap, event, "system")
        del d["wait_cycle"]
        d["poll_ns"]["first_to_input"] = -1
        with self.assertRaises(ValueError):
            input_window(gap, event, "system")
        del d["poll_ns"]["first_to_input"]
        self.assertIsNone(input_window(gap, event, "system"))
