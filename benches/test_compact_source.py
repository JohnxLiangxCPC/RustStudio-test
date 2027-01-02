import unittest
from unittest.mock import patch

import compact_source as source
import full_hd_capture as hd


class CompactSource(unittest.TestCase):
    def test_only_an_exact_bracket_can_identify_the_preceding_packet(self):
        for values, expected in (([0, 128, 256, 384], "in_order"), ([0, 256, 128, 384], "reversed"),
                                 ([0, 256, 128, None], "unknown"), ([0, 256, 128, 385], "other"),
                                 ([None, 128, 128, None], "same"), ([0, None, None, 384], "unknown")):
            with self.subTest(values=values):
                self.assertEqual(source.order(values), expected)

    def test_numbered_order_and_whole_capture_are_independent(self):
        text = """system numbered packets: 5 of 5 verified, 1 retained, 0 omitted
system numbered repeat: 2 0 256 128 384
system label runs: 5 retained, 0 packets omitted
system label run: 0 0 1
system label run: 1 256 1
system label run: 2 128 1
system label run: 3 384 1
system label run: 4 128 1
system channel failures: 0 retained, 0 omitted"""
        sizes = dict(packets=5, min_frames=128, max_frames=128)
        track = dict(events={2: {}}, rejected={2})
        result = source.attach(text, sizes, track)
        self.assertEqual(result["runs"], 5)
        self.assertEqual(result["orders"], dict(reversed=1))
        event = track["events"][2]["source"]
        self.assertEqual(event["absent"], [0, 0])
        self.assertEqual(event["next_labels"]["rejected_only_in_pair"], 128)
        result = source.attach(text.replace("run: 4 128", "run: 4 512"), sizes, track)
        self.assertEqual(result["absent"], [128, 128])
        for key, value in (("events", None), ("events", {}), ("rejected", set()), ("rejected", {1, 2})):
            with self.subTest(key=key), self.assertRaises(ValueError):
                source.attach(text, sizes, dict(track, **{key: value}))
        for old, new in (("2 0 256", "2 0 128"), ("0 packets omitted", "1 packets omitted"),
                         ("system channel failures", "other")):
            with self.assertRaises(ValueError):
                source.attach(text.replace(old, new), sizes, track)

    def test_source_steps_keep_unknown_and_rejected_edges_separate(self):
        data = dict(packets=9, verified=8, runs=[[0, 0, 2], [2, 384, 1], [3, 768, 1],
                                                 [4, 768, 1], [6, 1024, 3]])
        track = dict(rejected={7}, gaps=[dict(packet_index=i, frames=128) for i in range(1, 9)])
        self.assertEqual(list(source.source_steps(data, track).values()),
                         ["continuous", "equal_gap", "other_skip", "overlap", "unknown", "unknown",
                          "rejected", "rejected"])
        for index in [0, 8, 9]:
            with self.assertRaises(ValueError):
                source.source_steps(data, dict(track, gaps=track["gaps"]+[dict(packet_index=index, frames=128)]))

    def test_unknown_boundary_keeps_each_side_and_counts_packets_once(self):
        text = """system numbered packets: 5 of 7 verified, 0 retained, 0 omitted
system label runs: 3 retained, 0 packets omitted
system label run: 0 0 1
system label run: 2 256 1
system label run: 4 512 3
system channel failures: 2 retained, 0 omitted
system channel failure: 1 128 0 0 - 128 0 0 - 0 0
system channel failure: 3 0 0 1 - 0 0 1 - 128 0"""
        sizes = dict(packets=7, min_frames=128, max_frames=128)
        edges = [dict(packet_index=i, frames=128) for i in range(1, 6)]
        text += "".join(f"\nsystem gap native: {i} packet {i+1} driver 256, available 0 to 0, "
                        "discontinuity false to false, reasons none to none, empty none" for i in range(5))
        report = source.attach(text, sizes, dict(events={}, rejected=set(), gaps=edges))
        self.assertEqual(report["unverified"], dict(both_zero=1, discontinuous=1))
        self.assertEqual([e.get("source_channels") for e in edges],
                         [("verified", "both_zero"), ("both_zero", "verified"),
                          ("verified", "discontinuous"), ("discontinuous", "verified"), None])
        self.assertEqual([e["source_step"] for e in edges], ["unknown"]*4+["continuous"])

    def test_zero_run_stops_at_rejection_next_gap_or_unverified_delivery(self):
        def line(i, p, marked=False):
            end = ("true, reasons none to empty_sized, empty 1 chunks 128 frames at 0"
                   if marked else "false, reasons none to none, empty none")
            return f"system gap native: {i} packet {p} driver 256, available 0 to 0, discontinuity false to "+end
        positions = [1, 4, 5, 8, 11, 13]
        track = dict(gaps=[dict(packet_index=p, frames=128) for p in positions], rejected={6, 11})
        text = "\n".join(line(i, p, i == 0) for i, p in enumerate(positions))
        bad = {p: "both_zero" for p in positions+[2, 6]}
        bad[9] = "invalid"
        rows = source.zero_returns(text, track, 14, bad)
        self.assertEqual(rows[0], dict(empty="sized", following="verified", returns=1, packets=2, longest=2))
        self.assertEqual([r["following"] for r in rows[1:]], ["gap", "rejected", "unverified", "end"])
        self.assertEqual(sum(r["packets"] for r in rows), 6)
        for malformed in [text.replace("0 packet 1 ", "0 packet 2 "), text.replace("empty_sized", "pause")]:
            with self.assertRaises(ValueError):
                source.zero_returns(malformed, track, 14, bad)

    def test_no_native_flags_in_the_tail_means_unavailable(self):
        text = "\n".join(f"system gap native: {i} packet {i+1} driver 256, available 0 to 0, "
                         "discontinuity false to false, reasons none to none, empty none" for i in range(64))
        track = dict(gaps=[dict(packet_index=p, frames=128) for p in range(1, 66)], rejected=set())
        rows = source.zero_returns(text, track, 67, {65: "both_zero"})
        self.assertEqual(rows, [dict(empty="unavailable", following="verified", returns=1, packets=1, longest=1)])

    def test_incomplete_labels_keep_the_profiler_and_still_fail_the_take(self):
        text = """system numbered packets: 5 of 5 verified, 1 retained, 0 omitted
system numbered repeat: 2 0 256 128 384
system label runs: 1 retained, 4 packets omitted
system label run: 0 0 1"""
        sizes = dict(packets=5, min_frames=128, max_frames=128)
        report = dict(input_sizes=dict(system=sizes), capture={})
        track = dict(events={2: dict(cycle=12345)}, rejected={2})
        with (patch("compact_gaps.summarize", return_value=({}, {"system": track}, [])),
              patch("compact_xruns.analyze", return_value={"system": {"xruns": 3}}) as compare,
              patch.object(hd, "verify_files", return_value=[1]),
              patch.object(hd, "capture_schedule", return_value={"wait_ns": 17}),
              self.assertRaisesRegex(ValueError, "truncated system label runs")):
            hd.finish_ordinary(report, None, (0, 1), packet_text=text, compact=True,
                               profile=(None, {}), numbered=True)
        compare.assert_called_once()
        self.assertEqual(report["compact_xruns"]["system"]["xruns"], 3)
        self.assertEqual(report["stage"], "compact source")
        self.assertNotIn("compact_source", report)
        self.assertNotIn("source", track["events"][2])
        self.assertNotIn("12345", str(report))
        self.assertEqual(report["files"], [1])
        self.assertEqual(report["capture_schedule"], {"wait_ns": 17})

    def test_numbered_compact_probe_needs_profiled_128_frame_playback(self):
        for flags in (dict(compact_gap_tail=True, player_frames=128), dict(compact_xruns=True, player_frames=256)):
            with self.assertRaises(ValueError):
                hd.trial(None, None, None, None, {}, numbered_returns=True, **flags)
