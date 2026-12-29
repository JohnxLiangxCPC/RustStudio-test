import unittest

from probe_continuity import summarize


def report(missing, shared):
    body = []
    for name in ("system", "microphone"):
        body.extend([
            f"{name}: {240000-missing}/240000 aligned frames, missing {missing}, "
            f"missing runs {int(bool(missing))}, longest {missing} frames",
            f"{name} missing frames: expired 0, holes {missing}, underrun 0",
            f"{name} input: 500 packets, forward gaps 0, widest 0 frames,",
            f"{name} packet sizes: 240000 raw frames, 0 rejected frames,",
            f"{name} clock coverage: 240000 accepted frames, 192000 measured, 0 interrupted, 48000 pending",
            f"{name} clock: 4 windows, 192000 input frames over 192000 ticks, "
            "mean +0.00 ppm, min +0.00 ppm, max +0.00 ppm, outside correction limit 0",
        ])
    return "\n".join([*body, f"Both inputs missing: {shared} stereo frames"])


class ContinuityTests(unittest.TestCase):
    def test_intersection(self):
        self.assertTrue(summarize(report(0, 0), 5)["continuous"])
        result = summarize(report(960, 480), 5)
        self.assertFalse(result["continuous"])
        self.assertEqual(result["either"], 1440)
        self.assertEqual(result["system"]["clock"]["mean_ppm"], 0)

    def test_unmeasured(self):
        text = report(0, 0).replace("192000 measured, 0 interrupted", "0 measured, 192000 interrupted")
        text = "\n".join(line.split(":")[0] + ": unavailable" if " clock: " in line else line
                         for line in text.splitlines())
        self.assertIsNone(summarize(text, 5)["microphone"]["clock"])

    def test_inconsistent(self):
        for text in (report(0, 1), report(200000, 1), report(0, 0).replace("0 rejected", "1 rejected"),
                     report(64, 0).replace("64, underrun", "63, underrun"),
                     report(0, 0).replace("192000 input", "180000 input")):
            with self.assertRaises(ValueError):
                summarize(text, 5)
