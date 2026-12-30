import unittest

from lite_pause_access import FIXED, SWITCH, REASON, check_choice, pause_empty, pause_width, read_clock, verify_session
from worker_trace_pair import NODES


class LitePauseAccess(unittest.TestCase):
    def test_retry_requires_same_sources_new_connection_and_same_process(self):
        before = {k: (i, i+100) for i, k in enumerate(("tone-mic", "test-output", "pw-play", *NODES))}
        after = {**before, **{k: (i+10, i+200) for i, k in enumerate(NODES)}}
        verify_session((10, 1), (11, 1), before, after)
        for client in [(10, 1), (11, 2)]:
            with self.assertRaises(ValueError):
                verify_session((10, 1), client, before, after)
        for key in before:
            altered = before[key] if key in NODES else (before[key][0], 800)
            with self.assertRaises(ValueError):
                verify_session((10, 1), (11, 1), before, {**after, key: altered})

    def test_explicit_release_checks_both_serial_and_expected_source(self):
        before = {k: (i, i+100) for i, k in enumerate(("tone-mic", "test-output", "pw-play", *NODES))}
        after = {**before, **{k: (i+10, i+200) for i, k in enumerate(NODES)}}
        new = (before["tone-mic"][0], 400)  # A new node may reuse the old numeric ID.
        after["tone-mic"] = new
        verify_session((10, 1), (11, 1), before, after, new)
        for observed, expected in [(new, None), (new, (15, 401)), (before["tone-mic"], before["tone-mic"])]:
            with self.assertRaises(ValueError):
                verify_session((10, 1), (11, 1), before, {**after, "tone-mic": observed}, expected)

    def test_choice_must_be_explicit_and_after_failure(self):
        failure = f"Lite first failure: {REASON}\nLite finished first attempt.\n"
        for choice, switch in [(FIXED, False), (SWITCH, True)]:
            check_choice(failure+choice, switch)
            for bad in [failure, choice+"\n"+failure, failure+FIXED+"\n"+SWITCH, failure+choice+"\n"+choice]:
                with self.assertRaises(ValueError):
                    check_choice(bad, switch)
            with self.assertRaises(ValueError):
                check_choice(failure+choice, not switch)

    def test_pause_hints_stay_with_the_typed_input_and_take(self):
        from lite_pause_access import routing_hint

        text = ("Lite copied PipeWire stream pause  ·  System audio  ·  Check the playback routing.\n"
                "Lite copied Short PipeWire packets  ·  System audio  ·  Longest 512 frames, requested 960.")
        row = dict(marked=1, gaps=1, missing=960)
        mixed = dict(row, gaps=2)
        extra = " Compare input gaps with other low-latency playback paused."
        got = routing_hint(text, "system", row, "copied")
        self.assertEqual(got, dict(route=True, packets=[512, 960], compare=False))
        self.assertTrue(routing_hint(text+extra, "system", mixed, "copied")["compare"])
        outside = " All buffer gaps for this input were outside saved video."
        self.assertEqual(routing_hint(text+outside, "system", mixed, "copied"),
                         dict(route=True, packets=[512, 960], compare=False, outside=True))
        with self.assertRaises(ValueError):
            routing_hint(text+extra+outside, "system", mixed, "copied")
        for bad in [text+extra, text.replace("copied", "archived"), text.replace("512", "960"),
                    text.replace("System audio", "Microphone"), text+"\n"+text]:
            with self.assertRaises(ValueError):
                routing_hint(bad, "system", row, "copied")
        with self.assertRaises(ValueError):
            routing_hint(text, "system", mixed, "copied")
        self.assertFalse(routing_hint("", "system", dict(row, missing=0), "copied")["route"])

    def test_unknown_and_zero_pause_overlap_remain_distinct(self):
        prefix = ("Lite archived Pause and EMPTY  ·  Microphone  ·  "
                  "1 of 1 pause-marked gaps also flagged EMPTY  ·  ")
        row = dict(marked=1, pause_frames=960)

        def read(detail):
            return pause_empty(prefix+detail, "microphone", row, archived=True)

        self.assertEqual(read("EMPTY extent unknown"), dict(positioned=None, overlap=None))
        known = "EMPTY overlaps 0 of 960 raw gap frames with known positions"
        self.assertEqual(read(known), dict(positioned=960, overlap=0))
        self.assertIsNone(pause_empty(prefix+known, "microphone", row, archived=False))
        for value in [known.replace("0 of", "961 of"), known.replace("960", "512"), ""]:
            with self.assertRaises(ValueError):
                read(value)

    def test_pause_widths_use_only_the_matching_report_and_input(self):
        text = ("Lite archived Pause-marked gaps  ·  System audio  ·  480 raw frames before mixing "
                "(full gap widths, may overlap EMPTY)\n"
                "Lite copied Pause-marked gaps  ·  Microphone  ·  960 raw frames before mixing "
                "(full gap widths, may overlap EMPTY)\n"
                "microphone pause gap frames: 960 raw frames before mixing")
        before = dict(marked=1, gaps=1, widest=480)
        after = dict(marked=1, gaps=1, widest=960)
        self.assertEqual(pause_width(text, "system", before, archived=True), 480)
        self.assertEqual(pause_width(text, "microphone", after, archived=False), 960)
        self.assertEqual(pause_width(text, "system", dict(marked=0), archived=False), 0)
        for bad in [text.replace("960", "961"), text.replace("960", "959"),
                    text.replace("frames: 960", "frames: 480"), text+"\n"+text,
                    text.replace("Microphone", "System audio")]:
            with self.assertRaises(ValueError):
                pause_width(bad, "microphone", after, archived=False)

    def test_clock_belongs_to_only_one_take(self):
        old = ("Lite prior clock Clock estimate  ·  Microphone  ·  unavailable  ·  "
               "0 of 45056 accepted input frames measured (12288 interrupted, 32768 pending)")
        fresh = ("Lite saved clock Clock estimate  ·  Microphone  ·  +0.10 ppm  ·  "
                 "48000 of 51200 accepted input frames measured (0 interrupted, 3200 pending)")
        text = fresh+"\n"+old
        self.assertEqual(read_clock(text, "prior", "microphone")["interrupted"], 12288)
        self.assertEqual(read_clock(text, "saved", "microphone")["measured"], 48000)
        for bad in [text+"\n"+old, fresh, old.replace("45056", "45057"),
                    old.replace("unavailable", "+0.00 ppm"), old.replace("Microphone", "System audio")]:
            with self.assertRaises(ValueError):
                read_clock(bad, "prior", "microphone")
