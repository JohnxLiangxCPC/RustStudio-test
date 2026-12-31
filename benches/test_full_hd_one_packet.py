"""A loss can have distinct counter charges on the return and the following cycle."""
import unittest

from full_hd_one_packet import one_packet
from lite_paired_schedule import Timeline
from test_worker_trace_pair import cycle


class OnePacket(unittest.TestCase):
    def setUp(self):
        self.records = []
        for i in range(1, 13):
            amount = int(i >= 7)+int(i >= 8)
            block = cycle(i, (amount, amount))
            block[1].update(duration=480, nsec=i*10**7, cycle=i, position=i*480)
            self.records.extend(block)
        self.text = "".join(
            f"{n} gap trace: 1 intervals, 0 omitted\n{n} gap cycles: 2400 to 3360, missing 480 input frames\n"
            for n in ("system", "microphone"))
        self.timeline = Timeline([(t*10**6, t*10**6+1, (t, 0, t),
                                   (t, 12*10**6 if t >= 65 else 0, t)) for t in range(131)])
        self.tracks = {n: dict(gaps=[dict(start=24, frames=480, prior_frames=480, driver_step=960,
                                        shared_frames=480)]) for n in ("system", "microphone")}
        self.loss = dict(start=24, frames=480, inputs=dict(system=[0], microphone=[0]))

    def run_trial(self):
        data = dict(cycles=self.tracks, aac_losses=[self.loss])
        return one_packet(data, self.records, self.timeline, 0, 130*10**6, self.text)

    def with_drivers(self):
        for i in range(12, 0, -1):
            delay = 4_000_000 if i == 6 else 100
            signal = i*10**7 + delay
            self.records.insert((i-1)*4+2, dict(type="driver", id=8, status="finished",
                                               signal=signal, awake=signal+20, finish=signal+30))
        self.timeline = Timeline([(t*10**6, t*10**6+1,
                                   (t, 3_000_000 if t >= 62 else 0, t), (t, 0, t)) for t in range(131)])

    def test_server_counters_stop_at_the_actual_missing_cycle_signal(self):
        self.with_drivers()
        row = self.run_trial()[0]["driver"]
        self.assertEqual(row["gap"]["offset_ns"], 4_000_000)
        self.assertEqual(row["gap"]["wake_ns"], 20)
        self.assertEqual(row["gap"]["spacing_ns"], 13_999_900)
        self.assertEqual(row["gap"]["through_signal"]["wait_ns"], [3_000_000, 3_000_000])
        self.assertEqual(row["gap"]["until_next_tick"]["wait_ns"], [0, 0])
        for side in ("before", "after"):
            self.assertEqual(row[side]["offset_ns"], 100)
            self.assertEqual(row[side]["through_signal"]["wait_ns"], [0, 0])

    def test_reject_bad_driver_identity_stale_wake_and_signal_on_next_tick(self):
        self.with_drivers()
        self.records[2*5+2]["id"] = 9
        self.records[5*5+2]["awake"] = 1
        self.records[8*5+2]["signal"] = 100_000_000
        row = self.run_trial()[0]["driver"]
        self.assertIsNone(row["before"])
        self.assertIsNone(row["gap"]["wake_ns"])
        self.assertIsNone(row["after"])
        self.records[5*5+2]["status"] = "triggered"
        self.assertIsNone(self.run_trial()[0]["driver"]["gap"])

    def test_missing_driver_and_overlapping_control_preserve_worker_bounds(self):
        row = self.run_trial()[0]
        self.assertEqual(row["driver"], dict(before=None, gap=None, after=None))
        self.with_drivers()
        self.records[2*5+1]["cycle"] += 1
        row = self.run_trial()[0]
        self.assertIsNone(row["driver"]["before"])
        self.assertIsNotNone(row["driver"]["after"])
        self.assertIsNotNone(row["whole"])

    def test_separate_following_rise_and_exclude_it_from_controls(self):
        row, = self.run_trial()
        self.assertTrue(row["matched"])
        self.assertEqual(row["returning"], dict(system=1, microphone=1))
        self.assertEqual(row["following"], row["returning"])
        self.assertEqual(row["xruns"], row["returning"])
        self.assertEqual(row["change"]["capture"]["wait_ns"], "higher")
        self.assertEqual(row["change"]["server"]["wait_ns"], "equal")

    def test_repeat_and_wrong_driver_step_leave_candidate_unmatched(self):
        self.records[5*4+1]["nsec"] = 50*10**6
        self.assertFalse(self.run_trial()[0]["matched"])
        self.records[5*4+1]["nsec"] = 60*10**6
        self.tracks["microphone"]["gaps"][0]["driver_step"] = None
        self.assertFalse(self.run_trial()[0]["matched"])

    def test_overlapping_peer_or_changed_control_is_unknown(self):
        self.records[2*4+1]["cycle"] += 1
        self.text = self.text.replace("microphone gap trace: 1", "microphone gap trace: 2")
        self.text += "microphone gap cycles: 3360 to 4320, missing 480 input frames\n"
        self.tracks["microphone"]["gaps"].append({})
        row, = self.run_trial()
        self.assertTrue(row["matched"])
        self.assertIsNone(row["before"])
        self.assertIsNone(row["after"])
        self.assertIsNone(row["following"])
        self.assertEqual(row["change"]["capture"]["wait_ns"], "unknown")

    def test_only_whole_dual_losses_with_complete_history(self):
        self.loss["inputs"].pop("microphone")
        self.assertEqual(self.run_trial(), [])
        self.loss["inputs"]["microphone"] = [0]
        self.tracks["system"]["gaps"][0]["shared_frames"] -= 1
        self.assertEqual(self.run_trial(), [])
        self.tracks["system"]["gaps"].clear()
        with self.assertRaisesRegex(ValueError, "missing packet"):
            self.run_trial()
