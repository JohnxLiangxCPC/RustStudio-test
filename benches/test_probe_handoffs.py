"""Review bounded saved handoff times with no graph, clocks, or audio."""
import unittest

from audio_device_review import review
from probe_handoffs import checked
from test_probe_adjustments import saved, TEXT


TRACE = TEXT+"""system gap dispatch: 0 elapsed 90 ns, CPU 20 ns, runnable wait 0 ns, timeslices 1
system gap handoff: 0 prior producer 10 ns consumer 50 ns, next held 300 ns producer 60 ns consumer 40 ns
system gap dispatch: 1 unavailable
system gap handoff: 1 prior producer 60 ns consumer 40 ns, next held 150 ns producer 110 ns consumer 200 ns
system returning packets: 1 of 2 traced gaps with runnable wait below prior duration, 1 unavailable, 0 of those short waits with handoff at least prior duration, peak dequeue to delivery 400 ns at gap 0 including 40 ns after dispatch
"""


class Review(unittest.TestCase):
    def test_restore_peak_by_packet_and_keep_legacy_absence(self):
        tracks = review(saved(TRACE), "synthetic")["baseline"]["tracks"]
        self.assertEqual(tracks["system"]["returning_packets"],
                         dict(short=1, unavailable=1, reached=0, retained=2, omitted=0,
                              packet=359999, gap=0, peak_ns=400, consumer_ns=40))
        self.assertEqual(tracks["microphone"]["returning_packets"],
                         dict(short=0, unavailable=0, reached=0, retained=0, omitted=0))
        self.assertNotIn("returning_packets", review(saved(), "synthetic")["baseline"]["tracks"]["system"])

    def test_only_the_retained_prefix_can_contribute_to_the_peak(self):
        data = saved(TRACE)
        track = data["system"]
        track["timestamp_gaps"] = 65
        first = track["gap_adjustments"]["events"][0]
        track["gap_adjustments"] = dict(events=[dict(first, packet=i*2) for i in range(1, 65)], omitted=1)
        first = track["gap_handoffs"][0]
        track["gap_handoffs"] = [dict(first, packet=i*2) for i in range(1, 65)]
        track["gap_handoffs"][63].update(wait_ns=9_999_999, consumer_ns=9_999_640)
        result = review(data, "synthetic")["baseline"]["tracks"]["system"]["returning_packets"]
        self.assertEqual(result, dict(short=64, reached=1, unavailable=0, retained=64, omitted=1,
                                      gap=63, packet=128, peak_ns=10_000_000, consumer_ns=9_999_640))
        for count in (63, 65):
            track["gap_handoffs"] = [dict(first, packet=i*2) for i in range(1, count+1)]
            with self.assertRaisesRegex(ValueError, "coverage"):
                review(data, "synthetic")

    def test_summary_and_boundary_disagreements(self):
        for src, dst in [("1 unavailable,", "0 unavailable,"), ("400 ns", "399 ns"),
                         ("0 prior producer 10", "0 prior producer 200"),
                         ("system gap dispatch: 1", "system gap dispatch: 0"),
                         ("system gap handoff: 1", "system gap handoff: 0")]:
            with self.subTest(change=dst), self.assertRaises(ValueError):
                saved(TRACE.replace(src, dst))

    def test_recheck_every_retained_reading_and_both_routes(self):
        for key, value in [("packet", 35), ("hold_ns", -1), ("wait_ns", True), ("consumer_ns", 2**64)]:
            data = saved(TRACE)
            data["system"]["gap_handoffs"][1][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                review(data, "synthetic")
        data = saved(TRACE)
        del data["microphone"]["gap_handoffs"]
        with self.assertRaisesRegex(ValueError, "dual-input"):
            review(data, "synthetic")
        track = data["system"]
        rows = track["gap_handoffs"]
        track["runnable_waits"] = dict(gap=dict(below=0, reached=1, unavailable=1))
        with self.assertRaisesRegex(ValueError, "totals"):
            checked(track, rows)
        del track["runnable_waits"]
        track["packet_transitions"]["events"] = [dict(packet=359999, wait_ns=None)]
        with self.assertRaisesRegex(ValueError, "inconsistent handoff wait"):
            checked(track, rows)
