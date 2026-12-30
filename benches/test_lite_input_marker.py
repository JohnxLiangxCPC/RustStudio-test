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

    def test_invalid_or_repeated_reports_and_misaligned_lengths(self):
        pcm = signal([])
        good = trace("cccccc")
        for text in ("", good+good, trace("cc"), good.replace("SG", "S?"), good.replace("cc", "c")):
            with self.assertRaises(ValueError):
                original_marker(text, 1440, 1440, pcm, pcm)
        for frames, other in ((1441, pcm), (1440, pcm[:-2]), (0, pcm)):
            with self.assertRaises(ValueError):
                original_marker(good, 1440, frames, pcm, other)
