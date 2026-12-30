import unittest

from lite_pause_access import read_clock, verify_session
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
