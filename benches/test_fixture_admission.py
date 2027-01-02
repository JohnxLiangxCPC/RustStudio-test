"""Recheck nonzero rejected packets, including when the profiler failed."""
import unittest

from fixture_admission import review
from test_fixture_cadence import workload


def refused():
    t = workload(30)
    trace = t["rejections"]["system"]
    t["source_blocks"]["runs"] = [[128, 21, 0], [128, 75, 22*128], [128, 104, 98*128]]
    t["fixture_steps"]["system"]["edges"].insert(1, dict(packet=22, offset=-128, cycle=0, source_skip=0))
    trace["rows"] = [dict(packet=22, frames=128, start=1128, start_step=0, cycle_step=0,
                          mix_overlap=0, neighbors=[dict(gap=0, role="following")])]
    t["input_sizes"]["system"]["rejected_frames"] = 128
    trace["gap_packets"][0]["following"].update(accepted=False, late_frames=None, rejection="matched")
    return t


class Admission(unittest.TestCase):
    def test_rejected_ranges_are_a_union_clipped_to_both_mix_edges(self):
        from fixture_admission import verify_mix
        take = workload(25)
        system = take["rejections"]["system"]
        system["rows"] = [dict(start=start, frames=128) for start in (1000, 950, 1000, -126, 2879999)]
        line = ("System audio rejected packets covered 181 distinct frame positions within the recording. "
                "Of these, 128 were missing from this input in the mix.")

        def check(text):
            return verify_mix(text, take["rejections"], take["cycles"])

        self.assertEqual(check(line), dict(system=dict(positions=181, missing=128)))
        for bad in ("", line+"\n"+line, line.replace("181", "309"), line.replace("128", "256")):
            with self.assertRaises(ValueError):
                check(bad)
        system["omitted"] = 1
        self.assertEqual(check("System audio rejected packet overlap unavailable (incomplete trace)."), {})
        with self.assertRaises(ValueError):
            check(line)

    def test_negotiated_packets_check_each_overlap_and_count_a_shared_position_once(self):
        from fixture_admission import packet_coverage, verify_mix
        take = workload(30)
        traces = take["rejections"]
        rows = traces["microphone"]["rows"] = [
            dict(start=1050, frames=512, mix_overlap=78),
            dict(start=950, frames=256, mix_overlap=128),
            dict(start=950, frames=256, mix_overlap=128),
            dict(start=-1022, frames=1024, mix_overlap=0),
            dict(start=2879999, frames=512, mix_overlap=0),
            dict(start=-1024, frames=256, mix_overlap=0),
        ]
        line = ("Microphone rejected packets covered 615 distinct frame positions within the recording. "
                "Of these, 128 were missing from this input in the mix.")

        def check(text):
            return verify_mix(text, traces, take["cycles"], coverage=packet_coverage)

        self.assertEqual(check(line), dict(microphone=dict(positions=615, missing=128)))
        for bad in ("", line.replace("128", "334"), line.replace("Microphone", "System audio")):
            with self.assertRaises(ValueError):
                check(bad)
        rows[0]["mix_overlap"] = 0
        with self.assertRaisesRegex(ValueError, "mix returns"):
            check(line)
        traces["microphone"]["omitted"] = 1
        self.assertEqual(check("Microphone rejected packet overlap unavailable (incomplete trace)."), {})

    def test_negotiated_packets_match_the_fixed_period_oracle(self):
        from fixture_admission import distinct, packet_coverage
        misses = [dict(start=0, end=40), dict(start=60, end=128)]
        rows = [dict(start=-20, frames=128, mix_overlap=88), dict(start=30, frames=256, mix_overlap=78)]
        self.assertEqual(packet_coverage(rows, misses), distinct(rows, misses))
        for invalid in ([dict(rows[0], frames=0)], [dict(rows[0], start=True)], rows*33):
            with self.assertRaises(ValueError):
                packet_coverage(invalid, misses)

    def test_negotiated_repeats_use_the_snapshot_packet_and_clip_both_intervals(self):
        from fixture_admission import verify_packet_repeats
        take = refused()
        trace = take["rejections"]["system"]
        row, = trace["rows"]
        row.update(frames=512, start=32, reasons=[], mix_overlap=5)
        gap = take["cycles"]["system"]["gaps"][0]
        gap.update(start=-480, frames=512, prior_frames=512)
        misses = take["cycles"]["system"]["mix_returns"]
        misses[:] = [dict(start=0, end=37)]
        event = dict(packet=22, frames=512)
        trace["repeated_returns"] = dict(reported=1, snapshots=dict(rows=[event], omitted=0))
        line = ("System audio repeat coverage at packet 22: preceding gap 32 of 32 frames missing, "
                "repeated position 5 of 512 frames missing.")

        def check(text=line):
            return verify_packet_repeats(text, take["rejections"], take["cycles"])

        self.assertEqual(check(), dict(system=[dict(packet=22, gap=0, prior=dict(positions=32, missing=32),
                                                   repeat=dict(positions=512, missing=5))], microphone=[]))
        for bad in ("", line.replace("5 of", "32 of"), line+"\n"+line, line.replace("22:", "21:")):
            with self.assertRaises(ValueError):
                check(bad)
        for item, key, bad in ((trace["gap_packets"][0], "packet", 20), (event, "packet", 23),
                               (row, "neighbors", []), (row, "reasons", ["pause"]), (gap, "start", -479),
                               (trace["gap_packets"][0]["returning"], "accepted", False),
                               (row, "mix_overlap", 4), (event, "frames", 256)):
            with self.subTest(field=key):
                old, item[key] = item[key], bad
                with self.assertRaises(ValueError):
                    check()
                item[key] = old
        trace["repeated_returns"].pop("snapshots")
        with self.assertRaisesRegex(ValueError, "snapshots"):
            check()
        trace["omitted"] = 1
        self.assertEqual(check(""), dict(microphone=[]))
        with self.assertRaises(ValueError):
            check()

    def test_negotiated_repeat_outside_mix_can_follow_a_partially_visible_gap(self):
        from fixture_admission import verify_packet_repeats
        take = refused()
        trace = take["rejections"]["system"]
        trace["rows"][0].update(reasons=[], start=2880010)
        trace["repeated_returns"] = dict(reported=1, snapshots=dict(rows=[dict(packet=22, frames=128)]))
        track = take["cycles"]["system"]
        track["gaps"][0]["start"] = 2879882
        track["mix_returns"] = [dict(start=2879900, end=2880000)]
        line = ("System audio repeat coverage at packet 22: preceding gap 100 of 118 frames missing, "
                "repeated position 0 of 0 frames missing.")
        rows = verify_packet_repeats(line, take["rejections"], take["cycles"])
        self.assertEqual(rows["system"][0]["prior"]["missing"], 100)

    def test_wide_repeat_coverage_requires_fixed_width_on_both_inputs(self):
        from fixture_admission import verify_repeat_mix
        t = refused()
        for name in ("system", "microphone"):
            t["input_sizes"][name].update(min_frames=256, max_frames=256, raw=51200)
        t["input_sizes"]["system"]["rejected_frames"] = 256
        track = t["cycles"]["system"]
        track["gaps"][0].update(frames=256, prior_frames=256)
        track["mix_returns"][0]["end"] = 1260
        trace = t["rejections"]["system"]
        trace["rows"][0].update(start=1256, frames=256, reasons=[])
        trace["repeated_returns"] = dict(reported=1)
        text = ("System audio repeat coverage at packet 22: preceding gap 256 of 256 frames missing, "
                "repeated position 4 of 256 frames missing.")
        data = verify_repeat_mix(text, t, t["cycles"], period=256)
        self.assertEqual(data["system"][0]["repeat"], dict(positions=256, missing=4))
        with self.assertRaises(ValueError):
            verify_repeat_mix(text, t, t["cycles"])
        t["input_sizes"]["microphone"]["min_frames"] = 128
        with self.assertRaises(ValueError):
            verify_repeat_mix(text, t, t["cycles"], period=256)

    def test_repeat_coverage_uses_distinct_adjacent_intervals(self):
        from fixture_admission import verify_repeat_mix
        t = refused()
        trace = t["rejections"]["system"]
        trace["rows"][0]["reasons"] = []
        trace["repeated_returns"] = dict(reported=1)
        text = ("System audio repeat coverage at packet 22: preceding gap 128 of 128 frames missing, "
                "repeated position 0 of 128 frames missing.")

        def check(line):
            return verify_repeat_mix(line, t, t["cycles"])["system"]

        row, = check(text)
        self.assertEqual(row["prior"], dict(positions=128, missing=128))
        self.assertEqual(row["repeat"], dict(positions=128, missing=0))
        for bad in ("", text.replace("128 of", "0 of"), text.replace("22:", "23:"), text+"\n"+text):
            with self.assertRaises(ValueError):
                check(bad)
        track = t["cycles"]["system"]
        track["gaps"][0]["start"] = -100
        trace["rows"][0]["start"] = 28
        track["mix_returns"][0].update(start=0, end=32)
        row, = check(text.replace("128 of 128", "28 of 28").replace("0 of", "4 of"))
        self.assertEqual(row["repeat"]["missing"], 4)
        trace["rows"][0]["reasons"] = ["pause"]
        trace.pop("repeated_returns")
        self.assertEqual(check(""), [])

    def test_repeated_clock_preserves_decisions_not_xrun_assignments(self):
        t = refused()
        expected = dict(packet=22, start_step=0, cycle_step=0, mix_overlap=0, skip_before=0,
                        skip_after=0, neighbors=[dict(gap=0, role="following")])
        self.assertEqual(review(t)["system"], dict(rejected=1, near_gaps=1, rows=[expected]))
        t.update(stage="profile", packets=t.pop("cycles"), discontinuity=dict(repeated_edges=2))
        self.assertEqual(review(t), dict(stage="profile", system=dict(rejected=1, near_gaps=1, rows=[expected]),
                                         microphone=dict(rejected=0, near_gaps=0, rows=[])))
        for stage in ("temporary player", "cycles"):
            t["stage"] = stage
            with self.assertRaises(ValueError):
                review(t)
            t["discontinuity"] = dict(scope="input_ticks", tick_step=0)
            self.assertEqual(review(t)["system"]["rows"], [expected])
            t["discontinuity"] = {}
        del t["discontinuity"]
        with self.assertRaises(ValueError):
            review(t)

    def test_saved_coverage_is_rebuilt_even_if_profiler_failed(self):
        t = refused()
        self.assertNotIn("rejected_mix", review(t))
        expected = dict(system=dict(positions=128, missing=0))
        t["rejected_mix"] = expected
        self.assertEqual(review(t)["rejected_mix"], expected)
        t.update(stage="profile", packets=t.pop("cycles"), discontinuity=dict(repeated_edges=2))
        self.assertEqual(review(t)["rejected_mix"], expected)
        for bad in ({}, dict(system=dict(positions=128, missing=False)),
                    dict(microphone=expected["system"]), dict(system=dict(positions=127, missing=0)),
                    dict(system=dict(positions=128, missing=1))):
            with self.assertRaisesRegex(ValueError, "saved rejection"):
                review(t | dict(rejected_mix=bad))

    def test_partial_overlap_and_unknown_labels(self):
        t = refused()
        row = t["rejections"]["system"]["rows"][0]
        row.update(start=1100, mix_overlap=28)
        t["source_blocks"]["runs"][1][2] = "unknown"
        t["fixture_steps"]["system"]["edges"][1]["source_skip"] = None
        event = review(t)["system"]["rows"][0]
        self.assertEqual(event["mix_overlap"], 28)
        self.assertIsNone(event["skip_before"])
        self.assertIsNone(event["skip_after"])

    def test_reject_edited_counts_clocks_and_label_steps(self):
        for change in (dict(start_step=2), dict(cycle_step=128), dict(mix_overlap=128)):
            t = refused()
            t["rejections"]["system"]["rows"][0].update(change)
            with self.assertRaises(ValueError):
                review(t)
        for change in (dict(source_skip=1), dict(packet=21)):
            t = refused()
            t["fixture_steps"]["system"]["edges"][1].update(change)
            with self.assertRaises(ValueError):
                review(t)
        t = refused()
        t["source_blocks"]["runs"].pop()
        with self.assertRaises(ValueError):
            review(t)
