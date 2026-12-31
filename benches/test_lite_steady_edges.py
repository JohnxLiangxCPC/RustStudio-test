import unittest

from lite_steady_edges import adjacent_returns, bracket, scope, summarize, track_returns
from test_lite_pause_return import TRACE
from worker_trace_pair import NODES


def cycles():
    return [dict(stamp=i*10_000_000+11, duration=480, sequence=i, inputs={NODES[0]: x, NODES[1]: 0})
            for i, x in enumerate((0, 0, 2, 3))]


class SteadyEdges(unittest.TestCase):
    def test_late_intervals_keep_unmatched_waits_and_only_subtract_known_totals(self):
        from lite_steady_edges import late_by_wait

        waits = [2666666, 2666667, 0, None]
        rows = [dict(frames=128, start=i*256, prior_frames=128, scope=scope)
                for i, scope in enumerate(("matched", "matched", "irregular", "outside"))]
        rows[0].update(wait_ns=waits[0], xruns=2)
        rows[1].update(wait_ns=waits[1], xruns=0)
        edges = [dict(start=r["start"], frames=128, wait_ns=w) for r, w in zip(rows, waits)]
        cutoff = 4666667
        spans = [[128, cutoff+a, cutoff+b] for a, b in [(0, 1), (1, 0), (1, 1), (0, 0)]]
        source = dict(retrieval=dict(gap=[3, 6]), delivery=dict(gap=[4, 6]))
        result = late_by_wait(source, rows, edges, spans, 2)
        self.assertEqual(result["groups"], dict(short_rise=[0, 1, 0, 0], long_flat=[1, 0, 0, 0],
                                                short_unmatched=[0, 0, 1, 0], unknown_unmatched=[0, 0, 0, 1]))
        self.assertEqual(result["omitted"], dict(retrieval=1, delivery=2))
        for bad in ([1, 6], [5, 6], [2, 5]):
            with self.assertRaises(ValueError):
                late_by_wait(dict(source, delivery=dict(gap=bad)), rows, edges, spans, 2)
        for bad in (dict(start=1), dict(wait_ns=None), dict(frames=129)):
            with self.assertRaises(ValueError):
                late_by_wait(source, rows, [dict(edges[0], **bad)]+edges[1:], spans, 2)
        with self.assertRaises(ValueError):
            late_by_wait(source, rows, edges, spans[:-1], 2)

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


class ToneTail(unittest.TestCase):
    def test_duplicate_endpoints_beyond_full_trace_keep_bounds_without_creating_a_rise(self):
        from lite_steady_edges import tone_tail
        from lite_steady_tones import _gap_windows, _repeated_edges

        node = NODES[0]
        rows = [dict(packet_index=i+1) for i in range(64)]
        source = dict(gaps=65, packets=66, widest=128)
        text = ("Private gap tail system: 1 intervals, 0 omitted\n"
                "Private edge system: 64 65 450 128 0 480 L")
        by = {0: [0, 1], 480: [2, 3]}
        for values, label in [([0, 1, 2, 3], "all"), ([0, 1, 1, 3], "some"), ([2]*4, "none")]:
            ticks = [dict(sequence=i+int(i > 1), stamp=(i//2)*10_000_000, duration=480,
                          inputs={node: value}) for i, value in enumerate(values)]
            edge, = tone_tail(text, "system", source, rows, 1, ticks, node, by, (1, 9_999_999))["rows"]
            self.assertEqual(edge["candidate_ticks"], (0, 1, 2, 3))
            self.assertEqual(edge["driver_clock"]["relative_ns"], [-1, 1])
            self.assertEqual(edge["driver_clock"]["xruns"], edge["capture_bounds"])
            evidence = {}
            labels, rises = _gap_windows([edge], 2, evidence)
            self.assertEqual(rises, {})
            self.assertEqual(labels, {0: "ambiguous", 1: "ambiguous"})
            self.assertEqual(evidence, {i: {"ambiguous_"+label} for i in range(2)})
            result = _repeated_edges(rows+[edge]*6)
            self.assertEqual(result["counts"], {label: 6})
            self.assertEqual(len(result["samples"]), 4)
            self.assertEqual(result["samples"][0], dict(
                index=64, start=450, frames=128, skipped=[1, 1],
                xruns=[values[2]-values[1], values[3]-values[0]]))

    def test_direct_phase_spans_the_trace_boundary(self):
        from lite_steady_edges import tone_tail

        text = ("Private gap tail system: 1 intervals, 0 omitted\n"
                "Private edge system: 64 65 -1 128 480 960 S S N\n"
                "Private direct system: 63 A\nPrivate direct system: 64 G")
        source = dict(gaps=65, packets=66, widest=128)

        def read(value):
            rows = [dict(packet_index=i+1) for i in range(64)]
            tail = tone_tail(value, "system", source, rows, 1, cycles(), NODES[0],
                             {i*480: [i] for i in range(4)})
            return rows[-1]["direct_phase"], tail["rows"][0]["direct_phase"]

        self.assertEqual(read(text), ("A", "G"))
        for bad in (text[:-1]+"X", text.replace("64 G", "63 G"), text.replace("64 G", "65 G"),
                    text.replace("S S N", "S S M"), text.replace("S S N", "S L N")):
            with self.assertRaisesRegex(ValueError, "direct phase"):
                read(bad)

    def test_late_edges_keep_order_and_do_not_interpolate_outside_observations(self):
        from lite_steady_edges import tone_tail

        rows = [dict(packet_index=i+1) for i in range(64)]
        source = dict(gaps=66, packets=67, widest=128)
        text = ("Private gap tail system: 2 intervals, 0 omitted\n"
                "Private edge system: 64 65 -1 128 480 960 L\n"
                "Private edge system: 65 66 480 128 960 1440 U")
        by = {i*480: [i] for i in range(4)}

        def read(value):
            return tone_tail(value, "system", source, rows, 2, cycles(), NODES[0], by)

        self.assertIsNone(read(""))
        self.assertEqual(read(text), dict(omitted=0, rows=[
            dict(start=-1, frames=128, wait_class="L", scope="matched", xruns=2, next_xruns=1),
            dict(start=480, frames=128, wait_class="U", scope="outside")]))
        timed = text.replace(" L\n", " L S\n")+" U"
        self.assertEqual([e["event_class"] for e in read(timed)["rows"]], ["S", "U"])
        for key in [*"LSUNOMWD", "RL", "EU", "CS", "TU", "IS"]:
            extended = timed.replace(" L S", " L S "+key)+" N"
            self.assertEqual([e["peer_class"] for e in read(extended)["rows"]], [key, "N"])
        for invalid in (timed+" R", timed+" LL", timed+" MU", timed+" X", timed[:-1]+"Z", timed.replace(" L S", " S L S N")):
            with self.assertRaises(ValueError):
                read(invalid)
        changed = cycles()
        changed[-1]["inputs"][NODES[0]] = 1
        with self.assertRaisesRegex(ValueError, "decreasing"):
            tone_tail(text, "system", source, rows, 2, changed, NODES[0], by)
        for bad in (text+text, text[:-1], text.replace("64 65", "64 64"),
                    text.replace("65 66", "65 67"), text.replace("65 66", "64 66"),
                    text.replace("128", "96"), text.replace("0 omitted", "1 omitted"),
                    text.replace(" L", " X"), text.split("\n", 1)[1]):
            with self.assertRaises(ValueError):
                read(bad)
