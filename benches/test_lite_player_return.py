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

    def test_aac_restart_classification_uses_the_first_packet_not_the_whole_file(self):
        from lite_player_return import compare_windows
        a, b = audio()["independent"], audio()["continuous"]
        a["system"]["left"] = [1, 2, 4, 5, 7]
        b["system"]["left"] = [7]
        b["microphone"]["right"] = [2]
        cuts = [dict(file=2, start=960, frames=4096)]
        result = compare_windows(a, b, cuts, 52800)
        self.assertEqual([r["first_packet"] for r in result], [None, 2, 2, None, 2])
        self.assertEqual(result[-1], dict(source="microphone", speaker="right", window=2,
                                          weak="continuous", first_packet=2))
        self.assertEqual(compare_windows(a, a, cuts, 52800), [])
        cuts[0]["frames"] = 960
        self.assertIsNone(compare_windows(a, b, cuts, 52800)[2]["first_packet"])
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            compare_windows(a, b, cuts*2, 52800)
        with self.assertRaisesRegex(ValueError, "invalid decoder"):
            compare_windows(a, b, cuts, 960)

    def test_preroll_requires_extended_audited_playback(self):
        for flags in (dict(audit_cuts=True), dict(order="on-first"), dict(hold_second=True)):
            with self.assertRaisesRegex(ValueError, "preroll requires"):
                run(None, None, 512, 128, preroll=True, **flags)

    def test_scheduling_retry_requires_explicit_lock_order(self):
        for flags in (dict(retry_slice=True), dict(hold_second=True, retry_slice=True),
                      dict(retry_slice=1, order="on-first")):
            with self.subTest(flags=flags), self.assertRaisesRegex(ValueError, "scheduling retry"):
                run(None, None, 512, 128, **flags)

    def test_only_shorter_player_requests(self):
        with self.assertRaisesRegex(ValueError, "second period setting"):
            run(None, None, 512, 128, hold_second=1)
        for order, hold in (("bad", False), ("on-first", True), ("off-first", True)):
            with self.assertRaisesRegex(ValueError, "period order"):
                run(None, None, 512, 128, order=order, hold_second=hold)
        for a, b in ((128, 256), (256, 256), (512, 512), (512, 1), (256.0, 128), (256, 128.0)):
            with self.assertRaisesRegex(ValueError, "shorter"):
                run(None, None, a, b)
