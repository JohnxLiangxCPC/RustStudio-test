"""Clock decisions are paired by delivery order, independent of PCM coverage."""
from collections import Counter
import unittest

from clock_rejections import annotate, correlate, gap_admission, packet_rejections, rejected, repeat_count


class RejectionTests(unittest.TestCase):
    sizes = dict(packets=9, rejected_frames=256, min_frames=128, max_frames=128)
    text = """system: 400/500 aligned frames, rejected 2, latest rate unavailable
system clock rejections: 2 retained, 0 omitted, 0 omitted frames
system clock rejection: packet 3 starts -64 for 128 frames, cycle 48000, steps start 0 cycle 0, reasons none, empty none
system clock rejection: packet 4 starts 192 for 128 frames, cycle 48256, steps start 256 cycle 256, reasons empty_sized, empty 1 chunks 128 frames at -128
system gap trace: 1 intervals, 0 omitted
system gap cycles: 48000 to 48256, missing 128 input frames
system gap native: 0 packet 4 driver 256, available 1 to 1"""
    track = dict(gaps=[dict(start=64, frames=128, prior_frames=128)],
                 losses=[dict(start=64, frames=100), dict(start=180, frames=16)])

    def test_rejection_at_length_change_needs_same_raw_cycle_even_without_profiler(self):
        changes = """system size changes: 1 retained, 0 omitted
system size change: packet 4 starts 192, 256 to 128 frames, offset 0, cycle 48256, wait 453 ns
system size clock: packet 4 rejected, marked false, corrected offset 0"""
        sizes = dict(self.sizes, max_frames=256, rejected_frames=128)
        original = """system: test, rejected 1, latest rate unavailable
system clock rejections: 1 retained, 0 omitted, 0 omitted frames
system clock rejection: packet 4 starts 192 for 128 frames, cycle 48256, steps start 256 cycle 256, reasons none, empty none"""
        rows, _ = rejected(original+"\n"+changes, "system", sizes)
        self.assertEqual(rows[4][1], 48256)
        from probe_packets import transitions
        event, = transitions(changes, "system", rejections=rows)["events"]
        self.assertNotIn("cycle", event)
        self.assertNotIn("start", event)
        self.assertEqual(event["wait_ns"], 453)
        for before, after in (("48256", "48257"), ("192", "191"), ("to 128", "to 256"),
                              ("offset 0, cycle", "offset 1, cycle"), ("rejected", "reset")):
            with self.subTest(before=before), self.assertRaisesRegex(ValueError, "length trace"):
                rejected(original+"\n"+changes.replace(before, after), "system", sizes)

    decisions = """
system input: 9 packets, forward gaps 1, largest 128
system missing frames: expired 0, holes 128, underrun 4
system late after underrun: 4 frames, behind cursor 1..=480 4, 481..=2400 0, 2401..=9600 0
system gap buffer: 0 prior 128 frames held 1 ns, next dequeue 5 ns after return
system gap handoff: 0 prior producer 2 ns consumer 1 ns, next held 3 ns producer 1 ns consumer 2 ns
system gap late: 0 packet 4 prior rejected [0, 0, 0], next rejected [0, 0, 0], dispatch interval 7 ns
system gap following: 0 packet 5 accepted [4, 0, 0]"""

    def test_rejected_return_and_late_successor_preserve_independent_evidence(self):
        def read(data):
            return annotate(self.text+data, "system", self.sizes, self.track, None, None, None)

        row, = read(self.decisions)["gap_packets"]
        self.assertEqual(row["packet"], 4)
        self.assertEqual(row["prior"], row["returning"])
        self.assertEqual(row["returning"], dict(accepted=False, late_frames=None, rejection="matched"))
        self.assertEqual(row["following"], dict(accepted=True, late_frames=4, rejection="absent"))
        for old, new in (("prior rejected", "prior accepted"), ("next rejected", "next accepted"),
                         ("accepted [4", "rejected [0"), ("accepted [4", "accepted [5"),
                         ("interval 7", "interval 6"), ("following: 0", "following: 1")):
            with self.subTest(change=new), self.assertRaises(ValueError):
                read(self.decisions.replace(old, new))

    def test_omissions_bound_unique_refusals_and_available_slots(self):
        data = self.text + self.decisions
        def verify(text, n):
            return gap_admission(text, "system", self.sizes, 1, {2: None}, n)

        for omitted in (2, 5):
            row, = verify(data, omitted)
            self.assertEqual(row["returning"]["rejection"], "unknown")
            self.assertFalse(row["returning"]["accepted"])
            self.assertEqual(row["following"]["rejection"], "unknown")
        for n in (1, 6):
            with self.assertRaisesRegex(ValueError, "omitted rejections"):
                verify(data, n)

    def test_final_return_has_no_assumed_successor(self):
        data = (self.text+self.decisions).replace("9 packets", "5 packets").replace(
            "packet 5 accepted [4, 0, 0]", "unavailable")
        report = annotate(data, "system", dict(self.sizes, packets=5), self.track, None, None, None)
        self.assertNotIn("following", report["gap_packets"][0])
        with self.assertRaisesRegex(ValueError, "input length"):
            annotate(data, "system", self.sizes, self.track, None, None, None)

    def test_duplicate_tick_and_empty_span_do_not_imply_lost_packet(self):
        report = annotate(self.text, "system", self.sizes, self.track, Counter({48000: 3}), 47900, 49000)
        a, b = report["rows"]
        self.assertEqual((a["observations"], a["cycle_step"], a["mix_overlap"]), (3, 0, 0))
        self.assertEqual(a["neighbors"], [dict(gap=0, role="prior")])
        self.assertEqual(b["neighbors"], [dict(gap=0, role="returning")])
        self.assertEqual((b["observations"], b["mix_overlap"], b["empty"]["mix_overlap"]), (0, 4, 112))
        self.assertNotIn("cycle", a)
        self.assertNotIn("cycle", b)

    def test_boundaries_and_other_track_are_independent(self):
        text = self.text + """
microphone: 500/500 aligned frames, rejected 0, latest rate unavailable
microphone clock rejections: 0 retained, 0 omitted, 0 omitted frames
microphone gap trace: 0 intervals, 0 omitted"""
        sizes = dict(system=self.sizes, microphone=self.sizes | dict(rejected_frames=0))
        tracks = dict(system=self.track, microphone=dict(gaps=[], losses=[]))
        records = [dict(type="clock", nsec=n) for n in (10**9, 1005333333, 1005333333)]
        result = correlate(text, sizes, tracks, records, 10**9, 2*10**9)
        self.assertEqual([row["observations"] for row in result["system"]["rows"]], [None, 2])
        self.assertEqual(result["microphone"]["rows"], [])

    def test_no_profiler_preserves_both_inputs_without_inventing_clock_counts(self):
        text = self.text + """
microphone: 128/256 aligned frames, rejected 1, latest rate unavailable
microphone clock rejections: 1 retained, 0 omitted, 0 omitted frames
microphone clock rejection: packet 5 starts 192 for 128 frames, cycle 48256, steps start 0 cycle 0, reasons none, empty none
microphone gap trace: 1 intervals, 0 omitted
microphone gap cycles: 48000 to 48256, missing 128 input frames
microphone gap native: 0 packet 4 driver 256, available 1 to 1
microphone rejected repeated starts immediately after one-packet gaps: 1
microphone rejected repeat positions: 0 equal, 128 different, 0 unavailable
microphone rejected repeat windows: 128 open, 0 occupied, 0 unavailable, 1 intact pairs"""
        sizes = dict(system=self.sizes, microphone=self.sizes | dict(rejected_frames=128))
        tracks = dict(system=self.track, microphone=dict(gaps=self.track["gaps"], losses=[]))
        result = packet_rejections(text, sizes, tracks)
        a, b = result["system"]["rows"]
        c, = result["microphone"]["rows"]
        self.assertEqual([row["observations"] for row in (a, b, c)], [None]*3)
        self.assertEqual([row["mix_overlap"] for row in (a, b, c)], [0, 4, 0])
        self.assertEqual(c["neighbors"], [dict(gap=0, role="following")])
        self.assertNotIn("cycle", c)
        repeats = result["microphone"]["repeated_returns"]
        self.assertEqual((repeats["located"], repeats["windows"]["intact"]), (1, 1))
        for bad in ("128 open, 1 occupied", "127 open, 0 occupied"):
            with self.assertRaises(ValueError):
                packet_rejections(text.replace("128 open, 0 occupied", bad), sizes, tracks)

    def test_malformed_counts_steps_or_gap_links_fail_closed(self):
        for old, new in [("rejected 2", "rejected 1"), ("packet 4 starts", "packet 3 starts"),
                         ("packet 4 starts", "packet 9 starts"), ("192", "193"),
                         ("128 frames, cycle", "127 frames, cycle"), ("256 cycle 256", "256 cycle 0"),
                         ("48000 to", "48001 to"), ("steps start 0 cycle 0", "steps unavailable"),
                         ("empty_sized", "none"), ("2 retained", "1 retained"), ("0 omitted frames", "1 omitted frames")]:
            with self.subTest(change=new), self.assertRaises(ValueError):
                annotate(self.text.replace(old, new), "system", self.sizes, self.track, Counter(), 1, 50000)
        with self.assertRaises(ValueError):
            rejected(self.text, "system", self.sizes | dict(rejected_frames=128))

    def test_rejected_successor_reconstructs_both_return_coordinates(self):
        # Packet 4 starts at 192 on tick 48256. Packet 5 is not classified
        # as a repeated start. Its own offsets still have to recover packet 4.
        text = """system: test, rejected 1, latest rate unavailable
system clock rejections: 1 retained, 0 omitted, 0 omitted frames
system clock rejection: packet 5 starts 320 for 128 frames, cycle 48255, steps start 128 cycle -1, reasons none, empty none
system gap trace: 1 intervals, 0 omitted
system gap cycles: 48000 to 48256, missing 128 input frames
system gap native: 0 packet 4 driver 256, available 1 to 1"""

        def read(sample):
            return annotate(sample, "system", self.sizes | dict(rejected_frames=128),
                            self.track, None, None, None)

        row, = read(text)["rows"]
        self.assertEqual(row["neighbors"], [dict(gap=0, role="following")])
        for old, new in (("cycle -1", "cycle 0"), ("48255", "48254"), ("320", "321"),
                         ("start 128", "start 127")):
            with self.subTest(old=old), self.assertRaisesRegex(ValueError, "successor"):
                read(text.replace(old, new))

    def test_live_repeats_use_adjacent_packet_indices_even_when_cycles_advance(self):
        text = """microphone: 128/256 aligned frames, rejected 1, latest rate unavailable
microphone clock rejections: 1 retained, 0 omitted, 0 omitted frames
microphone clock rejection: packet 7089 starts 905019 for 128 frames, cycle 48512, steps start 0 cycle 256, reasons none, empty none
microphone gap trace: 1 intervals, 0 omitted
microphone gap cycles: 48000 to 48256, missing 128 input frames
microphone gap native: 0 packet 7088 driver 256, available 1 to 1
microphone rejected repeated starts immediately after one-packet gaps: 1"""
        sizes = self.sizes | dict(packets=7090, rejected_frames=128)
        track = dict(gaps=[dict(start=904891, frames=128, prior_frames=128)], losses=[])
        def read(data, sizes=sizes):
            return annotate(data, "microphone", sizes, track, Counter(), 1, 50000)

        self.assertEqual(read(text)["repeated_returns"], dict(reported=1, located=1, upper=1))
        with self.assertRaisesRegex(ValueError, "successor"):
            read(text.replace("start 0 cycle 256", "start 0 cycle 255"))
        self.assertEqual(read(text, sizes | dict(max_frames=256))["repeated_returns"],
                         dict(reported=1, located=0, upper=1))
        old, line = text.rsplit("\n", 1)
        pcm = "\nmicrophone rejected repeat positions: 32 equal, 64 different, 32 unavailable"
        self.assertEqual(read(text+pcm)["repeated_returns"]["positions"],
                         dict(equal=32, different=64, unavailable=32))
        window = "\nmicrophone rejected repeat windows: 80 open, 16 occupied, 32 unavailable, 0 intact pairs"
        self.assertEqual(read(text+pcm+window)["repeated_returns"]["windows"],
                         dict(open=80, occupied=16, unavailable=32, intact=0))
        self.assertNotIn("windows", read(text+pcm)["repeated_returns"])
        for bad in (text+window, text+pcm+window*2, text+pcm+window.replace("80", "81"),
                    text+pcm+window.replace("0 intact", "1 intact"), text+pcm+window.replace("16", "-1"),
                    text+pcm+window.replace("open", "missing")):
            with self.assertRaises(ValueError):
                read(bad)
        for bad in (old+pcm, text+pcm+pcm, text+pcm.replace("64", "65"),
                    text+pcm.replace("64", "63"), text+pcm.replace("equal", "identical")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                read(bad)
        self.assertNotIn("repeated_returns", read(old))
        for bad in (text+"\n"+line, text[:-1]+"2", text[:-1]+"0", text+"x",
                    text.replace("905019", "905018"), text.replace("7088", "7087"),
                    text.replace("reasons none", "reasons header"), text.replace("start 0", "start 1")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                read(bad)

    def test_per_packet_snapshots_match_both_global_inventories(self):
        text = """system rejected repeated starts immediately after one-packet gaps: 2
system rejected repeat positions: 128 equal, 96 different, 32 unavailable
system rejected repeat windows: 128 open, 0 occupied, 128 unavailable, 1 intact pairs
system repeat snapshots: 2 retained, 0 omitted
system repeat snapshot: packet 2 for 128 frames, gap 128 open, 0 occupied, 0 passed, 0 expired, 0 pending, return 128 equal, 0 different, 0 passed, 0 expired, 0 holes, 0 pending
system repeat snapshot: packet 6 for 128 frames, gap 0 open, 0 occupied, 128 passed, 0 expired, 0 pending, return 0 equal, 96 different, 32 passed, 0 expired, 0 holes, 0 pending"""
        gaps = [dict(start=p*128, frames=128, prior_frames=128) for p in (1, 5)]
        rows = {p: (dict(start=p*128, frames=128, start_step=0, reasons=[]), 0) for p in (2, 6)}

        def read(log):
            return repeat_count(log, "system", self.sizes, gaps, [1, 5], rows, 0)

        first, second = read(text)["snapshots"]["rows"]
        self.assertTrue(first["intact"])
        self.assertFalse(second["intact"])
        self.assertEqual(second["returned"]["passed"], 32)
        self.assertEqual(second["gap"]["passed"], 128)
        for old, new in (("packet 6", "packet 7"), ("packet 6", "packet 2"), ("2 retained", "1 retained"),
                         ("0 omitted", "1 omitted"), ("96 different, 32 passed", "95 different, 32 passed"),
                         ("128 passed", "127 passed"), ("128 passed, 0 expired", "0 passed, 128 expired"),
                         ("128 equal, 0 different", "127 equal, 1 different"), ("1 intact", "0 intact")):
            with self.subTest(old=old), self.assertRaises(ValueError):
                read(text.replace(old, new))
        with self.assertRaises(ValueError):
            read(text.split("system repeat snapshot: packet 6")[0])
        with self.assertRaises(ValueError):
            read(text[text.index("system repeat snapshots"):])

    def test_prefix_leaves_a_valid_omitted_repeat(self):
        from clock_rejections import repeat_snapshots
        sizes = dict(packets=300, min_frames=128, max_frames=128)
        rows = {3*i+2: 128 for i in range(64)}
        lines = ["system repeat snapshots: 64 retained, 1 omitted"] + [
            f"system repeat snapshot: packet {p} for 128 frames, gap 128 open, 0 occupied, 0 passed, "
            "0 expired, 0 pending, return 0 equal, 128 different, 0 passed, 0 expired, 0 holes, 0 pending"
            for p in rows]
        info = dict(reported=65, positions=dict(equal=0, different=65*128, unavailable=0),
                    windows=dict(open=65*128, occupied=0, unavailable=0, intact=65))
        candidates = rows | {194: 128}
        result = repeat_snapshots(lines, "system", sizes, info, candidates, max(rows), 1)
        self.assertEqual((len(result["rows"]), result["omitted"]), (64, 1))
        with self.assertRaisesRegex(ValueError, "suffix"):
            repeat_snapshots(lines, "system", sizes, info, rows, max(rows), 1)
        info["windows"]["intact"] -= 1
        with self.assertRaises(ValueError):
            repeat_snapshots(lines, "system", sizes, info, candidates, max(rows), 1)

    def test_rejected_prior_and_return_cannot_count_as_a_repeat(self):
        with self.assertRaisesRegex(ValueError, "packet order"):
            annotate(self.text+"\nsystem rejected repeated starts immediately after one-packet gaps: 1",
                     "system", self.sizes, self.track, Counter(), 1, 50000)

    def test_unlocated_repeats_require_an_omitted_rejection_after_the_prefix(self):
        sizes = self.sizes | dict(packets=300)
        gap = dict(start=128, frames=128, prior_frames=128)
        rows = {100: (dict(), 0)}
        text = "system rejected repeated starts immediately after one-packet gaps: 1"
        self.assertEqual(repeat_count(text, "system", sizes, [gap], [200], rows, 1),
                         dict(reported=1, located=0, upper=1))
        details = text + """
system rejected repeat positions: 128 equal, 0 different, 0 unavailable
system rejected repeat windows: 128 open, 0 occupied, 0 unavailable, 1 intact pairs
system repeat snapshots: 1 retained, 0 omitted
system repeat snapshot: packet 201 for 128 frames, gap 128 open, 0 occupied, 0 passed, 0 expired, 0 pending, return 128 equal, 0 different, 0 passed, 0 expired, 0 holes, 0 pending"""
        report = repeat_count(details, "system", sizes, [gap], [200], rows, 1)
        self.assertEqual(report["snapshots"]["rows"][0]["packet"], 201)
        with self.assertRaisesRegex(ValueError, "differs"):
            repeat_count(details.replace("201", "202"), "system", sizes, [gap], [200], rows, 1)
        for packet in (10, 100, 101, 299):
            with self.subTest(packet=packet), self.assertRaisesRegex(ValueError, "packet order"):
                repeat_count(text, "system", sizes, [gap], [packet], rows, 1)
        with self.assertRaisesRegex(ValueError, "packet order"):
            repeat_count(text[:-1]+"2", "system", sizes, [gap]*2, [200, 220], rows, 1)

    def test_omitted_rejections_remain_unlocated(self):
        header = ("system: 0/0 aligned frames, rejected 65, latest rate unavailable\n"
                  "system clock rejections: 64 retained, 1 omitted, 128 omitted frames\n")
        rows = "\n".join(f"system clock rejection: packet {i} starts 0 for 128 frames, cycle 1, "
                         "steps start 0 cycle 0, reasons none, empty none" for i in range(1, 65))
        sizes = self.sizes | dict(packets=66, rejected_frames=65*128)
        entries, summary = rejected(header+rows, "system", sizes)
        self.assertEqual(len(entries), 64)
        self.assertEqual(summary, dict(omitted=1, omitted_frames=128))
        with self.assertRaises(ValueError):
            rejected(header+rows, "system", sizes | dict(packets=65))
