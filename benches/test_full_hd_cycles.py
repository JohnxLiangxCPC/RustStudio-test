"""Synthetic clock edges, distinct observation windows and overlapping gaps."""
import unittest

from full_hd_cycles import NODES, split_loss, summarize

LOG = """system gap trace: 0 intervals, 0 omitted
microphone gap trace: 1 intervals, 0 omitted
microphone gap position: 0 starts 100 for 960 frames
microphone gap cycles: 48480 to 49920, missing 960 input frames
microphone gap buffer: 0 prior 480 frames held 200 ns, next dequeue 25000000 ns after return
microphone gap handoff: 0 prior producer 1 ns consumer 2 ns, next held 200 ns producer 1 ns consumer 3 ns
microphone gap native: 0 packet 3 driver 1440, available 0 to 0, discontinuity false to false, reasons none to none, empty none
microphone gap dispatch: 0 elapsed 25000000 ns, CPU 200 ns, runnable wait 250 ns, timeslices 3
microphone gap worker: 0 CPU 9000 ns in 24999900 to 25000100 ns
microphone gap poll: 0 unavailable
system: 2000/2000 aligned frames, missing 0
microphone: 1480/2000 aligned frames, missing 520
Both inputs missing: 0 stereo frames
system mix losses: 0 spans
microphone mix losses: 1 spans
microphone mix loss: 200 for 520 frames, unseen"""


def observe(log=LOG, *, absent=False, count=1, timed=False, rises=(3, 5), both=False):
    records = []
    for i in range(6):
        records.extend([dict(type="info"),
                        dict(type="clock", nsec=10**9+i*10**7, duration=480, rate="1/48000", id=5),
                        dict(type="driver", id=5)])
        for j, node in enumerate(NODES):
            if j and (not i or (absent and i == 2)):
                continue
            records.append(dict(type="follower", id=j+7, name=node,
                                xrun_count=10 + (j or both)*sum(i >= n for n in rises)))
            if timed and j:
                signal = 10**9 + i*10**7 + 100
                records[-1].update(status="finished", signal=signal, awake=signal+10, finish=signal+20)
    tracks = summarize(log, records, dict(xruns=[count if both else 0, count], cycles=4),
                       1_010_000_000, 1_040_000_000, 2000, 5)
    return tracks if both else tracks["microphone"]


