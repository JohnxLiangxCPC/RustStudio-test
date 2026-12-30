"""Synthetic raw packet summaries, independent of mixer loss attribution."""
import unittest

from audio_probe_report import device_row


def report():
    text = """system: 48000/48000 aligned frames, missing 0, peak 0.25, discontinuities 0, resyncs 0, rejected 0, latest rate unavailable, missing runs 0, longest 0 frames
system input: 100 packets, forward gaps 70, widest 512 frames, overlaps 1, repeated timestamps 0, backwards 0
system missing frames: expired 0, holes 0, underrun 0
system raw gap runnable wait: below prior duration 1 gaps 128 frames, at least prior duration 67 gaps 8576 frames, unavailable 2 gaps 1024 frames
"""
    for kind, short, long, unknown in (("contiguous", 28, 0, 0), ("gap", 1, 67, 2), ("other", 0, 0, 1)):
        text += (f"system ready pairs: {kind} total {short+long+unknown}, measured 0, with positive results 0, "
                 "polls 0, max result 0, elapsed 0 ns, CPU 0 ns, peak pair 0 ns\n"
                 f"system pair runnable wait: {kind} below prior duration {short}, "
                 f"at least prior duration {long}, unavailable {unknown}\n")
    return text


def timing(text):
    return device_row(text, "system", 48000, recovery=False)[-1]


