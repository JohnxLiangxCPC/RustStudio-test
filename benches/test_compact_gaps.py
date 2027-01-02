import unittest
from unittest.mock import patch

import compact_gaps as compact
import full_hd_capture as hd


def fixture():
    lines = ["system input: 70 packets, forward gaps 66, widest 256 frames,",
             "system gap trace: 64 intervals, 2 omitted", "system gap positions: 64 from mix start",
             "Private gap tail system: 2 intervals, 0 omitted",
             "Private edge system: 64 65 30000 128 16484 16740 S L N",
             "Private edge system: 65 66 30256 256 16740 17124 L S N",
             "system raw gap runnable wait: below prior duration 65 gaps 8320 frames, "
             "at least prior duration 1 gaps 256 frames, unavailable 0 gaps 0 frames"]
    for i in range(64):
        lines.extend([f"system gap position: {i} starts {i*256} for 128 frames",
                      f"system gap cycles: {100+i*256} to {356+i*256}, missing 128 input frames",
                      f"system gap native: {i} packet {i+1} driver 256,",
                      f"system gap dispatch: {i} elapsed 100 ns, CPU 50 ns, runnable wait 3 ns, timeslices 2",
                      f"system gap buffer: {i} prior 128 frames held 10 ns, next dequeue 1 ns after return",
                      f"system gap handoff: {i} prior producer 0 ns consumer 0 ns, next held 1 ns "
                      "producer 0 ns consumer 0 ns"])
    return "\n".join(lines)


