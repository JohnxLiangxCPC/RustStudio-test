"""Validate the last decoded windows of a player period recovery."""
from unittest import TestCase

from lite_player_return import run, stable_tail


def audio():
    return dict(windows=110, **{
        mode: {name: dict(left=[], right=[]) for name in ("system", "microphone")}
        for mode in ("independent", "continuous")})


class PlayerReturn(TestCase):
    def test_each_tone_must_be_present_on_both_speakers_in_both_decodes(self):
        data = audio()
        data["independent"]["microphone"]["right"] = [0, 104]
        data["continuous"]["system"]["left"] = [96, 102]
        self.assertEqual(stable_tail(data, 52800), dict(independent=5, continuous=7))
        for mode in ("independent", "continuous"):
            for name in ("system", "microphone"):
                for side in ("left", "right"):
                    data = audio()
                    data[mode][name][side] = [105]
                    with self.assertRaisesRegex(ValueError, "weak tone"):
                        stable_tail(data, 52800)

    def test_incomplete_tail_and_impossible_weak_indices(self):
        for bad in ([0, 0], [2, 1], [-1], [True], [110]):
            data = audio()
            data["continuous"]["microphone"]["left"] = bad
            with self.assertRaisesRegex(ValueError, "invalid weak"):
                stable_tail(data, 52800)
        for count in (104, 109, 111):
            with self.assertRaisesRegex(ValueError, "insufficient"):
                stable_tail(dict(audio(), windows=count), 104*480 if count == 104 else 52800)

    def test_only_shorter_player_requests(self):
        with self.assertRaisesRegex(ValueError, "second period setting"):
            run(None, None, 512, 128, hold_second=1)
        for order, hold in (("bad", False), ("on-first", True), ("off-first", True)):
            with self.assertRaisesRegex(ValueError, "period order"):
                run(None, None, 512, 128, order=order, hold_second=hold)
        for a, b in ((128, 256), (256, 256), (512, 512), (512, 1), (256.0, 128), (256, 128.0)):
            with self.assertRaisesRegex(ValueError, "shorter"):
                run(None, None, a, b)
