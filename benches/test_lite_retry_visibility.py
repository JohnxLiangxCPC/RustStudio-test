import unittest
from unittest.mock import patch

from lite_retry_visibility import REASON, checked_change, reported_loss


class VisibilityTests(unittest.TestCase):
    def test_interrupted_reports_need_their_own_repeat_counts(self):
        from lite_retry_visibility import failed_repeats

        text = """Lite retry repeats system 0
Lite retry repeats microphone 0
Lite failed Input timestamp gaps  ·  System audio  ·  0 before mixing, widest 0 frames
Lite failed Input timestamp gaps  ·  Microphone  ·  1 before mixing, widest 512 frames"""
        self.assertEqual(failed_repeats(text), dict(system=dict(packets=0), microphone=dict(packets=0)))
        for bad in (text+"\n"+text, text.replace("Microphone", "System audio"),
                    text.replace("microphone 0", "microphone 1 0 512 0"),
                    text+"\nLite failed First rejected repeat  ·  System audio"):
            with self.assertRaises(ValueError):
                failed_repeats(bad)

    def test_each_failure_needs_its_own_first_repeat_intervals(self):
        from lite_retry_visibility import failed_repeats

        text = """Lite retry repeats system 0
Lite retry repeats microphone 1 2 510 0
Lite stopped interval microphone 102 99 -1 none
Lite failed Input timestamp gaps  ·  System audio  ·  0 before mixing, widest 0 frames
Lite failed Input timestamp gaps  ·  Microphone  ·  1 before mixing, widest 512 frames
Lite failed Rejected repeated starts  ·  Microphone  ·  1 immediately after a one-packet gap. Each repeated the previous start and length. Counted separately from missing audio.
Lite failed First rejected repeat  ·  Microphone  ·  Compared with buffered audio at rejection  ·  2 identical, 510 different, 0 unavailable stereo frames
Lite failed Return to first rejected repeat  ·  Microphone  ·  dequeue 102 ns, mixer delivery 99 ns, graph clock -1 frames, stream ticks unavailable"""
        timing = failed_repeats(text)["microphone"]["first_timing"]
        self.assertEqual(timing, dict(dequeue_ns=102, delivery_ns=99, graph_step=-1, stream_step=None))
        zero = text.replace("-1 none", "0 0").replace("-1 frames", "0 frames").replace("ticks unavailable", "ticks 0 frames")
        self.assertEqual(failed_repeats(zero)["microphone"]["first_timing"]["stream_step"], 0)
        for bad in (text.replace("interval microphone", "interval system"), text.replace("102 ns", "103 ns"),
                    text.replace("99 -1", "99 0"), text.replace("102", str(2**64)), text.rsplit("\n", 1)[0],
                    text+"\n"+text.splitlines()[2], text+"\n"+text.splitlines()[-1]):
            with self.assertRaises(ValueError):
                failed_repeats(bad)

    def test_only_one_specific_source_permission_may_change(self):
        default = ("default", "rwxm-")
        hidden = ("33", "-----")
        checked_change([default], [default, hidden], 33)
        for current in ([hidden], [default], [default, ("32", "-----")],
                        [default, ("33", "r----")], [default, hidden, hidden], [("default", "r----"), hidden]):
            with self.subTest(current=current), self.assertRaises(ValueError):
                checked_change([default], current, 33)

    def report(self, reason=REASON, counts="0 0"):
        return ("Lite first failure: stalled\nLite finished first attempt.\n"
                f"Lite retry missing frames: {counts}\nLite second failure: {reason}\n"
                "00003.partial.mp4 may be unplayable.\n")

    def test_missing_input_is_not_required_for_an_unverified_source(self):
        original = dict(ending_frames=dict(microphone=12), missing=dict(Microphone=12))
        with patch("lite_retry_visibility.interrupted_coverage", side_effect=[None, original]):
            self.assertEqual(reported_loss(self.report()), [[0, 12], [0, 0]])
        with patch("lite_retry_visibility.interrupted_coverage", side_effect=[dict(missing=dict(System=1)), original]):
            self.assertEqual(reported_loss(self.report(counts="1 0")), [[0, 12], [1, 0]])

    def test_counts_are_scoped_to_the_retry(self):
        with patch("lite_retry_visibility.interrupted_coverage", return_value=None), self.assertRaises(ValueError):
            reported_loss(self.report(counts="0 12"))

    def test_reject_wrong_reasons_and_stale_files(self):
        for text in (self.report("PipeWire audio access denied."), self.report("Microphone removed"),
                     self.report().replace("00003", "00002"), self.report()+self.report()):
            with self.subTest(text=text), self.assertRaises(ValueError):
                reported_loss(text)