class CompactGaps(unittest.TestCase):
    def test_per_input_mix_capacity_keeps_complete_ranges_only(self):
        from audio_gaps import mix_losses

        def read(n, raw):
            # Each classified run in the first half straddles one observed packet.
            lines = ["system mix losses: unavailable", f"system mix ranges: {n} spans"] if raw else []
            for i in range(n):
                if raw:
                    lines.append(f"system mix range: {4*i} for 3 frames")
                elif i < 256:
                    for j, state in enumerate(("unseen", "observed", "unseen")):
                        lines.append(f"system mix loss: {4*i+j} for 1 frames, {state}")
                else:
                    lines.append(f"system mix loss: {4*i} for 3 frames, unseen")
            if not raw:
                lines.insert(0, f"system mix losses: {len(lines)} spans")
            lines.append("microphone mix losses: 0 spans")
            inputs = dict(system=dict(missing=3*n), microphone=dict(missing=0))
            return mix_losses("\n".join(lines), inputs, 0, 4*n, check_longest=False,
                              allow_unclassified=True)["system"]

        self.assertEqual(len(read(512, True)["spans"]), 512)
        self.assertEqual(len(read(512, False)["spans"]), 1024)
        for raw in (True, False):
            with self.assertRaises(ValueError):
                read(513, raw)

    def test_unavailable_mix_ranges_are_distinct_from_invalid_totals(self):
        sizes = dict.fromkeys(compact.INPUTS, {})
        for total, summary, reason in (
            (None, None, "missing mixer report"),
            (127, dict(ranges=[], shared=1), "length mismatch: 127 frames, expected 128"),
            (128, dict(ranges=[], shared=0), "shared loss mismatch: 0 frames, expected 1"),
            (128, dict(ranges=None, shared=1), "incomplete mixer loss ranges"),
        ):
            with (self.subTest(reason=reason),
                  patch.object(compact, "read_track", return_value=([], {})),
                  patch.object(compact, "mixer_report", return_value=(total, summary)),
                  self.assertRaisesRegex(ValueError, reason)):
                compact.summarize("", sizes, dict(both=1), 128)

    def test_tail_callbacks_match_gap_identity_and_preserve_unknown_input_timing(self):
        def read(extra):
            return compact.read_track(fixture()+"\n"+extra, "system",
                                      dict(packets=70, min_frames=128, max_frames=256))
        lines = ("Private tail callbacks system: 2\n"
                 "Private tail callback system: 64 65 128 -20 10 180 17\n"
                 "Private tail callback system: 65 66 unavailable")
        gaps, summary = read(lines)
        self.assertEqual(summary["tail_callbacks"], dict(measured=1, unavailable=1))
        self.assertIsNone(gaps[65]["callback"])
        self.assertEqual(gaps[64]["callback"], dict(from_cycle_ns=[-10258, 10608], from_reference_ns=[160, 190],
                                                    after_first_ns=180,
                                                    to_dequeue_ns=17, prior_frames=128, period="below"))
        self.assertNotIn("tail_callbacks", read("")[1])
        for bad in (lines+"\n"+lines, lines.split("\n", 1)[1], lines.rsplit("\n", 1)[0],
                    lines.replace("64 65", "64 66"), lines.replace("65 66", "64 66"),
                    lines.replace("128", "127"), lines.replace("-20 10", "11 10"),
                    lines.replace("180 17", f"{2**64-1} 1"), lines.replace("unavailable", "")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                read(bad)

    def test_tail_polls_bind_to_the_local_dequeue_and_event_bucket(self):
        lines = ("Private tail callbacks system: 2 polls\n"
                 "Private tail callback system: 64 65 128 -20 10 180 17 poll 77 2666672 2666869 spa 2 2666667 3\n"
                 "Private tail callback system: 65 66 unavailable")

        def read(extra, event="L"):
            source = fixture().replace("16740 S L N", "16740 S "+event+" N")
            return compact.read_track(source+"\n"+extra, "system", dict(packets=70, min_frames=128, max_frames=256))

        gaps, stats = read(lines)
        self.assertEqual(stats["tail_polls"], dict(measured=1, spa=1))
        self.assertNotIn("return_poll", gaps[65])
        poll = gaps[64]["return_poll"]
        self.assertEqual(poll["until_dequeue_ns"], 2666869)
        self.assertEqual(poll["spa_phases"]["wait"]["wall_ns"], 2666667)
        unknown = lines.replace("2 2666667 3", "unavailable")
        self.assertNotIn("spa_phases", read(unknown, "U")[0][64]["return_poll"])
        for bad in (unknown, lines.replace(" polls", ""), lines.replace("2666869", "2666868"),
                    lines.replace("2 2666667", "3 2666666"), lines.replace("77", str(2**64-1)),
                    lines.replace("2 2666667", "3 2666667"), lines.replace(" spa ", " "),
                    lines.replace("poll 77 2666672 2666869 spa 2 2666667 3", "").rstrip()):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                read(bad)
        with self.assertRaises(ValueError):
            compact.tail_poll(f"0 {2**32} {2**32} spa 0 {2**32} 0", dict(event_class="L"), 128, 0)

    def test_validate_wait_classes_and_boundary(self):
        text = fixture()
        def read(value):
            return compact.read_track(value, "system", dict(packets=70))
        rows, view = read(text)
        self.assertEqual(len(rows), 66)
        self.assertEqual(view["waits"]["reached"], dict(gaps=1, frames=256))
        self.assertEqual(view["waits"]["below"], dict(gaps=1, frames=128))
        for old, new in (("16484 16740", "16485 16740"), ("64 65 30000", "64 64 30000"),
                         ("16740 S", "16740 L"), ("65 66 30256", "66 66 30256"),
                         ("8320 frames", "8321 frames"), ("2 intervals, 0 omitted", "1 intervals, 1 omitted"),
                         ("16740 17124", f"16740 {2**64}")):
            with self.subTest(old=old), self.assertRaises(ValueError):
                read(text.replace(old, new))

    def test_unique_ownership_is_per_input_even_for_shared_mix_positions(self):
        owners = [[0], [64], [64, 65], [], [65], [66]]
        ranges = [dict(system=dict(gaps=g), frames=i) for i, g in enumerate(owners, 1)]
        ranges.append(dict(microphone=dict(gaps=[0]), frames=20))
        rows = [{}]*64 + [dict(wait_class=x) for x in "SLU"]
        self.assertEqual(compact.partition(ranges, "system", rows, 64),
                         dict(detailed=1, below=2, ambiguous=3, unmatched=4, reached=5, unavailable=6))

    def test_repeat_requires_matching_clock_snapshot_and_mixer_positions(self):
        text = """system: 400/500 aligned frames, rejected 1, latest rate unavailable
system clock rejections: 1 retained, 0 omitted, 0 omitted frames
system clock rejection: packet 201 starts 128 for 128 frames, cycle 1200, steps start 0 cycle 100, reasons none, empty none
system rejected repeated starts immediately after one-packet gaps: 1
system rejected positions: 0 consumed, 0 expired, 0 holes, 0 beyond, 128 equal, 0 left differs, 0 right differs, 0 both differ
system repeat alignment: packet 201, gap minus corrected end 0, gap minus cursor 0, marked return false
system repeat channels: packet 201, 0 left only, 0 right only, 0 both differ
system rejected repeat positions: 128 equal, 0 different, 0 unavailable
system rejected repeat windows: 128 open, 0 occupied, 0 unavailable, 1 intact pairs
system repeat snapshots: 1 retained, 0 omitted
system repeat snapshot: packet 201 for 128 frames, gap 128 open, 0 occupied, 0 passed, 0 expired, 0 pending, return 128 equal, 0 different, 0 passed, 0 expired, 0 holes, 0 pending
System audio repeat coverage at packet 201: preceding gap 28 of 128 frames missing, repeated position 2 of 22 frames missing."""
        edges = [dict(packet_index=i, start=-400, frames=256) for i in range(1, 65)]
        edges.append(dict(packet_index=200, start=0, frames=128, after=1100))
        sizes = dict(packets=300, min_frames=128, max_frames=128, rejected_frames=128)
        ranges = [dict(system={}, start=100, frames=30), dict(microphone={}, start=130, frames=10)]

        def read(value, widths=sizes):
            inventory = compact.rejected(value, "system", widths)
            return compact.repeats(value, "system", widths, edges, 64, ranges, 150, inventory)

        summary, events = read(text)
        self.assertEqual(summary, dict(rejected=1, pairs=1, compact=1, prior_missing=28, repeated_missing=2))
        channels = dict(equal=128, left_only=0, right_only=0, both=0, unavailable=0)
        self.assertEqual(events, {201: dict(gap=64, cycle=1200, intact=True, prior=28,
                                           repeated=2, channels=channels, alignment=dict(offset=0, lead=0, marked=False))})
        interval = ("\nsystem first rejected repeat vs buffered audio: 128 identical, 0 different, "
                    "0 unavailable stereo frames\nsystem return to first rejected repeat: dequeue 100 ns, "
                    "mixer delivery 50 ns, graph clock 100 frames, stream ticks 128 frames")
        summary, events = read(text+interval)
        self.assertEqual(summary["first_timing"], events[201]["first_timing"])
        self.assertEqual(summary["first_timing"]["stream_step"], 128)
        dispatch = "\nsystem first repeat dispatch: same dispatch false, queue change -128 frames"
        summary, events = read(text+interval+dispatch)
        self.assertEqual(summary["first_dispatch"], dict(same_dispatch=False, queue_change=-128))
        self.assertEqual(summary["first_dispatch"], events[201]["first_dispatch"])
        for extra in (dispatch, interval+2*dispatch, interval+dispatch.replace("false", "0"),
                      interval+dispatch.replace("-128", str(2**65))):
            with self.assertRaisesRegex(ValueError, "dispatch"):
                read(text+extra)
        with self.assertRaisesRegex(ValueError, "graph clock"):
            read(text+interval.replace("clock 100", "clock 128"))
        self.assertEqual(read(text, sizes | dict(max_frames=256)), (None, None))
        for old, new in (("cycle 100", "cycle 99"), ("2 of 22", "0 of 22"), ("starts 128", "starts 129"),
                         ("alignment: packet 201", "alignment: packet 200"), ("repeat alignment", "other"),
                         ("snapshot: packet 201", "snapshot: packet 200"), ("28 of 128", "29 of 128")):
            with self.subTest(old=old), self.assertRaises(ValueError):
                read(text.replace(old, new))
        with self.assertRaises(ValueError):
            read(text.split("system repeat snapshots")[0])

        with self.assertRaisesRegex(ValueError, "packet order"):
            read(text.split("system rejected repeated starts")[0])

    def test_repeat_alignment_accounts_for_both_consumed_prefixes(self):
        def read(cursor, gap, returned):
            line = ("system repeat alignment: packet 18, gap minus corrected end -1, "
                    f"gap minus cursor {cursor}, marked return true")
            row = dict(packet=18, frames=128, gap=dict(passed=gap), returned=dict(passed=returned))
            return compact.alignments(line, "system", [row])[18]
        for value, gap, returned in (("unread", 0, 0), (960, 0, 0), (-13, 13, 0),
                                     (-128, 128, 0), (-140, 128, 12), (-420, 128, 128)):
            expected = None if value == "unread" else value
            self.assertEqual(read(value, gap, returned), dict(offset=-1, lead=expected, marked=True))
        for args in ((-1, 0, 0), (-130, 128, 1), ("unread", 1, 0), (2**64, 0, 0), ("true", 0, 0)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                read(*args)

    def test_channel_counts_respect_partial_retention_and_nonrepeat_budget(self):
        text = """system rejected positions: 5 consumed, 0 expired, 0 holes, 0 beyond, 153 equal, 30 left differs, 33 right differs, 35 both differ
system repeat channels: packet 2, 30 left only, 33 right only, 35 both differ"""
        returned = dict(equal=25, different=98, passed=5, expired=0, holes=0, pending=0)
        event = dict(packet=2, frames=128, returned=returned)

        def read(value):
            return compact.channel_comparisons(value, "system", dict(rejected_frames=256), [event])

        self.assertEqual(read(text), {2: dict(equal=25, left_only=30, right_only=33, both=35, unavailable=5)})
        for old, new in (("packet 2", "packet 3"), ("35 both differ", "34 both differ"),
                         ("30 left only, 33 right", "31 left only, 32 right"),
                         ("5 consumed, 0 expired", "4 consumed, 1 expired"),
                         ("30 left only", "30 right only"), ("system repeat channels", "other")):
            with self.subTest(old=old), self.assertRaises(ValueError):
                read(text.replace(old, new))
        with self.assertRaises(ValueError):
            read(text+"\n"+text.splitlines()[-1])

    def test_rejection_queue_steps_require_shared_samples_and_complete_history(self):
        line = ("system rejection queues: packet 1, unavailable, 0/0/0/0, 1/2/128/4, "
                "steps start/graph/stream unavailable 0/-1/unavailable")
        second = ("system rejection queues: packet 2, 0/0/0/0, 1/2/128/4, 0/0/0/0, "
                  "steps start/graph/stream 0/-1/unavailable -128/0/0")
        rows = {1: (dict(start_step=0, cycle_step=-1),), 2: (dict(start_step=-128, cycle_step=0),)}

        def read(text):
            return compact.rejection_queues(text, "system", rows)

        self.assertIsNone(read(""))
        first, last = read(line+"\n"+second).values()
        self.assertIsNone(first["prior"])
        self.assertIsNone(first["current"]["stream"])
        self.assertEqual(first["current"], last["prior"])
        self.assertEqual(last["current"], dict(start=-128, graph=0, stream=0, queue_change=-132, residual=-260))
        for bad in (second.replace("128/4", "128/3"), second.replace("0/-1/unavailable", "0/-1/0"),
                    second.replace("-128", "-129"), second.replace("packet 2", "packet 1"),
                    second.replace("0/0/0/0", f"{2**32}/0/0/0"), second.replace("-128/0/0", f"-128/0/{2**64}"),
                    second.replace("-128/0/0", "unavailable"), ""):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                read(line+"\n"+bad)

    def test_repeat_queues_verify_first_stream_step_and_detailed_driver(self):
        text = """system rejection dispatch: packet 2, unavailable
system rejection queues: packet 2, 0/0/0/0, 0/1/128/0, 0/0/0/0, steps start/graph/stream 256/256/128 0/0/0
system gap native: 0 packet 1 driver 128, available 0 to 0,
system gap queue: 0 prior 0/0/0/0, next 0/1/128/0, successor 0/0/0/0
system post-gap packet: 0 packet 1 clock accepted, successor clock rejected, unavailable"""
        inventory = ({2: (dict(start_step=0, cycle_step=0),)}, dict(omitted=0))

        def read(value, detailed=1):
            event = dict(gap=0, first_timing=dict(stream_step=0))
            compact.rejection_dispatch(value, "system", inventory, [dict(packet_index=1, before=500, after=756)],
                                       detailed, {2: event}, dict(min_frames=128, max_frames=128))
            return event["clocks"]

        result = read(text)
        self.assertEqual(result["prior"]["residual"], 128)
        self.assertEqual(result["current"]["residual"], -128)
        self.assertEqual(result, read(text.split("system gap native")[0], 0))
        for a, b in (("0/0/0\nsystem gap native", "0/0/128\nsystem gap native"),
                     ("driver 128", "driver unknown"), ("next 0/1", "next 0/2"),
                     ("256/256", "128/256"), ("256/256", "256/257")):
            with self.subTest(a=a), self.assertRaises(ValueError):
                read(text.replace(a, b))

    def test_first_dispatch_must_match_both_independent_traces(self):
        text = """system rejection dispatch: packet 2, unavailable
system rejection transfers ns: packet 2, prior unavailable, current dequeue 20 delivery 1 hold 3 producer 17 consumer 12 same dispatch true callback unavailable wait unavailable
system rejection queues: packet 2, 0/0/0/0, 0/1/128/0, 0/0/0/0, steps start/graph/stream 256/256/128 0/0/0"""
        inventory = ({2: (dict(start_step=0, cycle_step=0),)}, dict(omitted=0))

        def check(value, same=True, change=-128):
            event = dict(gap=0, first_dispatch=dict(same_dispatch=same, queue_change=change))
            compact.rejection_dispatch(value, "system", inventory, [dict(packet_index=1, before=500, after=756)],
                                       0, {2: event}, dict(min_frames=128, max_frames=128))

        check(text)
        for value, same, change in ((text, False, -128), (text, True, 128),
                                    (text.split("system rejection queues")[0], True, -128)):
            with self.assertRaisesRegex(ValueError, "dispatch disagrees"):
                check(value, same, change)

    def test_transfer_pairs_keep_measured_zero_and_require_delivery_identity(self):
        sample = "dequeue 100 delivery 151 hold 5 producer 35 consumer 11 same dispatch false callback 37 wait 0"
        batch = ("dequeue 20 delivery 1 hold 3 producer 17 consumer 12 same dispatch true "
                 "callback unavailable wait unavailable")
        prefix = "system rejection transfers ns: packet "
        text = f"{prefix}2, prior {sample}, current {batch}\n{prefix}3, prior {batch}, current unavailable"

        def read(value):
            return compact.rejection_transfers(value, "system", {2: (), 3: ()})

        self.assertIsNone(read(""))
        pair = read(text)
        self.assertEqual(pair[2]["prior"]["wait_ns"], 0)
        self.assertEqual(pair[2]["current"], pair[3]["prior"])
        self.assertTrue(pair[3]["prior"]["same_dispatch"])
        self.assertIsNone(pair[2]["current"]["callback_to_dequeue_ns"])
        self.assertIsNone(pair[3]["current"])
        self.assertEqual(pair[2]["steps"], dict(callback_ns=None, dequeue_ns=20, dispatch_ns=0, delivery_ns=1))
        self.assertIsNone(pair[3]["steps"])
        for old, new in (("packet 2", "packet 1"), ("delivery 1 hold", "delivery 2 hold"),
                         ("true", "false"), ("callback unavailable", "callback 0"),
                         ("wait unavailable", "wait 0"), ("producer 35", "producer 34"),
                         ("wait 0", f"wait {2**64}"), ("callback 37", "callback 101")):
            with self.assertRaises(ValueError):
                read(text.replace(old, new, 1))
        with self.assertRaises(ValueError):
            read(text.splitlines()[0])
        with self.assertRaises(ValueError):
            read(text.replace("3, prior "+batch, "3, prior unavailable"))

    def test_callback_spacing_requires_both_packet_measurements(self):
        row = ("system rejection transfers ns: packet 2, prior dequeue 100 delivery 151 hold 5 producer 35 "
               "consumer 11 same dispatch false callback 37 wait 0, current dequeue 80 delivery 71 "
               "hold 3 producer 17 consumer 22 same dispatch false callback 15 wait 0")

        def read(text):
            return compact.rejection_transfers(text, "system", {2: ()})[2]["steps"]

        self.assertEqual(read(row), dict(callback_ns=102, dequeue_ns=80, dispatch_ns=60, delivery_ns=71))
        self.assertEqual(read(row.replace("callback 15", "callback 0"))["callback_ns"], 117)
        for n in (37, 15):
            steps = read(row.replace(f"callback {n}", "callback unavailable"))
            self.assertIsNone(steps["callback_ns"])
            self.assertEqual(steps["dispatch_ns"], 60)
        with self.assertRaises(ValueError):
            read(row.replace("callback 15", "callback 41"))

    def test_rejection_dispatch_independently_matches_post_gap_measurement(self):
        text = """system rejection dispatch: packet 2, elapsed 70 ns, CPU 0 ns, runnable wait 0 ns, timeslices 0
system rejection dispatch: packet 3, unavailable
system rejection dispatch: packet 8, elapsed 3000000 ns, CPU 2 ns, runnable wait 2666667 ns, timeslices 1
system post-gap packet: 0 packet 1 clock accepted, successor clock rejected, prior producer 5 ns, next return 70 ns, next dispatch 78 ns, elapsed 70 ns, CPU 0 ns, runnable wait 0 ns, timeslices 0"""
        inventory = ({2: (), 3: (), 8: ()}, dict(omitted=0))
        edges = [dict(packet_index=1), dict(packet_index=7)]
        events = {2: dict(gap=0), 8: dict(gap=1)}

        def read(value):
            return compact.rejection_dispatch(value, "system", inventory, edges, 1, events,
                                              dict(min_frames=128, max_frames=128))

        self.assertEqual(read(text), dict(reached=1, below=1, unavailable=1, omitted=0, variable=0))
        self.assertEqual(events[2]["dispatch"], dict(wait="below", elapsed_ns=70, wait_ns=0))
        self.assertEqual(events[8]["dispatch"]["wait"], "reached")
        for old, new in (("packet 2,", "packet 3,"), ("elapsed 70", "elapsed 71"),
                         ("packet 3, unavailable", "packet 3, missing"), ("clock rejected", "clock accepted"),
                         ("next dispatch 78", "next dispatch 69"), ("2666667", str(2**64)),
                         ("elapsed 3000000", "elapsed 0"), ("packet 8,", "packet 7,")):
            with self.subTest(old=old), self.assertRaises(ValueError):
                read(text.replace(old, new, 1))
        with self.assertRaises(ValueError):
            read(text.split("\nsystem rejection dispatch: packet 8")[0])

    def test_first_repeat_transfer_requires_independent_intervals(self):
        text = ("system rejection dispatch: packet 2, unavailable\n"
                "system rejection transfers ns: packet 2, prior unavailable, current "
                "dequeue 100 delivery 50 hold 5 producer 35 consumer 11 same dispatch false "
                "callback 37 wait unavailable")
        event = dict(gap=0, first_timing=dict(dequeue_ns=100, delivery_ns=50))

        def read(data):
            compact.rejection_dispatch(data, "system", ({2: ()}, dict(omitted=0)), [dict(packet_index=1)],
                                       0, {2: event}, dict(min_frames=128, max_frames=128))

        read(text)
        for wrong in (text.replace("100", "99"), text.replace("50", "51"),
                      text.split("dequeue")[0]+"unavailable"):
            with self.assertRaisesRegex(ValueError, "intervals disagree"):
                read(wrong)

    def test_distinct_rejected_positions_are_not_per_pair_totals(self):
        rows = [dict(start=x, frames=128) for x in (-64, 0, 0, 64)]
        misses = [dict(start=40, end=140), dict(start=181, end=200)]
        self.assertEqual(compact.packet_union(rows, misses), dict(positions=192, missing=111))
        with self.assertRaises(ValueError):
            compact.packet_union(rows*17, misses)

    def test_private_compact_review_cannot_satisfy_packet_clock_checks(self):
        opts = dict(compact_gap_tail=True, player_frames=128)
        for bad in (dict(packet_clocks_only=True), dict(trace_cycles=True), dict(capture_slice="native"),
                    dict(player_frames=None), dict(no_gap_trace=True), dict(temporary_player=128)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                hd.trial(None, None, None, None, {}, **(opts | bad))
        report = dict(input_sizes={}, capture={})
        with (patch.object(compact, "summarize", return_value=({}, {}, [])), patch.object(hd, "verify_files"),
              patch.object(hd, "capture_schedule")):
            hd.finish_ordinary(report, None, (0, 1), packet_text="", compact=True)
        self.assertEqual(report["stage"], "compact coverage")
        self.assertNotIn("packet_clocks", report)
        self.assertFalse(report["profiler"])
