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
