import unittest

from lite_steady_edges import bracket, scope, summarize, track_returns
from test_lite_pause_return import TRACE
from worker_trace_pair import NODES


def cycles():
    return [dict(stamp=i*10_000_000+11, duration=480, sequence=i, inputs={NODES[0]: x, NODES[1]: 0})
            for i, x in enumerate((0, 0, 2, 3))]


class SteadyEdges(unittest.TestCase):
    def test_unavailable_repeated_and_irregular_clocks_do_not_interpolate(self):
        ticks = cycles()
        by = {i*480: [i] for i in range(4)}
        self.assertEqual(scope(ticks, by, 0, 960), (0, 2))
        self.assertEqual(scope(ticks, by, 0, 1440), "outside")
        self.assertEqual(scope(ticks, by, 0, 500), "unobserved")
        self.assertEqual(scope(ticks, {**by, 0: [0, 1]}, 0, 960), "ambiguous")
        ticks[3]["sequence"] += 1
        self.assertEqual(scope(ticks, by, 0, 960), "skipped")
        ticks[0]["duration"] = 128
        self.assertEqual(scope(ticks, by, 0, 960), "irregular")

    def test_bracket_preserves_ambiguous_clock_bounds(self):
        wake = dict(state="ordered", wake_ns=10, finish_ns=20)
        for callback, expected in [(None, "unknown"), ([8, 10], "uncertain"), ([10, 20], "inside"),
                                   ([11, 21], "uncertain"), ([0, 9], "outside"), ([21, 21], "outside")]:
            self.assertEqual(bracket(wake, callback), expected)
        self.assertEqual(summarize([])["wait_ns"]["maximum"], None)

    def test_xrun_after_gap_is_not_added_to_the_packet_interval(self):
        ticks = cycles()
        records = []
        for tick in ticks:
            records.append(dict(type="clock", nsec=tick["stamp"]))
            records.append(dict(type="follower", name=NODES[0], xrun_count=tick["inputs"][NODES[0]],
                                status="finished", signal=19_999_900, awake=19_999_975, finish=20_000_010))
        text = TRACE.replace("pause return", "input return").replace(": 3 ", ": 0 ")+"""
Lite both missing 0 frames
system: 940/1000 aligned frames, missing 60
microphone: 1000/1000 aligned frames, missing 0
system gap trace: 1 intervals, 0 omitted
system gap cycles: 0 to 960, missing 480 input frames
system gap position: 0 starts 480 for 480 frames
microphone gap trace: 0 intervals, 0 omitted
system mix losses: unavailable
system mix ranges: 1 spans
system mix range: 460 for 60 frames
microphone mix losses: 0 spans"""
        data = dict(system=dict(gaps=1, widest=480, missing=60), microphone=dict(gaps=0, missing=0))
        r = track_returns(data, text, ticks, records)["system"]["rows"][0]
        self.assertEqual((r["xruns"], r["next_xruns"], r["mix_overlap"]), (2, 1, 40))
        self.assertEqual(r["wait_ns"], 0)
        self.assertEqual(r["bracket"], ["inside"]*3)
        self.assertNotIn("relink", r["signals"][0])
        for bad in [text.replace("0 omitted", "1 omitted"), text.replace("460 for 60", "460 for 50"),
                    text.replace("input return", "pause return")]:
            with self.assertRaises(ValueError):
                track_returns(data, bad, ticks, records)
