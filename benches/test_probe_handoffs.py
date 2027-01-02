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


def repeated():
    data = saved(TRACE)
    track = data["system"]
    track["packet_sizes"].update(raw_frames=172800960, rejected_frames=480)
    track["packet_counts"].update(raw=360002, rejected=1)
    event = dict(packet=360001, frames=480, intact=True,
                 gap=dict(open=480, occupied=0, passed=0, expired=0, pending=0),
                 returned=dict(equal=8, different=472, passed=0, expired=0, holes=0, pending=0))
    track["repeated_returns"] = dict(reported=1, positions=dict(equal=8, different=472, unavailable=0),
                                     windows=dict(open=480, occupied=0, unavailable=0, intact=1),
                                     snapshots=dict(rows=[event], omitted=0))
    return data


class Review(unittest.TestCase):
    def test_saved_repeat_selects_the_return_not_the_peak_or_rejection(self):
        import json
        data = repeated()
        track = data["system"]
        track["repeat_gaps"] = dict(rows=[dict(packet=42)])
        for wait, short in ((None, None), (9999999, True), (10000000, False)):
            track["gap_handoffs"][1].update(wait_ns=wait, consumer_ns=9999740)
            result = review(json.loads(json.dumps(data)), "synthetic")["baseline"]
            self.assertEqual(result["any_missing"], 0)
            self.assertNotIn("repeat_gaps", result["tracks"]["microphone"])
            mapped = result["tracks"]["system"]["repeat_gaps"]
            self.assertEqual(mapped, dict(beyond_gaps=0, omitted=0, rows=[
                dict(packet=360001, returning=360000, frames=480, intact=True,
                     wait_ns=wait, short_wait=short, handoff_ns=10000000, consumer_ns=9999740,
                     handoff_reached_period=True)]))

    def test_repeat_does_not_require_timing_in_legacy_reports(self):
        data = repeated()
        for name in ("system", "microphone"):
            del data[name]["gap_handoffs"]
        summary = review(data, "synthetic")["baseline"]["tracks"]["system"]
        self.assertEqual(summary["repeat_gaps"]["rows"], [
            dict(packet=360001, returning=360000, frames=480, intact=True)])
        for name in ("system", "microphone"):
            del data[name]["gap_adjustments"]
        self.assertNotIn("repeat_gaps", review(data, "synthetic")["baseline"]["tracks"]["system"])

    def test_repeat_must_follow_a_single_packet_gap(self):
        for packet, width in ((360001, 960), (360000, 480), (31, 480)):
            data = repeated()
            track = data["system"]
            track["repeated_returns"]["snapshots"]["rows"][0]["packet"] = packet
            track["gap_adjustments"]["events"][1]["offset"] = width
            with self.subTest(packet=packet), self.assertRaisesRegex(ValueError, "repeat"):
                review(data, "synthetic")

    def test_size_changes_can_bracket_but_not_split_a_repeat(self):
        from probe_handoffs import repeat_gaps
        track = repeated()["system"]
        changes = track["packet_transitions"]
        # Exercise the join with an interior triple and matching scheduler readings.
        track["repeated_returns"]["snapshots"]["rows"][0]["packet"] = 41
        for index, packet in enumerate((39, 40)):
            track["gap_adjustments"]["events"][index]["packet"] = packet
            track["gap_handoffs"][index]["packet"] = packet
        before = dict(packet=39, before=128, after=480, clock="reset", wait_ns=0)
        after = dict(packet=42, before=480, after=128, clock="continuous", wait_ns=None)
        for edges in ([before], [after], [before, after]):
            changes.update(events=edges, omitted=0)
            self.assertEqual(len(repeat_gaps(track)["rows"]), 1)
        for invalid in (dict(before, clock="rejected"), dict(before, packet=40, wait_ns=None),
                        dict(before, packet=41), dict(after, before=256),
                        dict(before, packet=38, after=256)):
            changes.update(events=[invalid], omitted=0)
            with self.assertRaisesRegex(ValueError, "repeat"):
                repeat_gaps(track)
        changes.update(events=[dict(before, packet=35, after=256)], omitted=1)
        self.assertEqual(len(repeat_gaps(track)["rows"]), 1)

    def test_repeat_after_last_retained_gap_is_not_assigned_to_it(self):
        data = repeated()
        track = data["system"]
        track["timestamp_gaps"] = 65
        trace = track["gap_adjustments"]
        trace.update(events=[dict(trace["events"][1], packet=i*2) for i in range(1, 65)], omitted=1)
        track["gap_handoffs"] = [dict(track["gap_handoffs"][0], packet=i*2) for i in range(1, 65)]
        result = review(data, "synthetic")["baseline"]["tracks"]["system"]
        self.assertEqual(result["repeat_gaps"], dict(rows=[], beyond_gaps=1, omitted=0))
        track["repeated_returns"]["snapshots"]["rows"][0]["packet"] = 44
        with self.assertRaisesRegex(ValueError, "repeat"):
            review(data, "synthetic")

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
