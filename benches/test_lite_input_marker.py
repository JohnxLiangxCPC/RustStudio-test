import math
import unittest

from lite_input_marker import check_input, original_marker
from recording_content import LEAD_IN, SHORT


def trace(masks):
    n = len(masks)//2
    return (f"Private tones: {n} windows, input and limited {masks}\n"
            f"Private activity: {n} windows, system and microphone {'SG'*n}\n")


def signal(windows):
    data = [0.0]*(2*3072)
    for i, mask in enumerate(windows):
        for j in range(SHORT):
            for side in (0, 1):
                if mask & (1 << side):
                    data[2*(LEAD_IN+i*SHORT+j)+side] = .12*math.sin(math.tau*j*440/48000)
    return data


class InputMarker(unittest.TestCase):
    def test_partial_publication_ignores_unpublished_signal_and_low_bits(self):
        result = original_marker(trace("ffcc00"), 1440, 961, signal([0, 0, 3]), signal([0, 0, 3]))
        self.assertEqual(result["windows"], 2)
        self.assertEqual(result["differences"], 0)
        check_input(result, False)
        with self.assertRaisesRegex(ValueError, "missing original"):
            check_input(result, True)

    def test_channel_and_stage_order_and_lead_in(self):
        result = original_marker(trace("0084cf"), 1440, 1440, signal([3, 3, 0]), signal([3, 0, 0]))
        self.assertEqual(result["input"], [2, 1])
        self.assertEqual(result["limited"], [1, 2])
        self.assertEqual(result["examples"], [[480, 1, 2, 3, 0, "SG"]])
        check_input(result, True)
        with self.assertRaisesRegex(ValueError, "unexpected 440"):
            check_input(result, False)

    def test_decoded_only_excess_does_not_identify_the_original_microphone(self):
        result = original_marker(trace("cccfcc"), 1440, 1440, signal([0, 2, 0]), signal([0, 2, 0]))
        self.assertEqual(result["examples"], [[480, 0, 0, 2, 2, "SG"]])
        check_input(result, False)
        with self.assertRaisesRegex(ValueError, "unexpected 440"):
            check_input(dict(input=[0, 1]), False)

    def test_exact_window_distinguishes_input_mixer_and_decode_only_hits(self):
        from lite_input_marker import marker_evidence
        quiet, right = signal([0]*3), signal([0, 2, 0])

        def evidence(mask, mp4, aac, offset=SHORT):
            return marker_evidence(trace("cc"+mask+"cc"), 1440, 1440, mp4, aac, offset, "right")

        self.assertEqual(evidence("44", right, right)["observed"], "input")
        self.assertEqual(evidence("c4", right, right)["observed"], "limited")
        self.assertEqual(evidence("88", quiet, quiet)["observed"], "none")
        self.assertEqual(evidence("cc", right, right)["observed"], "both_decodes")
        self.assertEqual(evidence("cc", right, quiet)["observed"], "mp4_only")
        self.assertEqual(evidence("cc", quiet, right)["observed"], "aac_only")
        cut = marker_evidence(trace("000000"), 1440, 1439, quiet, right, 959, "right")
        self.assertEqual(cut["observed"], "unaligned")
        for key in ("input", "limited", "activity"):
            self.assertIsNone(cut[key])
        with self.assertRaises(ValueError):
            evidence("cc", right, right, 961)

    def test_system_transition_already_visible_after_mixing_still_fails(self):
        from lite_input_marker import marker_evidence
        from test_lite_marker_context import example
        from recording_content import ALTERNATE_MIC, MarkerExcess, stereo_windows
        pcm = example(True)
        with self.assertRaises(MarkerExcess) as hit:
            stereo_windows(pcm, [SHORT], microphone_marker=ALTERNATE_MIC)
        text = trace("ccc8cc").replace("SGSGSG", "SSGSSS")
        detail = marker_evidence(text, 1440, 1440, pcm, pcm, hit.exception.offset, hit.exception.channel)
        self.assertEqual(detail, dict(frame=SHORT, channel="left", observed="limited", activity="GS",
                                      input=False, limited=True, mp4=True, aac=True))

    def test_invalid_or_repeated_reports_and_misaligned_lengths(self):
        pcm = signal([])
        good = trace("cccccc")
        for text in ("", good+good, trace("cc"), good.replace("SG", "S?"), good.replace("cc", "c")):
            with self.assertRaises(ValueError):
                original_marker(text, 1440, 1440, pcm, pcm)
        for frames, other in ((1441, pcm), (1440, pcm[:-2]), (0, pcm)):
            with self.assertRaises(ValueError):
                original_marker(good, 1440, frames, pcm, other)
