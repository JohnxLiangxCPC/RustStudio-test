import unittest

from linux_cut_dispatch import delivery_details


TEXT = """system gap buffer: 0 prior 512 frames held 20 ns, next dequeue 48000000 ns after return
system gap dispatch: 0 elapsed 48000022 ns, CPU 9000 ns, runnable wait 10666666 ns, timeslices 3
system gap mix: 0 block 94560 due -27000 ns, read 110 ns from delivery
system gap late: 0 packet 184 prior accepted [1, 2, 3], next rejected [1, 3, 4], dispatch interval 48000022 ns
microphone gap buffer: 0 prior 256 frames held 30 ns, next dequeue 3000000 ns after return
microphone gap dispatch: 0 unavailable
microphone gap mix: 0 unobserved
microphone gap late: 0 packet 184 unavailable"""


class Dispatch(unittest.TestCase):
    def test_dispatch_and_recovery_are_separate_clocks(self):
        gap = dict(start=92552, frames=2048, wait_ns=10666666)
        ranges = [dict(start=92552, frames=48, system=dict(gaps=[0, 1])),
                  dict(start=92600, frames=2000, system=dict(gaps=[0]))]
        item, = delivery_details(TEXT, "system", [gap], ranges)
        self.assertEqual((item["unique_frames"], item["ambiguous_frames"]), (2000, 48))
        self.assertEqual(item["mix"], dict(block=94560, accepted=False, due_ns=-27000, read_ns=110))
        self.assertFalse(item["dispatch"]["wait_at_least_period"])
        gap["wait_ns"] += 1
        larger = TEXT.replace("10666666", "10666667")
        item, = delivery_details(larger, "system", [gap], [])
        self.assertTrue(item["dispatch"]["wait_at_least_period"])
        self.assertEqual(item["unique_frames"], 0)

    def test_unknown_is_distinct_from_measured_zero(self):
        gap = dict(start=10, frames=256, wait_ns=None)
        item, = delivery_details(TEXT, "microphone", [gap], [])
        self.assertIsNone(item["dispatch"])
        self.assertEqual(item["mix"], dict(accepted=None))
        self.assertEqual(delivery_details("", "microphone", [], []), [])

    def test_reject_missing_reordered_and_inconsistent_records(self):
        gap = dict(start=92552, frames=2048, wait_ns=10666666)
        for bad in (TEXT.replace("block 94560", "block 94080"), TEXT.replace("buffer: 0", "buffer: 1"),
                    TEXT.replace("10666666", "0"), TEXT.replace("system gap mix:", "other:"), TEXT + "\n" + TEXT):
            with self.assertRaises(ValueError):
                delivery_details(bad, "system", [gap], [])
        with self.assertRaisesRegex(ValueError, "outside"):
            delivery_details(TEXT, "system", [gap], [dict(start=94600, frames=1, system=dict(gaps=[0]))])
