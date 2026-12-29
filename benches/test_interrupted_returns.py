"""The input tail and unconfirmed missing count are different measurements."""
import unittest

from interrupted_returns import interrupted_returns

REPORT = """Interrupted mix (48 kHz, before volume). May include unsaved audio.
Microphone missing 122 frames (3 ms), longest 3 ms at 0:00:00.027
Microphone loss in frames: expired 0, holes 2, underrun 120 (0 arrived late)
Interrupted input coverage: 1440 mixed, 0 preroll, 122 incomplete, longest 120 from 1320 at 48000 Hz
Missing through end of mix  ·  System audio 0 frames (0 ms), microphone 120 frames (3 ms)
Full mix interruptions (may include unsaved audio)  ·  2 started, 1 recovered for at least 10 ms, 1 unconfirmed  ·  Missing frames at 48 kHz: 2 in recovered interruptions, 120 in unconfirmed interruptions  ·  Wait to first stable input at 48 kHz: 481 frames total, 481 longest  ·  479 frames of shorter returns included"""


class InterruptedReturns(unittest.TestCase):
    def test_short_return_and_unpublished_tail(self):
        self.assertEqual(interrupted_returns(REPORT), dict(
            mixed=1440, missing=122, recovered=2, unresolved=120, confirmed=1,
            pending=1, brief=479, longest_wait=481, ending=120))
        self.assertIsNone(interrupted_returns("Input stopped before capture"))

    def test_malformed_split_and_missing_evidence(self):
        for old, new in [("120 in unconfirmed", "119 in unconfirmed"),
                         ("2 in recovered interruptions, 120", "3 in recovered interruptions, 119"),
                         ("479 frames", "480 frames"), ("481 longest", "482 longest"),
                         ("2 started", "1 started"), ("Full mix", "Partial mix")]:
            with self.subTest(old=old), self.assertRaises(ValueError):
                interrupted_returns(REPORT.replace(old, new))
        with self.assertRaises(ValueError):
            interrupted_returns(REPORT + "\n" + REPORT.splitlines()[-1])

    def test_never_recovered(self):
        text = REPORT.split("  ·  Wait")[0].replace("1 recovered", "0 recovered")
        text = text.replace("2 started", "1 started").replace(
            "2 in recovered interruptions, 120", "0 in recovered interruptions, 122")
        self.assertEqual(interrupted_returns(text)["unresolved"], 122)

    def test_closed_summary_omits_split(self):
        text = REPORT.split("Missing through")[0].replace("1440 mixed", "2400 mixed")
        text += ("Full mix interruptions (may include unsaved audio)  ·  "
                 "1 started, 1 recovered for at least 10 ms, 0 unconfirmed  ·  "
                 "Wait to first stable input at 48 kHz: 124 frames total, 124 longest  ·  "
                 "2 frames of shorter returns included")
        self.assertEqual(interrupted_returns(text)["recovered"], 122)
        with self.assertRaises(ValueError):
            interrupted_returns(text + "  ·  2 frames of shorter returns included")


class FirstFile(unittest.TestCase):
    def test_two_losses_are_not_interchangeable(self):
        from interrupted_returns import two_interruptions
        sample = dict(confirmed=1, pending=1, recovered=6000, longest_wait=6000, brief=0,
                      unresolved=43000, ending=43000)
        two_interruptions(sample)
        for field, value in [("pending", 0), ("unresolved", 44000), ("brief", 1), ("recovered", 5999)]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                two_interruptions(dict(sample, **{field: value}))

    def test_stereo_return_in_both_decodes(self):
        import copy
        from interrupted_returns import first_file_return
        levels = dict(system=dict(left=[], right=[]),
                      microphone=dict(left=list(range(31, 43)), right=list(range(30, 42))))
        audio = dict(windows=190, independent=levels, continuous=copy.deepcopy(levels))
        self.assertEqual(first_file_return(audio)["continuous"], dict(start_ms=310, duration_ms=110))
        for mode in ("independent", "continuous"):
            for name, windows in (("system", [32]), ("microphone", []),
                                  ("microphone", [31, 32, 33, 35, 36, 37]),
                                  ("microphone", list(range(31, 79)))):
                invalid = copy.deepcopy(audio)
                invalid[mode][name]["right"] = windows
                with self.assertRaises(ValueError):
                    first_file_return(invalid)
