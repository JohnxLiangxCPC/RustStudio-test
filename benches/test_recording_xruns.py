import json
import unittest

from recording_xruns import report


class SavedXruns(unittest.TestCase):
    def setUp(self):
        self.trace = """system gap trace: 1 intervals, 0 omitted
system gap position: 0 starts -24 for 480 frames
system gap cycles: 48000 to 48960, missing 480 input frames
system gap dispatch: 0 elapsed 20000000 ns, CPU 9000 ns, runnable wait 0 ns, timeslices 1
microphone gap trace: 1 intervals, 0 omitted
microphone gap position: 0 starts 2 for 480 frames
microphone gap cycles: 48000 to 48960, missing 480 input frames
microphone gap dispatch: 0 unavailable"""
        self.records = []
        for i in range(3):
            for clock, node in enumerate(("ruststudio-system", "ruststudio-mic"), 1):
                self.records.extend([
                    dict(type="info"),
                    dict(type="clock", nsec=1_000_000_000+i*10_000_000, duration=480,
                         rate="1/48000", id=clock),
                    dict(type="driver", id=clock),
                    dict(type="follower", name="unrelated private stream", id=9, xrun_count=40),
                    dict(type="follower", name=node, id=clock+3, xrun_count=75+i*(clock-1))])
        self.records.append({})

    def test_separate_clocks_no_absolute_stamps_names_or_counter_baselines(self):
        parsed = report(self.trace, self.records)
        system = parsed["system"]
        self.assertEqual(system["gaps"], [dict(start=-24, frames=480, xrun_delta=0,
                                                wait_ns=0, window="matched")])
        mic = parsed["microphone"]
        self.assertEqual(mic["xruns"], 2)
        self.assertIsNone(mic["gaps"][0]["wait_ns"])
        self.assertEqual(mic["counter_timeline"]["spans"], [[0, 2]])
        self.assertEqual([c["gaps"] for c in mic["counter_timeline"]["changes"]], [[0], [0]])
        for private in ("1000000000", "48000", "unrelated", "ruststudio-", "75"):
            self.assertNotIn(private, json.dumps(parsed))

    def test_missing_middle_observation_never_credits_a_single_cycle(self):
        del self.records[19]
        mic = report(self.trace, self.records)["microphone"]
        self.assertEqual(mic["gaps"][0]["xrun_delta"], 2)
        self.assertEqual(mic["counter_timeline"]["changes"],
                         [dict(start=0, end=2, frames=960, delta=2, gaps=None)])

    def test_unmatched_clock_keeps_wait_but_does_not_invent_xruns(self):
        system = report(self.trace.replace("48000 to", "47520 to"), self.records)["system"]
        self.assertEqual(system["counter_timeline"]["spans"], [None])
        self.assertIsNone(system["gaps"][0]["xrun_delta"])
        self.assertEqual(system["gaps"][0]["wait_ns"], 0)

    def test_no_gap_is_distinct_from_incomplete_recording(self):
        empty = "system gap trace: 0 intervals, 0 omitted\nmicrophone gap trace: 0 intervals, 0 omitted"
        mic = report(empty, self.records)["microphone"]
        self.assertEqual(mic["gaps"], [])
        self.assertEqual(mic["xruns"], 2)
        for text in (self.trace*2, "", self.trace.replace("0 omitted", "1 omitted"),
                     self.trace.replace("for 480", "for 720"), self.trace.replace("dispatch: 0", "dispatch: 2")):
            with self.assertRaises(ValueError):
                report(text, self.records)

    def test_ambiguous_or_invalid_profile_fails_closed(self):
        for index, update in [(14, dict(id=44)), (11, dict(nsec=1_000_000_000)),
                              (11, dict(rate="1/44100")), (12, dict(id=18)),
                              (19, dict(xrun_count=3)), (18, dict(name="ruststudio-mic")),
                              (19, dict(xrun_count=True))]:
            records = self.records.copy()
            records[index] = dict(records[index], **update)
            with self.assertRaises(ValueError):
                report(self.trace, records)
        for records in ([], {}, self.records[:10], [None]):
            with self.assertRaises(ValueError):
                report(self.trace, records)
