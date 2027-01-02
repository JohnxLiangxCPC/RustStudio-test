import unittest

from fixture_native import attach, inspect
from test_fixture_repeat import recording


def sample():
    t = recording()
    for name in ("system", "microphone"):
        steps = t["fixture_steps"][name]
        track = t["packets"][name]
        for edge, gap in zip(steps["edges"], track["gaps"], strict=True):
            edge["driver"] = gap["driver_step"] = 256
            gap["empty"] = "none"
        track["gaps"][0].update(empty="positioned",
                                empty_span=dict(status="positioned", chunks=1, frames=128, offset=0,
                                                overlap=128, uncovered=0, trailing=0))
        text = (f"{name} gap native: 0 packet 21 driver 256, available 0 to 1, discontinuity false to true, "
                "reasons none to empty_sized, empty 1 chunks 128 frames at 0\n"
                f"{name} gap native: 1 packet 96 driver 256, available 1 to 1, discontinuity false to false, "
                "reasons none to none, empty none")
        attach(text, name, steps, track)
    return t


class NativeReturns(unittest.TestCase):
    def test_declared_empty_is_not_the_following_pcm(self):
        t = sample()
        r = inspect(t)
        self.assertEqual(r["stage"], "profile")
        a, b = r["tracks"]["system"]["rows"]
        self.assertEqual((a["block"]["first"], a["reasons"]), ("labelled", ["empty_sized"]))
        self.assertEqual(b["empty"], "none")
        self.assertNotIn("block", r["tracks"]["microphone"]["rows"][0])
        t.update(stage="complete", cycles=t.pop("packets"))
        del t["discontinuity"]
        self.assertEqual(inspect(t)["mix"]["shared"], 256)

    def test_zero_pcm_with_no_empty_and_partial_mic_loss(self):
        t = sample()
        t["source_blocks"]["runs"][2:] = [[128, 1, "zero"], [128, 103, 99*128]]
        t["source_blocks"]["mix"][1].update(after=None, after_delta=None, source_skip=None)
        t["fixture_steps"]["system"]["edges"][1]["source_skip"] = None
        t["packets"]["microphone"]["mix_returns"][1]["end"] += 40
        t["capture"].update(microphone=296, missing=296)
        r = inspect(t)
        b = r["tracks"]["system"]["rows"][1]
        self.assertEqual((b["block"]["first"], b["empty"]), ("zero", "none"))
        self.assertEqual(b["missing_at_raw_end"], dict(system=0, microphone=40))
        self.assertEqual(r["mix"]["microphone_only"], 40)

    def test_bad_return_flags_or_indices(self):
        for error in ("reason", "geometry", "order", "driver", "available", "partial"):
            t = sample()
            steps = t["fixture_steps"]["system"]
            gap = t["packets"]["system"]["gaps"][0]
            edge = steps["edges"][0]
            native = edge["native"]
            if error == "reason":
                native["reasons"][1] = []
            elif error == "geometry":
                gap["empty_span"]["overlap"] = 0
            elif error == "order":
                native["packet"] += 1
            elif error == "driver":
                gap["driver_step"] = 128
            elif error == "available":
                native["available"][1] = False
            else:
                steps["edges"].pop()
            with self.subTest(error=error), self.assertRaises(ValueError):
                inspect(t)
