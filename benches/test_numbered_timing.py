"""Timing windows retain profiler ambiguity and never reuse stale timestamps."""
from copy import deepcopy
from unittest import TestCase

from numbered_route import ROLES, capture
from numbered_timing import check, offsets, qualify
from test_numbered_route import GRAPH, LOG, SIZES, records


def profile(steps=(0, 1, 2, 3)):
    out = []
    for item in records(steps):
        out.append(item)
        if item["type"] == "clock":
            stamp = item["nsec"]
            item["duration"] = 128
            out.append(dict(type="driver", id=0))
        elif item["type"] == "follower":
            item.update(status="finished", signal=stamp+10, awake=stamp+60, finish=stamp+90)
    return out


def trial(items):
    report = capture(LOG, dict(gap_packets=[]), SIZES, items, GRAPH, 0, 10**7, timing=True)
    return report["events"][0], report["totals"]


class WakeTimes(TestCase):
    def test_times_relative_to_source_cycle_not_profiler_row(self):
        raw = profile()
        players = [r for r in raw if r.get("name") == "pw-play"]
        delayed = players[1]["signal"]+100
        players[2].update(signal=delayed, awake=delayed+2_670_000, finish=delayed+2_670_030)
        event, totals = trial(raw)
        times = check(event, totals, ROLES)
        self.assertEqual([p["offset"] for p in times], [-128, 0, 128])
        player = times[1]["samples"][0]["playback"]
        self.assertEqual((player["signal_state"], player["signal_in_cycle_ns"]), ("previous", 110))
        self.assertEqual(player["finish_in_cycle_ns"], 2_670_140)
        self.assertTrue(player["past_period"])
        self.assertFalse(times[1]["samples"][0]["system"]["past_period"])
        self.assertEqual(offsets(384), [-512, -384, -256, -128, 0, 128])

    def test_repeated_ticks_and_stale_wakes(self):
        raw = profile((0, 1, 2, 2, 3))
        players = [r for r in raw if r.get("name") == "pw-play"]
        players[2].update(awake=players[1]["awake"])
        event, totals = trial(raw)
        a, b = check(event, totals, ROLES)[1]["samples"]
        self.assertEqual(a["playback"]["state"], "wake_before_signal")
        self.assertEqual(b["playback"]["signal_state"], "repeated")
        for sample in (a, b):
            self.assertIsNone(sample["playback"]["wake_ns"])
            self.assertNotIn("past_period", sample["playback"])
        event["timing"][1]["samples"].pop()
        with self.assertRaises(ValueError):
            check(event, totals, ROLES)

    def test_no_inferred_finish_or_reordered_event(self):
        event, totals = trial(profile())
        sample = event["timing"][1]["samples"][0]["system"]
        for change in (dict(finished=False), dict(wake_ns=True), dict(work_ns=-1),
                       dict(signal_state="early"), dict(signal_in_cycle_ns=999)):
            with self.assertRaises(ValueError):
                qualify(dict(sample, **change))
        for key, value in (("offset", False), ("offset", -128), ("samples", [])):
            bad = deepcopy(event)
            bad["timing"][1][key] = value
            with self.assertRaises(ValueError):
                check(bad, totals, ROLES)

    def test_do_not_borrow_a_wake_from_a_stale_signal_or_infer_a_finish(self):
        raw = profile()
        players = [r for r in raw if r.get("name") == "pw-play"]
        players[1].update(status="not-triggered")
        players[2].update(status="triggered", finish=0)
        players[3].update(signal=players[2]["signal"]-1)
        event, totals = trial(raw)
        a, b, c = [s["samples"][0]["playback"] for s in check(event, totals, ROLES)]
        self.assertIsNone(a["signal_ns"])
        self.assertEqual(b["wake_ns"], 50)
        self.assertNotIn("finish_in_cycle_ns", b)
        self.assertEqual(c["signal_state"], "reversed")
        self.assertIsNone(c["wake_ns"])
        for invalid in (dict(b, state="not_triggered"), dict(a, state="ordered"),
                        dict(b, signal_state="previous", signal_ns=-1)):
            with self.assertRaises(ValueError):
                qualify(invalid)

    def test_missing_inner_ticks_and_repeated_references(self):
        raw = profile((0, 1, 2, 4, 5))
        text = LOG.replace("packet 3 cycle 256", "packet 3 cycle 512")
        report = capture(text, dict(gap_packets=[]), SIZES, raw, GRAPH, 0, 20_000_000, timing=True)
        event, = report["events"]
        expected = [-384, -256, 0, 128]
        self.assertEqual([v["offset"] for v in check(event, report["totals"], ROLES)], expected)
        event["timing"][0]["samples"][0]["playback"]["xruns"] = 2
        with self.assertRaises(ValueError):
            check(event, report["totals"], ROLES)

    def test_nonforward_clocks_and_unobserved_edges(self):
        self.assertEqual(offsets(0), [-128, 0, 128])
        raw = profile()
        raw[2]["id"] = 12  # The lower endpoint still belongs to the validated interval.
        with self.assertRaisesRegex(ValueError, "driver timing"):
            trial(raw)
        event, totals = trial(profile())
        event["timing"] = []
        with self.assertRaises(ValueError):
            check(event, totals, ROLES)
