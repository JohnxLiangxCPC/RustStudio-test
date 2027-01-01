"""Saved device gap adjustments, including shortened and older reports."""
import copy
import json
import unittest

from audio_device_review import review
from probe_adjustments import checked
from probe_packets import attach_packets
from test_audio_device_review import fixture


def prefix(name, gaps):
    return (f"{name} size changes: 0 retained, 0 omitted\n"
            f"{name} packet sizes: 172800480 raw frames, 0 rejected frames, min 480, max 480, 0 changes\n"
            f"{name} gap trace: {gaps} intervals, 0 omitted\n"
            f"{name} gap queues: {gaps} intervals (available/queued buffers/queued size/resampler frames)\n")


TEXT = prefix("system", 2)+prefix("microphone", 0)+"""system gap cycles: 1100000 to 1100480, missing 128 input frames
system gap buffer: 0 prior 480 frames held 320 ns, next dequeue 100 ns after return
system gap native: 0 packet 359999 driver 480, available 1 to 0, discontinuity false to false, reasons none to none, empty none
system gap queue: 0 prior 1/1/64/32, next 0/0/0/0, successor 0/0/0/32
system gap cycles: 1100480 to 1101440, missing 480 input frames
system gap buffer: 1 prior 480 frames held 300 ns, next dequeue 600 ns after return
system gap native: 1 packet 360000 driver unknown, available 0 to 0, discontinuity false to false, reasons none to none, empty none
system gap queue: 1 prior 0/0/0/0, next 0/0/0/32, successor unavailable
"""


def saved(text=TEXT):
    data = fixture()
    for name in ("system", "microphone"):
        track = data[name]
        track["timestamp_gaps"] = 2 if name == "system" else 0
        attach_packets(track, text, name, 360001, 0, False)
    return json.loads(json.dumps(data))


class GapAdjustments(unittest.TestCase):
    def test_review_derives_signed_terms_without_absolute_stamps(self):
        data = saved()
        self.assertNotIn("1100480", json.dumps(data))
        tracks = review(data, "synthetic")["baseline"]["tracks"]
        self.assertEqual(tracks["microphone"]["gap_adjustments"], dict(events=[], omitted=0))
        a, b = tracks["system"]["gap_adjustments"]["events"]
        self.assertEqual((a["cycle_extra"], a["queue"], a["buffer"], a["delay"]), (0, 64, 32, 32))
        self.assertEqual((b["cycle_extra"], b["queue"], b["buffer"], b["delay"]), (480, 0, -32, 32))
        self.assertIsNone(b["driver"])
        self.assertEqual(tracks["system"]["missing"], 0)

    def test_require_consistent_raw_snapshots(self):
        for old, new in (("1100480 to", "1100481 to"), ("1/1/64", "0/1/64"),
                         ("1 prior 0/0/0/0", "1 prior 0/0/1/0"), ("successor 0/0/0/32", "successor unavailable"),
                         ("1 prior 480 frames", "1 prior 256 frames"), ("2 intervals, 0 omitted", "1 intervals, 1 omitted"),
                         ("microphone gap queues:", "microphone other:"), ("packet 360000", "packet 359999")):
            with self.subTest(change=new), self.assertRaises(ValueError):
                saved(TEXT.replace(old, new))

    def test_recheck_saved_input_and_accept_old_reports(self):
        data = saved()
        for key, value in (("prior_queue", 1), ("offset", 96), ("packet", 359999), ("driver", True),
                           ("cycle", 2**64), ("prior_buffer", -1), ("delay", 10)):
            bad = copy.deepcopy(data)
            bad["system"]["gap_adjustments"]["events"][1][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                review(bad, "synthetic")
        del data["system"]["gap_adjustments"]
        with self.assertRaisesRegex(ValueError, "dual-input"):
            review(data, "synthetic")
        del data["microphone"]["gap_adjustments"]
        self.assertNotIn("gap_adjustments", review(data, "synthetic")["baseline"]["tracks"]["system"])

    def test_bound_omitted_rows_and_cross_check_transitions(self):
        track = saved()["system"]
        trace = track["gap_adjustments"]
        trace["events"] = [dict(trace["events"][0], packet=i*2) for i in range(1, 65)]
        trace["omitted"] = 1
        track["timestamp_gaps"] = 65
        self.assertEqual(checked(track)["omitted"], 1)
        track["packet_transitions"]["events"] = [dict(packet=128, before=480, offset=129)]
        with self.assertRaisesRegex(ValueError, "size change"):
            checked(track)
        track["packet_transitions"]["events"][0]["packet"] = 129
        self.assertEqual(checked(track)["omitted"], 1)
        trace["events"].pop()
        with self.assertRaises(ValueError):
            checked(track)