class ProbeRunnable(unittest.TestCase):
    def test_raw_counts_survive_the_detail_limit_without_inventing_mixer_loss(self):
        row = timing(report())
        self.assertEqual(row["runnable_waits"]["packets"], 100)
        self.assertEqual(row["runnable_waits"]["gap"], dict(below=1, reached=67, unavailable=2))
        self.assertEqual(row["runnable_waits"]["contiguous"]["below"], 28)
        self.assertEqual(row["runnable_waits"]["other"]["unavailable"], 1)

    def test_legacy_and_incomplete_reports_are_distinct(self):
        text = report()
        legacy = "\n".join(line for line in text.splitlines() if " pair runnable wait:" not in line)
        self.assertNotIn("runnable_waits", timing(legacy))
        for bad in (text.replace("system pair runnable", "microphone pair runnable"),
                    text.replace("70, widest", "69, widest"), text.replace("100 packets", "99 packets"),
                    text.replace("67 gaps", "66 gaps"), text.replace("contiguous below", "gap below")):
            with self.assertRaises(ValueError):
                timing(bad)

    def test_gap_summary_preserves_whole_probe_intervals_without_packet_details(self):
        from audio_device_review import track_summary

        text = report()+"""system dequeue: 63 late intervals, 61 with timestamp gaps, max excess 9000 us
system delivery: 65 late intervals, 62 with timestamp gaps, max excess 9000 us
system raw gap late intervals with short runnable wait: dequeue only 1, delivery only 0, both 0, neither 0
system raw gap late intervals with long runnable wait: dequeue only 0, delivery only 2, both 60, neither 5
system raw gap late intervals with unavailable runnable wait: dequeue only 0, delivery only 0, both 0, neither 2
system raw gap final event wait with short runnable wait: below prior duration 0 gaps 0 frames, at least prior duration 1 gaps 128 frames, unavailable 0 gaps 0 frames
"""
        line = ("system late dequeue at raw gaps with short runnable wait: measured 1 of 1, "
                "before/in/after final event wait 2000000/3000000/123456 ns total, at least prior duration 0/1/0\n")
        self.assertNotIn("dequeue_phases", timing(text))
        track = dict(timing(text+line), missing=0, expired=0, holes=0, underrun=0, resyncs=0, clock=None)
        data = track_summary(track, 48000)
        self.assertEqual(data["gap_lateness"]["reached"]["both"], 60)
        self.assertEqual(data["dequeue_phases"]["after"]["mean_us"], 123.456)
        self.assertEqual(data["dequeue_phases"]["wait"]["reached"], 1)
        prefix = ("system late dequeue before final wait: measured 1 of 1, prior packet 300000 ns, "
                  "intervening waits callback/timeout/other 1100000/100000/100000 ns, "
                  "other poll work 100000 ns, between polls 200000 ns, setup 100000 ns, "
                  "at least prior duration 0/0/0/0/0/0/0\n")
        self.assertNotIn("before_wait", data["dequeue_phases"])
        track.update(timing(text+line+prefix))
        other = ("system late dequeue other waits: measured 1 of 1, ready/interrupted/mixed gaps 0/0/1, "
                 "ready/interrupted polls 2/1, wait 85000/15000 ns, at least prior duration 0/0\n")
        recorded = dict(track, **timing(text+line+prefix+other))
        split = recorded["dequeue_phases"]["other_waits"]
        split["device"] = "hidden"
        data = track_summary(recorded, 48000)["dequeue_phases"]["other_waits"]
        self.assertNotIn("device", data)
        self.assertEqual(data["ready"]["total_ns"], 85000)
        self.assertEqual(data["interrupted"]["polls"], 1)
        self.assertEqual(data["mixed_gaps"], 1)
        for bad in (dict(measured=True), dict(polls=[2, 0]), dict(groups=[1, 1, 0]),
                    dict(ns=[85001, 15000]), dict(reached=[1, 0]), dict(groups=[False, 0, 1])):
            recorded["dequeue_phases"]["other_waits"] = dict(split, **bad)
            with self.assertRaises(ValueError):
                track_summary(recorded, 48000)
        for bad in (text+line+other, text+line+prefix+other*2, text+line+prefix+other.replace("1 of 1", "1 of 2")):
            with self.assertRaises(ValueError):
                timing(bad)
        phases = track["dequeue_phases"]
        phases["before_wait"]["device"] = "hidden"
        detail = track_summary(track, 48000)["dequeue_phases"]["before_wait"]
        self.assertNotIn("device", detail)
        self.assertEqual(detail["previous"]["total_ns"], 300000)
        self.assertEqual(detail["callback_wait"]["mean_us"], 1100)
        self.assertEqual(detail["unavailable"], 0)
        for bad in (text+prefix, text+line+prefix*2, text+line+prefix.replace("300000 ns", "300001 ns"),
                    text+line+prefix.replace("0/0/0/0/0/0/0", "1/0/0/0/0/0/0")):
            with self.assertRaises(ValueError):
                timing(bad)
        for bad in (dict(measured=False), dict(ns=[0]*6), dict(reached=[True]*7), dict(measured=0)):
            track.update(timing(text+line+prefix))
            track["dequeue_phases"]["before_wait"].update(bad)
            with self.assertRaises(ValueError):
                track_summary(track, 48000)
        track["dequeue_phases"]["before_wait"] = dict(measured=0, ns=[0]*7, reached=[0]*7)
        partial = track_summary(track, 48000)["dequeue_phases"]
        self.assertEqual(partial["before"]["mean_us"], 2000)
        self.assertIsNone(partial["before_wait"]["setup"]["mean_us"])
        self.assertEqual(partial["before_wait"]["unavailable"], 1)
        for bad in (report()+line, text+line*2, text.replace("61 with", "60 with")+line,
                    text.replace("system raw gap late", "microphone raw gap late"),
                    text.replace("neither 5", "neither 6"), text+line.replace("0/1/0", "0/0/1")):
            with self.assertRaises(ValueError):
                timing(bad)

    def test_review_rates_use_measured_pairs_and_preserve_unavailable(self):
        from audio_device_review import track_summary

        track = dict(missing=0, expired=0, holes=0, underrun=0, resyncs=0, clock=None)
        self.assertNotIn("runnable_waits", track_summary(track, 48000))
        track.update(timing(report()))
        review = track_summary(track, 48000)["runnable_waits"]
        self.assertEqual(review["gap"]["measured"], 68)
        self.assertAlmostEqual(review["gap"]["reached_percent"], 100*67/68)
        self.assertEqual(review["contiguous"]["reached_percent"], 0)
        self.assertIsNone(review["other"]["reached_percent"])
        self.assertEqual(review["other"]["unavailable"], 1)

    def test_review_rejects_modified_counts(self):
        from audio_device_review import track_summary

        for bad in ("gap", "packets", "boolean", "negative", "large"):
            track = dict(timing(report()), missing=0, expired=0, holes=0, underrun=0, resyncs=0, clock=None)
            counts = track["runnable_waits"]
            if bad == "gap":
                track["timestamp_gaps"] += 1
            elif bad == "packets":
                counts["packets"] += 1
            elif bad == "boolean":
                counts["other"]["unavailable"] = True
            elif bad == "negative":
                counts["gap"].update(below=-1, reached=69)
            else:
                counts["packets"] += 2**64
                counts["other"]["unavailable"] += 2**64
            with self.assertRaises(ValueError):
                track_summary(track, 48000)