class CycleLoss(unittest.TestCase):
    def test_per_input_returns_across_mixer_splits_with_and_without_profile(self):
        from full_hd_cycles import packet_only

        text = LOG + """
Mix interruptions (10 ms return): 1 confirmed, 0 unconfirmed, wait 520 frames total, 520 frames longest
Mix brief returns in confirmed waits: 0 frames
Longest recovered wait in full mix at 48 kHz: start frame 200, stable from frame 720, 520 missing, 0 briefly complete
Recovered wait loss at 48 kHz: 0 system only, 520 microphone only, 0 both missing
Continuous coverage after last miss in this wait (48 kHz mix frame): system uninterrupted, microphone 720"""
        for read in (lambda t: packet_only(t, 2000), lambda t: observe(t, both=True)):
            tracks = read(text)
            summary = tracks["interruptions"]
            self.assertEqual(tracks["system"]["mix_returns"], [])
            row, = tracks["microphone"]["mix_returns"]
            self.assertEqual((row["start"], row["end"], row["continuous"]), (200, 720, 1280))
            self.assertEqual((row["gap"], row["mix_minus_raw"], row["selected"]), (0, -340, True))
            self.assertEqual(summary["input_returns"], dict(system=None, microphone=720))
            self.assertEqual(summary["longest_wait"]["missing"], 520)
            with self.assertRaisesRegex(ValueError, "source intervals"):
                read(text.replace("frame 200,", "frame 201,").replace("frame 720,", "frame 721,")
                     .replace("microphone 720", "microphone 721"))

    def test_brief_return_does_not_displace_the_last_individual_recovery(self):
        from full_hd_cycles import recovery_windows

        mix = dict(ranges=[dict(start=10, frames=64, system={}, microphone={}),
                           dict(start=74, frames=64, system={}, microphone={}),
                           dict(start=266, frames=128, system={})])
        text = """Mix interruptions (10 ms return): 1 confirmed, 0 unconfirmed, wait 384 frames total, 384 frames longest
Mix brief returns in confirmed waits: 128 frames
Longest recovered wait in full mix at 48 kHz: start frame 10, stable from frame 394, 256 missing, 128 briefly complete
Recovered wait loss at 48 kHz: 128 system only, 0 microphone only, 128 both missing
Continuous coverage after last miss in this wait (48 kHz mix frame): system 394, microphone 138"""
        self.assertEqual(recovery_windows(text, mix, 960)["input_returns"], dict(system=394, microphone=138))
        with self.assertRaisesRegex(ValueError, "mixer ranges"):
            recovery_windows(text.replace("128 system", "129 system").replace("128 both", "127 both"), mix, 960)

    def test_individual_runs_use_only_the_last_position_and_count_partial_tails(self):
        from full_hd_cycles import mix_returns

        track = dict(gaps=[dict(start=10, frames=64), dict(start=74, frames=64)],
                     losses=[dict(start=10, frames=64, gap=0, status="visible"),
                             dict(start=74, frames=64, gap=1, status="unaligned"),
                             dict(start=266, frames=128, status="ambiguous"),
                             dict(start=874, frames=1, status="unmatched")])
        recovery = dict(input_returns=dict(system=394), longest_wait=dict(end=394))
        a, b, c = mix_returns(track, 875, recovery, "system")
        self.assertEqual((a["start"], a["gap"], a["mix_minus_raw"], a["continuous"]), (10, 1, 0, 128))
        self.assertFalse(a["selected"])
        self.assertEqual(b, dict(start=266, end=394, continuous=480, selected=True, last_status="ambiguous"))
        self.assertEqual(c["continuous"], 0)
        self.assertNotIn("gap", c)
        recovery["longest_wait"]["end"] += 1
        with self.assertRaisesRegex(ValueError, "joint return"):
            mix_returns(track, 875, recovery, "system")
        track["gaps"][1]["frames"] -= 1
        with self.assertRaisesRegex(ValueError, "outside its timestamp"):
            mix_returns(track, 875, None, "system")

    def test_adjacent_gap_pair_requires_the_same_decision_and_late_bins(self):
        from full_hd_cycles import adjacent_returns

        report = ("system gap native: 0 packet 5 driver 128\n"
                  "system gap native: 1 packet 6 driver 128\n"
                  "system gap late: 0 packet 5 prior rejected [0, 0, 0], next accepted [30, 98, 0], dispatch interval 4 ns\n"
                  "system gap late: 1 packet 6 prior accepted [30, 98, 0], next accepted [8, 0, 0], dispatch interval 5 ns")
        def parse(text):
            track = dict(gaps=[{}, {}])
            adjacent_returns(text, "system", track)
            return track["gaps"][0].get("adjacent_return")
        self.assertEqual(parse(report), dict(packet=5, accepted=True, late_bins=[30, 98, 0]))
        self.assertIsNone(parse(report.replace("packet 6", "packet 7")))
        self.assertIsNone(parse(report.rsplit("prior", 1)[0]+"unavailable"))
        self.assertIsNone(parse(report.replace("system gap native: 0", "other gap native: 0")))
        rejected = report.replace("accepted [30, 98, 0]", "rejected [0, 0, 0]")
        self.assertFalse(parse(rejected)["accepted"])
        for bad in (report.replace("30, 98", "31, 97", 1),
                    rejected.replace("prior rejected [0, 0, 0], next accepted", "prior accepted [0, 0, 0], next accepted"),
                    report+"\n"+report.splitlines()[0]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse(bad)

    def test_return_prefix_matches_packet_identity_late_buckets_and_mixer_losses(self):
        from full_hd_cycles import late_prefixes

        line = "microphone gap late prefix: 0 packet 1 corrected 470 to 598, mix cursor 480, late 10, ahead 118 frames"
        report = ("microphone gap native: 0 packet 1 driver 384, available 1 to 1\n"
                  "microphone gap late: 0 packet 1 prior accepted [0, 0, 0], next accepted [10, 0, 0], dispatch interval 42 ns\n"
                  + line)
        track = dict(gaps=[dict(start=214, frames=256)], losses=[dict(start=214, frames=256),
                     dict(start=470, frames=10), dict(start=598, frames=4)])
        late_prefixes(report, "microphone", track, 960)
        self.assertEqual(track["gaps"][0]["late_prefix"], dict(
            packet=1, start=470, cursor=480, end=598, corrected_minus_raw=0,
            late_in_mix=10, ahead_in_mix=118, available=118))
        track["losses"].insert(2, dict(start=554, frames=2))
        late_prefixes(report, "microphone", track, 560)
        self.assertEqual(track["gaps"][0]["late_prefix"]["available"], 78)
        for invalid in (report+"\n"+line, report.replace("next accepted", "next rejected"),
                        report.replace("10, 0, 0", "0, 10, 0"), report.replace("driver", "clock"),
                        report.replace("cursor 480", "cursor 481"), report.replace("ahead 118", "ahead 117")):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                late_prefixes(invalid, "microphone", track, 960)
        track["losses"][1]["frames"] -= 1
        with self.assertRaisesRegex(ValueError, "outside mixer losses"):
            late_prefixes(report, "microphone", track, 960)

    def test_whole_late_packet_is_clipped_at_its_end_and_keeps_the_real_cursor(self):
        from full_hd_cycles import late_prefixes, prefix_timing

        report = ("system gap native: 0 packet 9394 driver 128, available 1 to 1\n"
                  "system gap late: 0 packet 9394 prior accepted [0, 0, 0], next accepted [128, 0, 0], dispatch interval 90 ns\n"
                  "system gap late whole: 0 packet 9394 corrected 1201751 to 1201879, mix cursor 1201920, late 128, ahead 0 frames\n"
                  "system whole timing: 0 block 1201440 due -12, dequeue -4, dispatch 3, delivery 12 ns from read start\n"
                  "system gap handoff: 0 prior producer 1 ns consumer 2 ns, next held 5 ns producer 2 ns consumer 9 ns")
        def parse(text):
            track = dict(gaps=[dict(start=1199703, frames=2048)], losses=[dict(start=1201751, frames=128)])
            late_prefixes(text, "system", track, 2880000)
            prefix_timing(text, "system", track)
            return track["gaps"][0]["late_whole"]
        whole = parse(report)
        self.assertEqual(whole["late_in_mix"], 128)
        self.assertEqual(whole["corrected_minus_raw"], 0)
        self.assertEqual(whole["available"], 0)
        self.assertEqual(whole["timing"]["delivery_ns"], 12)
        for bad in (report.replace("late whole:", "late prefix:"), report.replace("whole timing", "prefix timing"),
                    report.replace("late 128", "late 129"), report.replace("ahead 0", "ahead 1"),
                    report.replace("128, 0, 0", "127, 1, 0"), report.replace("1201879", "1201880")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse(bad)
        older = report.replace("1201920", "1202400").replace("1201440", "1201920").replace(
            "128, 0, 0", "0, 128, 0")
        with self.assertRaisesRegex(ValueError, "wrong prefix read"):
            parse(older)
        self.assertNotIn("timing", parse(older.split("system whole timing")[0]))

    def test_whole_late_bins_span_two_distance_ranges(self):
        from full_hd_cycles import late_prefixes

        log = ("system gap native: 0 packet 4 driver 128, available 1 to 1\n"
               "system gap late: 0 packet 4 prior accepted [0, 0, 0], next accepted [32, 96, 0], dispatch interval 90 ns\n"
               "system gap late whole: 0 packet 4 corrected 384 to 512, mix cursor 960, late 128, ahead 0 frames")
        track = dict(gaps=[dict(start=130, frames=256)], losses=[dict(start=384, frames=128)])
        late_prefixes(log, "system", track, 960)
        self.assertEqual(track["gaps"][0]["late_whole"]["corrected_minus_raw"], -2)
        for bad in (log.replace("32, 96", "96, 32"), log.replace("cursor 960", "cursor 10080")):
            with self.assertRaises(ValueError):
                late_prefixes(bad, "system", track, 960)

    def test_prefix_read_matches_handoff_even_when_dequeue_precedes_the_read(self):
        from full_hd_cycles import prefix_timing

        report = ("system prefix timing: 0 block 0 due -12, dequeue -4, dispatch 3, delivery 12 ns from read start\n"
                  "system gap handoff: 0 prior producer 1 ns consumer 2 ns, next held 5 ns producer 2 ns consumer 9 ns")
        split = dict(cursor=480)
        track = dict(gaps=[dict(late_prefix=split)])
        prefix_timing("", "system", track)
        self.assertNotIn("timing", split)
        prefix_timing(report, "system", track)
        self.assertEqual(split["timing"], dict(block=0, due_ns=-12, dequeue_ns=-4, dispatch_ns=3, delivery_ns=12))
        for bad in ("block 0", "due -12", "dispatch 3", "delivery 12", "held 5", "producer 2"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                prefix_timing(report.replace(bad, bad.split()[0]+" 8"), "system", track)
        with self.assertRaisesRegex(ValueError, "wrong prefix read"):
            prefix_timing(report, "system", dict(gaps=[{}]))

    def test_pending_read_counts_use_only_unique_input_gaps_and_sampled_waits(self):
        from full_hd_dispatch import pending_lines

        track = dict(losses=[dict(start=0, frames=3), dict(start=3, frames=2, gap=0),
                             dict(start=5, frames=2, gap=1), dict(start=7, frames=5, gap=2)],
                     gaps=[dict(prior_frames=128, wait_ns=t) for t in (None, 2_666_666, 2_666_667)])
        row = dict(start=1, frames=9, system="underrun", microphone="expired")
        tracks = dict(system=track, microphone=track, other_reads=[row])
        self.assertEqual(pending_lines(tracks), [
            "System audio pending during shared loss: 7 of 9 mix frames also fall inside a unique packet timestamp gap. "
            "Capture runnable wait reached one packet period for 3 of 5 frames with timing."])
        row["frames"] += 3
        with self.assertRaisesRegex(ValueError, "outside mixed"):
            pending_lines(tracks)
        tracks["other_reads"] = None
        self.assertEqual(pending_lines(tracks), [])

    def test_simultaneous_holes_require_shared_positions_and_joint_totals(self):
        from full_hd_cycles import buffered_holes

        summary = """Longest shared gap: 256 stereo frames from 10 at 48000 Hz
Shared gap system: expired 0, holes 256, underrun 0
Shared gap microphone: expired 1, holes 200, underrun 55
Shared loss totals (system expired): microphone expired 0, holes 0, underrun 0
Shared loss totals (system holes): microphone expired 1, holes 200, underrun 55
Shared loss totals (system underrun): microphone expired 0, holes 0, underrun 0
"""
        trace = """Simultaneous buffer hole trace: 2 intervals
Simultaneous buffer hole: 0 starts 11 for 150 mix frames
Simultaneous buffer hole: 1 starts 180 for 50 mix frames"""
        both = dict(system={}, microphone={})
        mix = dict(shared=256, system_only=8, microphone_only=0,
                   ranges=[dict(start=2, frames=8, system={}), dict(start=10, frames=128, **both),
                           dict(start=138, frames=128, **both)])
        self.assertEqual(buffered_holes(summary+trace, mix, 480),
                         [dict(start=11, frames=150), dict(start=180, frames=50)])
        from full_hd_cycles import other_reads
        holes = buffered_holes(summary+trace, mix, 480)
        reads = """Shared reads outside joint holes: 3 intervals
Shared read state: 0 starts 10 for 1 mix frames, system hole, microphone expired
Shared read state: 1 starts 161 for 19 mix frames, system hole, microphone underrun
Shared read state: 2 starts 230 for 36 mix frames, system hole, microphone underrun"""
        expected = other_reads(summary+reads, mix, 480, holes)
        self.assertEqual(expected[0], dict(start=10, frames=1, system="hole", microphone="expired"))
        self.assertEqual(sum(r["frames"] for r in expected), 56)
        self.assertIsNone(other_reads(summary, mix, 480, holes))
        self.assertIsNone(other_reads(summary+"Shared reads outside joint holes: unavailable", mix, 480, holes))
        for old, new in (("3 intervals", "2 intervals"), ("161 for", "160 for"), ("10 for", "9 for"),
                         ("system hole,", "system expired,"), ("microphone expired", "microphone hole"),
                         ("19 mix", "18 mix"), ("2 starts", "1 starts")):
            with self.subTest(old=old), self.assertRaisesRegex(ValueError, "shared read"):
                other_reads(summary+reads.replace(old, new), mix, 480, holes)
        self.assertIsNone(buffered_holes(summary, mix, 480))
        self.assertIsNone(buffered_holes(summary+"Simultaneous buffer hole trace: unavailable", mix, 480))
        for old, new in (("2 intervals", "1 intervals"), ("11 for", "9 for"), ("180 for", "161 for"),
                         ("50 mix frames", "49 mix frames"), ("1 starts 180", "0 starts 180")):
            with self.subTest(old=old), self.assertRaisesRegex(ValueError, "simultaneous hole"):
                buffered_holes(summary+trace.replace(old, new), mix, 480)

    def test_joint_empty_coverage_clips_both_routes_and_checks_output(self):
        from empty_mix import coverage, verify_shared

        def track(offset):
            return dict(gaps=[dict(start=10, frames=256, empty="positioned",
                                   empty_span=dict(offset=offset, frames=128))])

        item = dict(start=10, frames=256, system=dict(gaps=[0]), microphone=dict(gaps=[0]))
        mix = dict(shared=256, ranges=[item, dict(start=266, frames=5, system=dict(gaps=[]))])
        tracks = dict(system=track(128), microphone=track(128))
        measured = coverage(tracks, mix)
        self.assertEqual(measured, dict(both=128, system_only=0, microphone_only=0, neither=128, unknown=0))
        line = ("PipeWire EMPTY coverage of 256 shared missing mix frames. Both inputs 128, "
                "system only 0, microphone only 0, neither 128, unknown 0.")
        verify_shared(line, measured)
        for bad in ("", line+"\n"+line, line.replace("neither 128", "neither 0")):
            with self.assertRaisesRegex(ValueError, "shared EMPTY report"):
                verify_shared(bad, measured)
        tracks["microphone"] = track(64)
        self.assertEqual(coverage(tracks, mix), dict(both=64, system_only=64, microphone_only=64,
                                                    neither=64, unknown=0))
        tracks["microphone"] = track(-64)
        self.assertEqual(coverage(tracks, mix)["microphone_only"], 64)
        for owners in ([], [0, 1], None):
            item["system"]["gaps"] = owners
            self.assertEqual(coverage(tracks, mix)["unknown"], 256)
        item["system"]["gaps"] = [0]
        tracks["system"]["gaps"][0]["empty"] = "disjoint"
        self.assertEqual(coverage(tracks, mix)["unknown"], 256)
        tracks["system"]["gaps"][0]["empty"] = "none"
        self.assertEqual(coverage(tracks, mix)["neither"], 192)
        with self.assertRaisesRegex(ValueError, "incomplete shared"):
            coverage(tracks, dict(mix, shared=255))
        item["start"] = 9
        with self.assertRaisesRegex(ValueError, "outside raw"):
            coverage(tracks, mix)

    def test_clock_partition_splits_shared_loss_at_both_edges(self):
        from full_hd_cycles import clock_partition
        def track(left, right):
            return dict(gaps=[dict(start=0, frames=100, driver_minus_raw_start=left,
                                   driver_minus_raw_end=right-100)])
        item = dict(start=5, frames=90, system=dict(gaps=[0]), microphone=dict(gaps=[0]))
        mix = dict(system_only=0, microphone_only=0, shared=90, ranges=[item])
        tracks = dict(system=track(10, 65), microphone=track(40, 90))
        self.assertEqual(clock_partition(mix, tracks)["shared"],
                         dict(neither=10, system=30, both=25, microphone=25))
        for window in ((65, 90), (65, 65)):
            tracks["microphone"] = track(*window)
            self.assertNotIn("both", clock_partition(mix, tracks)["shared"])
        tracks["microphone"] = track(15, 12)
        self.assertEqual(clock_partition(mix, tracks)["shared"], dict(unknown=90))
        item["microphone"]["gaps"] = []
        self.assertEqual(clock_partition(mix, tracks)["shared"], dict(unmatched=90))
        item["system"]["gaps"] = [0, 1]
        self.assertEqual(clock_partition(mix, tracks)["shared"], dict(ambiguous=90))
        with self.assertRaisesRegex(ValueError, "accounting"):
            clock_partition(dict(mix, shared=89), tracks)

    def test_driver_clock_partition_never_assumes_a_legacy_origin(self):
        from full_hd_cycles import packet_only
        self.assertEqual(packet_only(LOG, 2000)["clock_partition"]["microphone_only"], dict(unknown=520))
        text = LOG+"\nMix anchor microphone: -20 frames from first gap cycle"
        self.assertEqual(packet_only(text, 2000)["clock_partition"]["microphone_only"],
                         dict(microphone=220, neither=300))

    def test_anchor_compares_graph_window_with_mixer_positions(self):
        self.assertNotIn("clock_overlap", observe())
        mic = observe(LOG+"\nMix anchor microphone: -20 frames from first gap cycle")
        gap, = mic["gaps"]
        # Graph window [500,1460), raw gap [100,1060), mixer loss [200,720).
        self.assertEqual((gap["driver_minus_raw_start"], gap["driver_minus_raw_end"]), (400, 400))
        self.assertEqual(mic["clock_overlap"], dict(inside=220, outside=300, unknown=0))

    def test_clock_overlap_keeps_ambiguous_and_reversed_ranges_unknown(self):
        from full_hd_cycles import clock_overlap
        gaps = [dict(start=0, prior_frames=30, frames=20) for _ in range(3)]
        losses = [dict(start=0, frames=20, gap=i) for i in range(3)] + [dict(start=10, frames=3)]
        result = clock_overlap([(50, 110), (100, 105), (70, 100)], gaps, losses, 100)
        self.assertEqual(result, dict(inside=10, outside=30, unknown=23))
        self.assertEqual(gaps[0]["driver_minus_raw_start"], -20)
        self.assertEqual(gaps[0]["driver_minus_raw_end"], -10)

    def test_return_is_one_transition_and_following_can_cross_worker_boundary(self):
        mic = observe(timed=True)
        gap, = mic["gaps"]
        self.assertEqual(gap["xrun_delta"], 1)
        self.assertEqual(gap["return_window"], dict(returning=dict(delta=0, in_worker=True),
                                                     following=dict(delta=1, in_worker=False)))
        self.assertEqual(mic["xrun_intervals"]["exit"], dict(xruns=1, unpaired=0))
        self.assertTrue(mic["rises"][1]["finished"])
        self.assertEqual(mic["rises"][1]["state"], "ordered")

    def test_return_needs_unique_adjacent_visible_readings(self):
        from full_hd_cycles import return_window
        rows = [dict(stamp=i*10**7, duration=480, inputs={"mic": i}) for i in range(4)]

        def read(spans):
            from recording_xruns import return_cycles
            pairs = [(a*480, b*480) for a, b in spans]
            return return_window(rows, return_cycles(rows, "mic", pairs, spans)[0], 0, 10**8)

        self.assertIsNone(read([[0, 3]])["following"])
        self.assertIsNone(read([[0, 2], [2, 3]])["following"])
        self.assertIsNone(read([[0, 2], [1, 2]])["returning"])
        rows[1]["inputs"].clear()
        rows[3]["stamp"] += 10**7
        self.assertEqual(read([[0, 2]]), dict(returning=None, following=None))

    def test_unmatched_gap_still_blocks_a_following_xrun(self):
        # The next packet was received at cycle 4. Its gap ends outside
        # the profile, so cycle 5 cannot be used as a gap-free control.
        text = LOG.replace("1 intervals", "2 intervals")
        extra = [line.replace(" 0 ", " 1 ", 1) if line.split(": ")[1].startswith("0 ") else line
                 for line in LOG.splitlines()[2:10]]
        second = "\n".join(extra).replace("starts 100", "starts 1540").replace(
            "48480 to 49920", "49920 to 51360").replace("packet 3", "packet 4")
        text = text.replace("\nsystem: ", "\n"+second+"\nsystem: ")
        mic = observe(text, timed=True)
        a, b = mic["gaps"]
        self.assertEqual(b["window"], "unmatched")
        self.assertEqual(a["return_window"], dict(returning=dict(delta=0, in_worker=True), following=None))
        self.assertEqual(mic["xruns"], 2)

    def test_shared_two_rises_count_mixer_frames_once(self):
        from full_hd_cycles import packet_only, return_pattern
        traces, mix = LOG.split("system: ", 1)
        trace = traces.split("\n", 1)[1]
        text = trace.replace("microphone", "system") + trace + "system: " + mix.replace(
            "2000/2000 aligned frames, missing 0", "1960/2000 aligned frames, missing 40").replace(
            "Both inputs missing: 0", "Both inputs missing: 40").replace(
            "system mix losses: 0 spans", "system mix losses: 1 spans\nsystem mix loss: 500 for 40 frames, unseen")
        tracks = observe(text, rises=(4, 5, 5), both=True)
        counts = tracks["return_loss"]
        self.assertEqual(counts["shared"], dict(two_rises=40, other=0, unknown=0))
        self.assertEqual(counts["microphone_only"]["two_rises"], 480)
        self.assertEqual(sum(sum(row.values()) for row in counts.values()), 520)
        self.assertNotIn("return_loss", packet_only(text, 2000))
        part = dict(system=dict(gaps=[0]), microphone=dict(gaps=[0]))
        gap = tracks["microphone"]["gaps"][0]
        self.assertEqual(gap["return_window"]["following"]["delta"], 2)
        gap["return_window"]["following"]["delta"] = 0
        self.assertEqual(return_pattern(part, tracks), "other")
        gap["returning"] += 1
        self.assertEqual(return_pattern(part, tracks), "unknown")
        gap["returning"] -= 1
        gap["return_window"]["following"] = None
        self.assertEqual(return_pattern(part, tracks), "unknown")

    def test_common_indices_and_worker_boundary(self):
        mic = observe()
        self.assertEqual((mic["xruns"], mic["worker_xruns"]), (2, 1))
        self.assertEqual([(r["last"], r["gaps"]) for r in mic["rises"]], [(3, [0]), (5, [])])
        self.assertEqual([(r["cycle"], r["frames"]) for r in mic["losses"]], [(2, 380), (3, 140)])
        self.assertEqual(mic["gaps"][0]["wait_ns"], 250)
        self.assertEqual(mic["gaps"][0]["returning"], 4)
        with self.assertRaises(ValueError):
            observe(count=2)

    def test_dispatch_clock_and_missing_poll(self):
        data = observe()["gaps"][0]["dispatch"]
        self.assertEqual(data["off_cpu_ns"], [24990900, 24991100])
        self.assertEqual(data["cpu_ns"], 9000)
        self.assertFalse(data["waited_period"])
        self.assertIsNone(data["poll_ns"])
        self.assertEqual(data["signals"], dict(preceding=None, returning=None))
        with self.assertRaises(ValueError):
            observe(LOG.replace("worker: 0", "worker: 1"))

    def test_earlier_poll_costs_partition_only_intervening_time(self):
        from test_native_dispatch import POLL
        text = LOG.replace("microphone gap poll: 0 unavailable", POLL.replace(
            "system", "microphone").replace("before final poll 60", "before final poll 24999899"))
        data = observe(text)["gaps"][0]["dispatch"]
        self.assertEqual(data["earlier"], dict(
            callback=dict(count=1, wall_ns=20, cpu_ns=5, before_first_ns=15),
            timeout=dict(count=1, wall_ns=26, cpu_ns=6),
            other=dict(count=1, wall_ns=5, cpu_ns=0, interrupted=1)))
        self.assertEqual(data["poll_ns"]["intervening"], 51)
        self.assertEqual(data["poll_ns"]["wait"], 71)
        for old, new in (("20 ns (before", "26 ns (before"), ("15 ns)", "21 ns)"),
                         ("11 ns CPU", "10 ns CPU"), ("interrupted 1", "interrupted 2")):
            with self.subTest(change=new), self.assertRaises(ValueError):
                observe(text.replace(old, new))

    def test_ready_poll_result_excludes_audio_callbacks_and_interruptions(self):
        from full_hd_cycles import packet_only
        from full_hd_dispatch import verify_recorder
        from test_native_dispatch import POLL
        poll = POLL.replace("system", "microphone").replace("before final poll 60", "before final poll 24999899")
        text = LOG.replace("microphone gap poll: 0 unavailable", poll.replace("interrupted 1", "interrupted 0"))
        line = ("\nmicrophone gap ready: 0 1 polls without audio callback, max result 3, "
                "elapsed 5 ns, CPU 0 ns, wait 4 ns")
        for data in (observe(text+line), packet_only(text+line, 2000)["microphone"]):
            other = data["gaps"][0]["dispatch"]["earlier"]["other"]
            self.assertEqual(other["ready"], dict(count=1, max_result=3, wall_ns=5, cpu_ns=0, wait_ns=4))
        with self.assertRaisesRegex(ValueError, "missing ready poll"):
            verify_recorder(text, packet_only(text, 2000))
        for bad in (line+line, line.replace("0 1 polls", "1 1 polls"), line.replace("1 polls", "2 polls"),
                    line.replace("result 3", "result 0"), line.replace("result 3", "result 2147483648"),
                    line.replace("elapsed 5", "elapsed 4"), line.replace("CPU 0", "CPU 1"),
                    line.replace("wait 4", "wait 6")):
            with self.subTest(line=bad), self.assertRaises(ValueError):
                observe(text+bad)

    def test_ready_poll_timing_can_only_use_its_own_part_of_other_returns(self):
        from full_hd_dispatch import attach_ready
        other = dict(count=3, interrupted=1, wall_ns=18, cpu_ns=6, wait_ns=12)
        gap = dict(dispatch=dict(earlier=dict(other=other)))
        line = ("system gap ready: 0 2 polls without audio callback, max result 1, "
                "elapsed 15 ns, CPU 4 ns, wait 9 ns")
        for bad in (line.replace("wait 9 ns", "wait unavailable"), line.replace("wait 9", "wait 8"),
                    line.replace("CPU 4", "CPU 2"), line.replace("wait 9", "wait 13")):
            with self.assertRaises(ValueError):
                attach_ready(bad, "system", [gap])
        attach_ready(line, "system", [gap])
        self.assertEqual(other["ready"]["wait_ns"], 9)
        del other["wait_ns"]
        attach_ready(line.replace("wait 9 ns", "wait unavailable"), "system", [gap])
        self.assertIsNone(other["ready"]["wait_ns"])

    def test_earlier_callback_routes_and_event_wait_are_independent(self):
        from test_native_dispatch import POLL
        text = LOG.replace("microphone gap poll: 0 unavailable", POLL.replace(
            "system", "microphone").replace("before final poll 60", "before final poll 24999899"))
        for route in ("peer_pcm", "peer_empty", "no_buffer+peer_pcm"):
            sample = text.replace("interrupted 1", f"interrupted 1, route callbacks {route}, "
                                  "intervening SPA before/wait 2/12 1/24 0/5 ns")
            earlier = observe(sample)["gaps"][0]["dispatch"]["earlier"]
            self.assertEqual(earlier["callback"]["routes"], [route])
            self.assertEqual(earlier["callback"]["wait_ns"], 12)
            self.assertEqual(earlier["callback"]["after_ns"], 6)
            self.assertEqual(earlier["timeout"]["wait_ns"], 24)
            self.assertEqual(earlier["other"]["wait_ns"], 5)
        for wrong in ("peer_pcm peer_empty", "inactive+no_buffer", "unknown"):
            with self.assertRaises(ValueError):
                observe(sample.replace("no_buffer+peer_pcm", wrong))
        with self.assertRaises(ValueError):
            observe(sample.replace("2/12", "2/14"))

    def test_indexed_route_entry_survives_native_dispatch_extraction(self):
        from test_native_dispatch import POLL
        text = LOG.replace("microphone gap poll: 0 unavailable", POLL.replace(
            "system", "microphone").replace("before final poll 60", "before final poll 24999899"))
        sample = text.replace("interrupted 1", "interrupted 1, route callbacks empty_sized, "
                              "last route entry 41 ns before final poll at index 0")
        def callback(line):
            return observe(line)["gaps"][0]["dispatch"]["earlier"]["callback"]

        self.assertEqual(callback(sample)["last_route"], dict(index=0, lead_ns=41))
        self.assertNotIn("last_route", callback(sample.replace(" at index 0", "")))
        for bad in (sample.replace("index 0", "index 1"), sample.replace("empty_sized", "peer_empty"),
                    sample.replace("41 ns before", "25000000 ns before")):
            with self.assertRaises(ValueError):
                callback(bad)

    def test_earlier_poll_missing_measurement_and_empty_group(self):
        self.assertIsNone(observe()["gaps"][0]["dispatch"]["earlier"])
        text = LOG.replace("poll: 0 unavailable", (
            "poll: 0 0 intervening, before final poll 99 ns, until dequeue 24999900 ns, "
            "intervening time 0 ns, intervening work 0 callbacks 0 timeouts 0 ns CPU "
            "(callback polls 0 ns, timeout polls 0 ns), elapsed callback polls 0 ns "
            "(before first 0 ns), timeout polls 0 ns, interrupted 0, first callback unavailable"))
        self.assertEqual(observe(text)["gaps"][0]["dispatch"]["earlier"], {})

    def test_dispatch_timeline_distinguishes_scheduled_and_actual_driver(self):
        from full_hd_dispatch import delivery_order
        times = [dict(stamp=10**9 + i*10**7, driver_signal=10**9 + i*10**7 + 310,
                      duration=480) for i in range(2)]
        pair = dict(preceding=None, returning=dict(signal_ns=410))
        poll = dict(callback_cycle_ns=[400, 420], poll_ns=dict(after=25, first_to_input=5, input_to_dequeue=20),
                    signals=dict(returning=dict(exit_minus_signal_ns=[-35, -15])))
        def read():
            return delivery_order(times, 1, pair, poll)
        self.assertEqual(read(), dict(scheduled_ns=0, prior_driver_ns=-9999690, return_driver_ns=310,
                                      return_input_ns=410, exit_ns=[375, 395], dequeue_ns=[425, 445]))
        times[1]["driver_signal"] = times[0]["driver_signal"]
        self.assertNotIn("return_driver_ns", read())
        poll["signals"]["returning"]["exit_minus_signal_ns"][0] += 1
        with self.assertRaises(ValueError):
            read()
        times[0]["duration"] = 128
        self.assertIsNone(read())

    def test_fixed_control_windows_require_flat_counters_and_unique_signals(self):
        from full_hd_dispatch import signal_spacing
        cycles, samples = [], []
        for i in range(11):
            stamp = 10**9 + i*10**7
            delay = 4000000 if i == 5 else 0
            cycles.append(dict(stamp=stamp, duration=480, driver_signal=stamp+100+delay))
            sample = dict(signal_state="current", signal_ns=200+i+delay, wake_ns=None)
            samples.append((sample, "rise" if i in (6, 7) else "flat"))

        def read(spans=((4, 6),)):
            return signal_spacing(cycles, samples, spans, 0, 480)

        regular = dict(driver_ns=10000000, input_ns=10000001)
        self.assertEqual(read(), dict(before=regular, gap=dict(driver_ns=6000000, input_ns=6000001), after=regular))
        self.assertIsNone(read([(4, 6), None]))
        self.assertIsNone(read([(4, 6), (9, 10)])["after"])
        self.assertIsNone(read([(4, 7)]))
        samples[3] = (samples[3][0], "rise")
        self.assertIsNone(read()["before"])
        self.assertEqual(read()["after"], regular)
        samples[10][0].update(signal_state="previous", signal_ns=-20)
        self.assertIsNone(read()["after"])
        cycles[5]["driver_signal"] = cycles[6]["stamp"]
        self.assertIsNone(read()["gap"])
        cycles[5]["duration"] = 256
        self.assertEqual(read(), dict(before=None, gap=None, after=None))

    def test_single_ready_wait_preserves_all_unallocated_time(self):
        from full_hd_dispatch import delivery_order
        cycles = [dict(stamp=10**9 + i*10**7, duration=480) for i in range(2)]
        other = dict(wall_ns=5273835, after_ns=6797, ready=dict(count=1, wall_ns=5273835))
        parts = dict(before=1194, wait=1040, after=3640, callback_to_dequeue=264,
                     intervening=5273835, between_polls=6813)
        dispatch = dict(callback_cycle_ns=[54870, 54907], poll_ns=parts,
                        earlier=dict(other=other), intervening=1)

        def read():
            return delivery_order(cycles, 1, dict(preceding=None, returning=None), dispatch)

        self.assertEqual(read()["ready_exit_ns"], [35386, 42236])
        parts["between_polls"] = 0
        self.assertEqual(read()["ready_exit_ns"], [42199, 42236])
        dispatch["intervening"] = 2
        self.assertNotIn("ready_exit_ns", read())
        dispatch["intervening"] = 1
        other["ready"]["wall_ns"] -= 1
        with self.assertRaisesRegex(ValueError, "single ready poll"):
            read()
        del other["ready"]
        self.assertNotIn("ready_exit_ns", read())

    def test_wait_cycle_requires_consistent_exit_and_tail_on_the_same_input(self):
        from test_native_dispatch import POLL
        text = LOG.replace("microphone gap poll: 0 unavailable", POLL.replace(
            "system", "microphone").replace("before final poll 60", "before final poll 24999899"))
        line = ("\nmicrophone gap event wait: 0 exit -13 to -4 ns from cycle, "
                "cycle uncertain wait, 24 ns to dequeue")
        self.assertNotIn("wait_cycle", observe(text)["gaps"][0]["dispatch"])
        row = observe(text+line)["gaps"][0]["dispatch"]["wait_cycle"]
        self.assertEqual(row, dict(exit_ns=[-13, -4], position="uncertain", to_dequeue_ns=24))
        for bad in (line+line, line.replace("0 exit", "1 exit"), line.replace("-13", "-12"),
                    line.replace("uncertain", "inside"), line.replace("24 ns", "23 ns"),
                    line.replace("microphone", "system")):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "wait cycle"):
                observe(text+bad)

    def test_wait_cycle_keeps_rounding_on_both_sides_of_the_wait(self):
        from full_hd_dispatch import wait_cycle
        parts = dict(after=0, callback_to_dequeue=7, wait=100000)
        for value, expected in ((-10419, "after"), (-10418, "uncertain"), (10418, "uncertain"),
                                (10419, "inside"), (89582, "uncertain"), (110418, "uncertain"),
                                (110419, "before")):
            self.assertEqual(wait_cycle(dict(callback_cycle_ns=[value, value], poll_ns=parts))["position"],
                             expected)

    def test_event_wait_and_signals_use_common_cycle_origin(self):
        text = LOG.replace("poll: 0 unavailable", (
            "poll: 0 0 intervening, before final poll 99 ns, until dequeue 24999900 ns, "
            "intervening time 0 ns, first callback 24999800 ns, callback relative to cycle 299 to 301 ns, "
            "input after first 10 ns, CPU before callback 6 ns, "
            "SPA before/wait/after 5/24999786/9 ns, CPU 1/3/2 ns, poll request 10 ms"))
        data = observe(text, timed=True)["gaps"][0]["dispatch"]
        self.assertEqual(sum(data["poll_ns"].values()), 24999999)
        self.assertEqual(data["phase_cpu_ns"]["wait"], 3)
        signal = data["signals"]["returning"]
        self.assertEqual((signal["cycle"], signal["observed"], signal["phase"]), (4, 4, "inside"))
        self.assertEqual(signal["exit_minus_signal_ns"], [190, 192])
        self.assertEqual(data["signals"]["preceding"]["cycle"], 3)
        self.assertEqual(data["order"], dict(scheduled_ns=0, prior_input_ns=-9999900, return_input_ns=100,
                                             exit_ns=[290, 292], dequeue_ns=[399, 401]))
        with self.assertRaises(ValueError):
            observe(text.replace("24999786", "24999787"))

    def test_missing_clock_is_not_zero_and_period_is_inclusive(self):
        text = LOG.replace("CPU 9000 ns in 24999900 to 25000100 ns", "unavailable")
        data = observe(text.replace("runnable wait 250", "runnable wait 10000000"))["gaps"][0]["dispatch"]
        self.assertIsNone(data["off_cpu_ns"])
        self.assertTrue(data["waited_period"])
        self.assertIsNone(observe(text.replace(
            "elapsed 25000000 ns, CPU 200 ns, runnable wait 250 ns, timeslices 3", "unavailable"
        ))["gaps"][0]["dispatch"]["waited_period"])

    def test_empty_declaration_is_clipped_to_actual_losses_on_both_clock_paths(self):
        from full_hd_cycles import packet_only
        # Raw gap [100,1060), mixer loss [200,720), cycle boundary 580.
        for offset, raw, pieces in [(-200, 280, [180, 0]), (200, 480, [280, 140]),
                                    (620, 340, [0, 0]), (960, 0, [0, 0])]:
            text = LOG.replace("false to false, reasons none to none, empty none",
                               f"false to true, reasons none to empty_sized, empty 1 chunks 480 frames at {offset}")
            mic = observe(text, absent=True)
            self.assertEqual([loss["empty_frames"] for loss in mic["losses"]], pieces)
            for data in (mic, packet_only(text, 2000)["microphone"]):
                gap, = data["gaps"]
                self.assertEqual(gap["empty_span"]["overlap"], raw)
                self.assertEqual(gap["empty_mix_frames"], sum(pieces))
                self.assertEqual(data["empty_mix"], dict(covered=sum(pieces), outside=520-sum(pieces), unknown=0))

    def test_empty_unknown_does_not_imply_zero_overlap(self):
        from full_hd_cycles import empty_coverage
        text = LOG.replace("false to false, reasons none to none, empty none",
                           "false to true, reasons none to empty_sized, empty disjoint")
        self.assertEqual(observe(text)["empty_mix"], dict(covered=0, outside=0, unknown=520))
        self.assertEqual(observe()["empty_mix"], dict(covered=0, outside=520, unknown=0))
        self.assertEqual(empty_coverage([], [dict(status="ambiguous", frames=3),
                                             dict(status="unmatched", frames=5)])["unknown"], 8)
        gap = dict(empty="positioned", start=2, frames=10, empty_span=dict(offset=0, frames=5, overlap=5))
        for bad in ([dict(gap=0, start=1, frames=5)], [dict(gap=0, start=2, frames=5)] * 2):
            with self.assertRaises(ValueError):
                empty_coverage([gap], bad)

    def test_shared_frames_count_only_the_mixer_intersection(self):
        trace = LOG.replace("2000/2000 aligned frames, missing 0", "1960/2000 aligned frames, missing 40")
        trace = trace.replace("Both inputs missing: 0", "Both inputs missing: 40").replace(
            "system mix losses: 0 spans", "system mix losses: 1 spans\nsystem mix loss: 500 for 40 frames, unseen")
        from full_hd_cycles import packet_only
        self.assertEqual(packet_only(trace, 2000)["shared_empty"]["unknown"], 40)
        gap, = observe(trace)["gaps"]
        self.assertNotIn("shared", gap)
        self.assertEqual(gap["shared_frames"], 40)
        self.assertEqual(observe()["gaps"][0]["shared_frames"], 0)

    def test_unpaired_rise_has_no_single_cycle_or_wake(self):
        mic = observe(absent=True)
        self.assertEqual(mic["rises"][0], dict(first=1, last=3, delta=1))
        self.assertEqual(mic["losses"][0]["status"], "absent")

    def test_unaligned_driver_keeps_frames_without_assigning_cycle(self):
        mic = observe(LOG.replace("driver 1440", "driver unknown"))
        self.assertEqual(mic["losses"], [dict(start=200, frames=520, status="unaligned", gap=0)])

    def test_ambiguous_and_unmatched_positions_do_not_borrow_a_cycle(self):
        for owners, status in [([0, 1], "ambiguous"), ([], "unmatched")]:
            part = dict(start=20, frames=2, system=dict(gaps=owners))
            self.assertEqual(split_loss(part, "system", [], [], [], NODES[0], 0),
                             [dict(start=20, frames=2, status=status)])


class ReferencePause(unittest.TestCase):
    def test_window_is_intersection_not_entire_signal_call(self):
        from full_hd_cycles import pause_window
        stamps = list(range(0, 200, 10))
        pause = (40, 100, dict(observed_ns=50))
        window = pause_window(stamps, pause, 20, 150)
        self.assertEqual(window["possible"], [4, 10])
        self.assertEqual(window["confirmed"], [5, 9])
        for a, b in [(10, 100), (40, 160), (40, 140), (40, 80)]:
            with self.assertRaises(ValueError):
                pause_window(stamps, (a, b, pause[2]), 20, 150)

    def test_unpaired_count_is_not_assigned_to_its_final_timestamp(self):
        from full_hd_cycles import pause_counts
        data = dict(losses=[dict(cycle=4, frames=25), dict(cycle=5, frames=50),
                            dict(cycle=9, frames=15), dict(frames=10)],
                    rises=[dict(last=5, delta=3), dict(last=5, delta=1, gaps=[]),
                           dict(last=10, delta=2, gaps=[0])])
        result = pause_counts(data, dict(possible=[4, 10], confirmed=[5, 9]))
        self.assertEqual(result["missing"], dict(confirmed=50, boundary=40, outside=0, unassigned=10))
        self.assertEqual(result["xruns"], dict(confirmed=1, boundary=0, outside=2, unassigned=3))


class SharedPacketReport(unittest.TestCase):
    def test_shared_callbacks_require_complete_counts_on_both_sides(self):
        from full_hd_dispatch import verify_shared_callbacks
        tracks = {}
        text = ""
        for name in ("system", "microphone"):
            text += f"{name} gap trace: 6 intervals, 0 omitted\n"
            gaps = []
            for i in range(6):
                start = i*512 + int(name == "microphone" and i == 5)
                text += f"{name} gap cycles: {start} to {start+256}, missing 128 input frames\n"
                gaps.append(dict(start=i*512, frames=128, prior_frames=128, shared_frames=128,
                                 driver_step=256, wait_ns=0, dispatch=dict(intervening=0)))
            tracks[name] = dict(gaps=gaps)
        gaps[1]["dispatch"] = dict(intervening=1, counts=dict(with_callback=0))
        gaps[2]["dispatch"] = dict(intervening=2, counts=dict(with_callback=1))
        gaps[3]["dispatch"] = dict(intervening=1)
        tracks["system"]["gaps"][3]["dispatch"] = dict(intervening=1, counts=dict(with_callback=1))
        gaps[4]["wait_ns"] = 2666667
        line = ("Before the final poll for these shared frames, neither trace had an intervening poll for 128 frames. "
                "Intervening polls had no audio callbacks for 128 frames and at least one audio callback "
                "for 128 frames. Incomplete callback counts for 128 frames.\n")
        self.assertEqual(verify_shared_callbacks(text+line, tracks),
                         dict(none=128, without_audio=128, with_audio=128, incomplete=128))
        for bad in ("", line*2, line.replace("128", "256")):
            with self.assertRaisesRegex(ValueError, "shared callback"):
                verify_shared_callbacks(text+bad, tracks)
        gaps[2]["dispatch"]["counts"]["with_callback"] = 3
        with self.assertRaisesRegex(ValueError, "audio callback"):
            verify_shared_callbacks(text+line, tracks)

    def test_double_clocks_require_two_matching_trailing_marks_and_short_waits(self):
        from full_hd_dispatch import verify_packet_clocks

        text = ""
        tracks = {}
        for name in ("system", "microphone"):
            text += (f"{name} gap trace: 1 intervals, 0 omitted\n"
                     f"{name} gap cycles: 128 to 512, missing 256 input frames\n")
            span = dict(chunks=1, offset=128, frames=128, overlap=128, uncovered=128, trailing=0)
            gap = dict(start=500, frames=256, shared_frames=256, prior_frames=128, driver_step=384,
                       wait_ns=2_666_666, empty="positioned", empty_span=span)
            tracks[name] = dict(gaps=[gap])
        line = ("Shared two-packet gaps with short runnable waits and EMPTY only on the second packet on "
                "both inputs covered 256 frames. Graph timestamps matched for 256, differed for 0 and "
                "could not be verified for 0.\n")
        self.assertEqual(verify_packet_clocks(text+line, tracks, double=True)["matched"], 256)
        self.assertEqual(sum(verify_packet_clocks(text+line, tracks).values()), 0)
        shifted = text.replace("microphone gap cycles: 128 to 512", "microphone gap cycles: 129 to 513")
        different = line.replace("for 256, differed for 0", "for 0, differed for 256")
        self.assertEqual(verify_packet_clocks(shifted+different, tracks, double=True)["different"], 256)
        for wrong in (text, text+line*2, shifted+line):
            with self.assertRaisesRegex(ValueError, "wrong shared"):
                verify_packet_clocks(wrong, tracks, double=True)
        for update in (dict(wait_ns=None), dict(wait_ns=2_666_667), dict(shared_frames=255),
                       dict(empty_span=dict(span, chunks=2)), dict(start=501)):
            tracks["microphone"]["gaps"] = [dict(gap, **update)]
            self.assertEqual(sum(verify_packet_clocks(text, tracks, double=True).values()), 0)

    def test_short_waits_use_both_polls_only_at_matched_clocks(self):
        from full_hd_dispatch import verify_packet_clocks

        tracks = {}
        text = ""
        for name in ("system", "microphone"):
            text += f"{name} gap trace: 5 intervals, 0 omitted\n"
            gaps = []
            for i in range(5):
                start = i*512
                text += f"{name} gap cycles: {start} to {start+256}, missing 128 input frames\n"
                parts = dict(wait=5_333_334, after=2_666_664, first_to_input=1, input_to_dequeue=1)
                gaps.append(dict(start=start, frames=128, prior_frames=128, shared_frames=128, driver_step=256,
                                 wait_ns=2_666_666, dispatch=dict(poll_ns=parts)))
            tracks[name] = dict(gaps=gaps)
        gaps[1]["dispatch"]["poll_ns"]["wait"] -= 1
        gaps[2]["dispatch"]["poll_ns"] = dict(wait=5_333_334, after=1, callback_to_dequeue=2_666_666)
        gaps[3]["dispatch"]["poll_ns"] = None
        gaps[4]["wait_ns"] += 1
        text += "Graph timestamps matched for 640 shared frames, differed for 0 and could not be verified for 0.\n"
        line = ("With matching graph timestamps and both runnable waits below one period, both final event waits "
                "lasted at least two periods and both dequeues followed in less than one period for 128 of 384 "
                "measured shared frames. Incomplete poll timing for 128 frames.\n")
        self.assertEqual(verify_packet_clocks(text+line, tracks)["matched"], 640)
        for bad in ("", line*2, line.replace("384", "512"), line.replace("128 of", "256 of")):
            with self.assertRaisesRegex(ValueError, "short-wait"):
                verify_packet_clocks(text+bad, tracks)
        gaps[0]["dispatch"]["poll_ns"]["first_to_input"] = -1
        with self.assertRaisesRegex(ValueError, "invalid final"):
            verify_packet_clocks(text+line, tracks)

    def test_post_gap_recovery_counts_windows_and_checks_both_inputs(self):
        from full_hd_dispatch import verify_recovery
        tracks = {}
        text = ""
        for name in ("system", "microphone"):
            text += f"{name} gap trace: 4 intervals, 0 omitted\n"
            tracks[name] = dict(gaps=[], mix_returns=[])
            for start, size in ((0, 128), (1024, 256), (2304, 128), (3200, 128)):
                text += f"{name} gap cycles: {start+500} to {start+500+2*size}, missing {size} input frames\n"
                tracks[name]["gaps"].append(dict(start=start, prior_frames=size, frames=size,
                                                 driver_step=2*size, shared_frames=size))
                tracks[name]["mix_returns"].append(dict(start=start, end=start+size))
        tracks["system"]["mix_returns"].insert(1, dict(start=512, end=513))
        tracks["microphone"]["mix_returns"].insert(2, dict(start=2047, end=2048))
        tracks["system"]["mix_returns"].insert(4, dict(start=2432, end=2433))
        line = ("After shared one-packet gaps with matching graph timestamps, both inputs covered the "
                "next three packet lengths in 1 of 4 cases. Further loss in 2. Insufficient recording time in 1.\n")
        self.assertEqual(verify_recovery(text+line, tracks, 3711), dict(complete=1, interrupted=2, truncated=1))
        for bad in ("", line*2, line.replace("1 of 4", "2 of 4"), line.replace("loss in 2", "loss in 1")):
            with self.assertRaisesRegex(ValueError, "post-gap"):
                verify_recovery(text+bad, tracks, 3711)
        line = line.replace("1 of 4", "2 of 4").replace("time in 1", "time in 0")
        self.assertEqual(verify_recovery(text+line, tracks, 3712)["complete"], 2)
        for gap in tracks["system"]["gaps"]:
            gap["driver_step"] = 0
        self.assertEqual(verify_recovery(text, tracks, 3712)["complete"], 0)

    def test_loss_spacing_uses_both_graph_clocks_and_equal_mix_distances(self):
        from full_hd_dispatch import verify_spacing

        tracks = {}
        text = ""
        for name in ("system", "microphone"):
            text += f"{name} gap trace: 5 intervals, 0 omitted\n"
            tracks[name] = dict(gaps=[])
            for start in (0, 9600, 19200, 28800, 48000):
                text += f"{name} gap cycles: {start+500} to {start+756}, missing 128 input frames\n"
                tracks[name]["gaps"].append(dict(start=start, prior_frames=128, frames=128, driver_step=256,
                                                 shared_frames=128))
        line = ("Longest regular sequence of shared one-packet losses: 4 losses of 128 frames, "
                "9600 frames apart (200000 us) on both mix and graph clocks.\n")
        self.assertEqual(verify_spacing(text+line, tracks), dict(events=4, width=128, spacing=9600))
        for bad in ("", line*2, line.replace("9600", "4800"), line.replace("4 losses", "5 losses")):
            with self.assertRaisesRegex(ValueError, "loss spacing"):
                verify_spacing(text+bad, tracks)
        for copies in (1, 2):
            drifted = text.replace("10100 to 10356", "10101 to 10357", copies)
            self.assertIsNone(verify_spacing(drifted, tracks))
        tracks["system"]["gaps"][1]["shared_frames"] = 127
        self.assertIsNone(verify_spacing(text, tracks))

    def test_packet_clocks_require_raw_driver_and_mix_agreement(self):
        from full_hd_dispatch import verify_packet_clocks
        text = ""
        tracks = {}
        for name in ("system", "microphone"):
            text += f"{name} gap trace: 5 intervals, 0 omitted\n"
            gaps = []
            for i in range(5):
                start = 512*i + int(i == 1 and name == "microphone")
                text += f"{name} gap cycles: {start} to {start+256}, missing 128 input frames\n"
                gaps.append(dict(start=512*i, frames=128, prior_frames=128, shared_frames=128, driver_step=256))
            tracks[name] = dict(gaps=gaps)
        gaps[2]["driver_step"] = None
        gaps[3]["shared_frames"] = 127
        gaps[4]["start"] += 1
        line = "Graph timestamps matched for 128 shared frames, differed for 128 and could not be verified for 128.\n"
        self.assertEqual(verify_packet_clocks(text+line, tracks), dict(matched=128, different=128, unverified=128))
        for bad in ("", line*2, line.replace("for 128 shared", "for 256 shared")):
            with self.assertRaisesRegex(ValueError, "wrong shared"):
                verify_packet_clocks(text+bad, tracks)
        gaps[1]["start"] = 0
        with self.assertRaisesRegex(ValueError, "duplicate"):
            verify_packet_clocks(text+line, tracks)

    def test_disjoint_timing_groups_ignore_partial_and_shifted_losses(self):
        from full_hd_dispatch import shared_packet_lines

        def track(values):
            return dict(gaps=[dict(start=i*128, prior_frames=128, frames=128, shared_frames=128,
                                   dispatch=dict(waited_period=v)) for i, v in enumerate(values)])

        data = dict(system=track([True, True, False, None, True, False]),
                    microphone=track([True, False, False, False, True, False]))
        peer = data["microphone"]["gaps"]
        peer[4]["shared_frames"] -= 1
        peer[5]["start"] += 1
        self.assertEqual(shared_packet_lines(data), [
            "Both inputs lost one full packet at the same mix position for 512 shared frames in total. "
            "Capture runnable wait reached one packet period on both traces for 128 frames, "
            "on one for 128, on neither for 128. Incomplete timing for 128 frames."])
        peer.append(peer[0])
        with self.assertRaisesRegex(ValueError, "duplicate"):
            shared_packet_lines(data)
        peer.clear()
        self.assertEqual(shared_packet_lines(data), [])


class LongWaitReport(unittest.TestCase):
    def test_ready_wait_beside_other_callbacks(self):
        from full_hd_dispatch import ready_lines

        def gap(wait=2_666_667, final=0, count=1, interrupted=0, waited=False):
            other = dict(interrupted=interrupted, ready=dict(count=count, wait_ns=wait))
            return dict(prior_frames=128, shared_frames=1, dispatch=dict(
                poll_ns=dict(wait=final), waited_period=waited,
                earlier=dict(other=other, callback=dict(count=1))))

        gaps = [gap(final=2_666_666, waited=True), gap(), gap(2_666_666), gap(None),
                gap(count=2), gap(interrupted=1), gap(final=2_666_667), gap(waited=None), gap(final=None)]
        losses = [dict(gap=i, frames=i+2) for i in range(len(gaps))]
        losses.extend([dict(gap=0, frames=1), dict(frames=100)])
        tracks = dict(system=dict(gaps=[], losses=[]), microphone=dict(gaps=gaps, losses=losses))
        a, b = ready_lines(tracks)
        self.assertIn("for 7 single-input missing frames", a)
        self.assertIn("period for 4 of them, including 2", a)
        self.assertIn("for 3 shared missing frames", b)
        self.assertIn("period for 2 of them, including 1", b)
        gaps[1]["shared_frames"] = 4
        with self.assertRaises(ValueError):
            ready_lines(tracks)

    def test_only_long_waits_with_unique_loss_and_measured_phases(self):
        from full_hd_dispatch import verify_long_waits

        def gap(phases, shared, waited=True):
            return dict(prior_frames=128, shared_frames=shared,
                        dispatch=dict(poll_ns=phases, waited_period=waited))

        after = dict(wait=2_666_667, after=1, first_to_input=2_666_664, input_to_dequeue=1)
        gaps = [gap(after, 5), gap(dict(after, input_to_dequeue=2), 0),
                gap(dict(wait=2_666_666, after=1, callback_to_dequeue=0), 0),
                gap(None, 4), gap(after, 3, False), gap(after, 3, None)]
        losses = [dict(gap=i, frames=n) for i, n in enumerate((8, 1, 2, 4, 3, 3))]
        losses.extend([dict(gap=0, frames=1), dict(frames=100)])
        tracks = dict(system=dict(gaps=gaps, losses=losses), microphone=dict(gaps=[], losses=[]))
        tail = " measured frames the final event wait lasted at least one packet period and dequeue followed in less than one period."
        a = "System audio long runnable wait covered 7 single-input missing frames. For 4 of 7"+tail
        b = "System audio long runnable wait covered 9 shared missing frames. For 5 of 5"+tail
        text = a+"\n"+b
        verify_long_waits(text, tracks)
        for wrong in (a, b, text.replace("4 of 7", "5 of 7"), text.replace("5 of 5", "5 of 9"),
                      text+"\n"+b, b+"\n"+a):
            with self.assertRaises(ValueError):
                verify_long_waits(wrong, tracks)
        gaps[0]["shared_frames"] = 10
        with self.assertRaisesRegex(ValueError, "outside mixer"):
            verify_long_waits(text, tracks)

    def test_unmeasured_final_wait_does_not_claim_quick_dequeue(self):
        from full_hd_dispatch import verify_long_waits
        g = dict(prior_frames=512, shared_frames=0, dispatch=dict(waited_period=True, poll_ns=None))
        tracks = dict(system=dict(gaps=[], losses=[]), microphone=dict(gaps=[g], losses=[dict(gap=0, frames=8)]))
        verify_long_waits("", tracks)


class ShortWaitReport(unittest.TestCase):
    def test_intervening_period_uses_each_packet_and_includes_measured_zero(self):
        from full_hd_dispatch import verify_short_waits

        def gap(prior, ns, shared):
            parts = None if ns is None else dict(intervening=ns)
            return dict(prior_frames=prior, shared_frames=shared,
                        dispatch=dict(waited_period=False, poll_ns=parts))

        tracks = dict(microphone=dict(gaps=[], losses=[]), system=dict(
            gaps=[gap(128, 2666666, 2), gap(128, 2666667, 1), gap(480, 10000000, 0),
                  gap(256, 0, 0), gap(128, None, 1)],
            losses=[dict(gap=i, frames=3) for i in range(5)]))
        text = ("System audio intervening polls measured for 9 of 11 single-input missing frames with "
                "short runnable wait. Combined poll time reached one packet period in 5 of them.\n"
                "System audio intervening polls measured for 3 of 4 shared missing frames with "
                "short runnable wait. Combined poll time reached one packet period in 1 of them.")
        verify_short_waits(text, tracks)
        for wrong in ("", text.replace("9 of", "6 of"), text.replace("5 of them", "6 of them")):
            with self.assertRaises(ValueError):
                verify_short_waits(wrong, tracks)

    def test_partial_and_shared_coverage_and_unavailable_cpu(self):
        from full_hd_dispatch import verify_short_waits

        def gap(short, wall, cpu, shared, after=0, cost=None):
            return dict(prior_frames=128, shared_frames=shared, dispatch=dict(
                waited_period=None if short is None else not short,
                poll_ns=None if wall is None else dict(wait=wall, after=after),
                phase_cpu_ns=dict(wait=cpu, after=cost)))

        tracks = dict(system=dict(gaps=[], losses=[]), microphone=dict(
            gaps=[gap(True, 10, None, 0, 2666667), gap(True, 10, 0, 3, 3565304, 3565109),
                  gap(True, None, None, 2),
                  gap(False, 50, 3, 0), gap(None, 60, 2, 0)],
            losses=[dict(gap=0, frames=2), dict(gap=0, frames=3), dict(gap=1, frames=6),
                    dict(gap=2, frames=6), dict(gap=3, frames=20), dict(gap=4, frames=1),
                    dict(status="ambiguous", frames=3)]))
        text = ("Microphone time from event wait return to first audio callback reached one packet period "
                "for 8 of 8 single-input missing frames with short runnable wait. Thread CPU reached one "
                "period for 3 of 3 measured in that subset.\n"
                "Microphone time from event wait return to first audio callback reached one packet period "
                "for 3 of 3 shared missing frames with short runnable wait. Thread CPU reached one "
                "period for 3 of 3 measured in that subset.\n"
                "Microphone final event wait measured for 8 of 12 single-input missing frames with "
                "short runnable wait. Longest at gap 0 lasted 10 ns, thread CPU unavailable.\n"
                "Microphone final event wait measured for 3 of 5 shared missing frames with "
                "short runnable wait. Longest at gap 1 lasted 10 ns, thread CPU 0 ns.")
        verify_short_waits(text, tracks)
        for wrong in ("", text.replace("gap 0", "gap 1"), text.replace("unavailable", "0 ns"),
                      text.replace("8 of 12", "8 of 15"), text.replace("3 of 3 measured", "3 of 8 measured"),
                      text + "\n" + text):
            with self.assertRaises(ValueError):
                verify_short_waits(wrong, tracks)
        tracks["microphone"]["gaps"][0]["dispatch"]["poll_ns"]["after"] = 2666666
        tracks["microphone"]["gaps"][1]["dispatch"]["phase_cpu_ns"]["after"] = 0
        with self.assertRaisesRegex(ValueError, "post-wait CPU"):
            verify_short_waits(text, tracks)
        verify_short_waits(text.replace("8 of 8", "3 of 8").replace("3 of 3 measured", "0 of 3 measured"), tracks)

    def test_peer_wait_is_counted_only_with_unique_mixed_positions_and_short_final_wait(self):
        from full_hd_dispatch import verify_short_waits

        def gap(earlier, final=2966, route="peer_pcm", count=1):
            cb = dict(count=1, routes=[route], wait_ns=earlier)
            return dict(prior_frames=128, shared_frames=0, dispatch=dict(
                waited_period=False, intervening=count, earlier=dict(callback=cb),
                poll_ns=dict(wait=final, after=0), phase_cpu_ns=dict(wait=None, after=None)))

        gaps = [gap(5260901), gap(2666666, 0), gap(2666667, 2666667),
                gap(5260901, route="no_buffer+peer_pcm"), gap(5260901, count=2), gap(5260901)]
        losses = [dict(gap=i, frames=n) for i, n in enumerate([3, 1, 2, 2, 2])]
        tracks = dict(microphone=dict(gaps=[], losses=[]), system=dict(gaps=gaps, losses=losses))
        text = ("System audio time from event wait return to first audio callback reached one packet "
                "period for 0 of 10 single-input missing frames with short runnable wait. Thread CPU "
                "reached one period for 0 of 0 measured in that subset.\n"
                "System audio final event wait measured for 10 of 10 single-input missing frames with "
                "short runnable wait. Longest at gap 2 lasted 2666667 ns, thread CPU unavailable.\n")
        line = ("System audio had one intervening poll with PCM only on the other input for 4 single-input "
                "missing frames with short runnable and final event waits. The earlier event wait "
                "reached one packet period for 3 of them.")
        verify_short_waits(text + line, tracks)
        for wrong in ("", line.replace("4 single", "6 single"), line.replace("3 of", "4 of"), line+"\n"+line):
            with self.assertRaisesRegex(ValueError, "peer-only"):
                verify_short_waits(text + wrong, tracks)
