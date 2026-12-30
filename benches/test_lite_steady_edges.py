import unittest

from lite_steady_edges import adjacent_returns, bracket, scope, summarize, track_returns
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
system gap late: 0 packet 1 unavailable
system gap native: 0 packet 1 driver 960, available 1 to 0, discontinuity false to false, reasons none to none, empty none
system gap cycles: 0 to 960, missing 480 input frames
system gap position: 0 starts 480 for 480 frames
microphone gap trace: 0 intervals, 0 omitted
system mix losses: unavailable
system mix ranges: 1 spans
system mix range: 460 for 60 frames
microphone mix losses: 0 spans"""
        data = dict(system=dict(packets=2, gaps=1, widest=480, missing=60), microphone=dict(packets=2, gaps=0, missing=0))
        track = track_returns(data, text, ticks, records)["system"]
        other = [dict(t, stamp=t["stamp"]+5_000_000, inputs={NODES[1]: 0}) for t in ticks]
        split = track_returns(data, text, dict(system=ticks, microphone=other), records)
        self.assertEqual(split["system"], track)
        self.assertEqual(track["coverage"], dict(outside=20, plain_rise=40))
        r = track["rows"][0]
        self.assertEqual((r["xruns"], r["next_xruns"], r["mix_overlap"]), (2, 1, 40))
        self.assertEqual(r["group"], "isolated")
        self.assertEqual(r["wait_ns"], 0)
        self.assertEqual(r["packet"]["dispatch_ns"], [[-96, -93], [16, 19]])
        self.assertEqual(track["dispatch_rises"], {"short_reached": 1})
        self.assertEqual(r["dispatch"]["wake_ns"], -36)
        self.assertEqual(r["bracket"], ["inside"]*3)
        self.assertNotIn("relink", r["signals"][0])
        for bad in [text.replace("packet 1", "packet 2"), text.replace("gap late", "gap unknown"),
                    text.replace("0 omitted", "1 omitted"), text.replace("460 for 60", "460 for 50"),
                    text.replace("input return", "pause return"), text.replace("packet 1 driver", "packet 2 driver")]:
            with self.assertRaises(ValueError):
                track_returns(data, bad, ticks, records)

    def test_packet_adjacency_counts_each_counter_change_once(self):
        counters = [7, 8, 10, 13, 17, 22, 28, 35, 43, 52, 62]
        rows = [dict(scope="matched", packet_index=n, ticks=[a, b],
                     xruns=counters[b]-counters[a], next_xruns=counters[b+1]-counters[b])
                for n, a, b in [(3, 0, 2), (4, 2, 4), (5, 4, 6), (8, 7, 8)]]
        result = adjacent_returns(rows, 0, 9, counters)
        self.assertEqual([row["group"] for row in rows], ["first", "middle", "last", "isolated"])
        self.assertEqual(result["groups"]["middle"], dict(count=1, rises=1, delta=5))
        self.assertEqual((result["interval_only"], result["shared"], result["following_only"],
                          result["remainder"], result["repeated"]), (21, 8, 16, 10, 8))

    def test_neighbors_outside_capture_and_truncated_history(self):
        rows = [dict(scope="outside", packet_index=1),
                dict(scope="matched", packet_index=2, ticks=[0, 1], xruns=1, next_xruns=0)]
        self.assertEqual(adjacent_returns(rows, 1, 4, [1, 2, 2])["groups"],
                         {"truncated": dict(count=1, rises=0, delta=0)})
        self.assertIn("last", adjacent_returns(rows, 0, 3, [1, 2, 2])["groups"])
        for counters in ([2, 1, 2], [1, 3, 3], [1, 2]):
            with self.assertRaises(ValueError):
                adjacent_returns(rows, 0, 3, counters)
        with self.assertRaises(ValueError):
            adjacent_returns(rows[::-1], 0, 3, [1, 2, 2])
        with self.assertRaises(ValueError):
            adjacent_returns([dict(rows[1], packet_index=1), rows[1]], 0, 3, [1, 2, 2])
