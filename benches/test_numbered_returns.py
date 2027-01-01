"""Cross-check the private 660 Hz frame numbers and recorder output."""
from array import array
from pathlib import Path
import struct
from tempfile import TemporaryDirectory
from unittest import TestCase
import wave

from numbered_returns import RATE, numbered_wave, parse
from recording_content import tone_level


class NumberedReturns(TestCase):
    def test_exact_stereo_wave_and_carrier(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "test.wav"
            numbered_wave(path, 2)
            with wave.open(str(path), "rb") as src:
                self.assertEqual(src.getparams()[:4], (2, 4, RATE, 2*RATE))
                raw = src.readframes(2*RATE)
        values = array("f")
        for i, (a, b) in enumerate(struct.iter_unpack("<ii", raw)):
            self.assertEqual(a, b)
            values.append(a / 2**31)
            self.assertEqual(abs(values[-1])*2**24-2**20, i)
            self.assertEqual(values[-1] > 0, i*11 % 800 < 400)
        self.assertGreater(tone_level(values, 660), .05)

    def test_parse_complete_and_unknown(self):
        sizes = dict(packets=8, min_frames=128, max_frames=128)
        head = "system numbered packets: 7 of 8 verified, 1 retained, 0 omitted\n"
        row = "system numbered repeat: 3 0 256 - 384"
        self.assertEqual(parse(head+row, sizes)["events"], [dict(packet=3, labels=[0, 256, None, 384])])
        for bad in ("", head, row, head+row+" 1", head+row.replace("3 ", "7 "),
                    head+row.replace("256", "4799873"), head.replace("7 of", "9 of")+row,
                    head.replace("0 omitted", "1 omitted")+row, head+row+"\n"+row):
            with self.assertRaises(ValueError):
                parse(bad, sizes)
