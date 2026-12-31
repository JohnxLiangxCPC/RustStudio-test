import unittest

from lite_overlay import costs


class ProgramCost(unittest.TestCase):
    def test_reconcile_both_paths(self):
        direct = "program cost direct slots=123 total_ns=123 peak_ns=1 ge_ms=0/0/0"
        overlay = "program cost overlay slots=3 total_ns=7000000 peak_ns=4000000 ge_ms=3/2/1"
        text = direct+"\n"+overlay
        self.assertEqual(costs(text, 126)["overlay"]["ge_ms"], [3, 2, 1])
        for invalid in (direct, text+"\n"+overlay, text.replace("3/2/1", "2/3/1"),
                        text.replace("3/2/1", "3/2/0"), text.replace("7000000", "6999999"),
                        text.replace("slots=3", "slots=4")):
            with self.assertRaises(ValueError):
                costs(invalid, 126)


class Transition(unittest.TestCase):
    def test_fade_replay_keeps_resolution_and_cadence(self):
        from unittest.mock import patch
        from lite_overlay import fade_trial
        with patch("pipewire_retry_recording.trial") as trial:
            for height, fps in [(1080, 30), (1080, 60), (720, 60)]:
                row = fade_trial("lite", "portal", 512, fps, height=height, replay=True)
                trial.assert_called_with("lite", "portal", fps, row, profile=True)
                self.assertEqual(row["draft_height"], height)
                self.assertTrue(row["draft"] and row["draft_replay"])
                self.assertFalse(row["restart"])
            self.assertFalse(fade_trial("lite", "portal", 512, 30)["draft_replay"])
            with self.assertRaises(ValueError):
                fade_trial("lite", "portal", 512, 30, replay=1)

    def test_mint_and_fade_probes_follow_the_output_size(self):
        from lite_overlay import patch
        for height, point, expected in [(720, (32, 16), "128:64"), (1080, (32, 16), "192:96"),
                                         (1080, (100, 16), "600:96"), (1080, (128, 72), "768:432")]:
            self.assertEqual(patch(*point, height), f"crop=8:8:{expected},format=yuv420p")
        with self.assertRaises(ValueError):
            patch(32, 16, 768)

    def test_sixty_fps_requires_eighteen_steps_even_across_a_segment_cut(self):
        from lite_overlay import verify_fade
        a = 128+round(.4392*88-.3989*217-.0403*186)
        b = 128+round(.4392*249-.3989*121-.0403*109)

        def samples(steps):
            return [a]*57+[round(a+i*(b-a)/steps) for i in range(steps+1)]+[b]*(122-steps)

        values = samples(18)
        report = verify_fade(values, fps=60)
        self.assertEqual((report["first"], report["maximum_error"], len(report["v"])), (57, 0, 19))
        for wrong in (values[:-1], samples(9), samples(36), [a]*60+[b]*120, list(reversed(values))):
            with self.assertRaises(ValueError):
                verify_fade(wrong, fps=60)
        with self.assertRaises(ValueError):
            verify_fade([a]*72, fps=24)

    def test_nine_frame_blend_can_cross_file_boundary_but_a_cut_fails(self):
        from lite_overlay import verify_fade
        a = 128+round(.4392*88-.3989*217-.0403*186)
        b = 128+round(.4392*249-.3989*121-.0403*109)
        values = [a]*29+[round(a+i*(b-a)/9) for i in range(10)]+[b]*51
        self.assertEqual(verify_fade(values)["first"], 29)
        for wrong in (values[:-1], [a]*35+[b]*55, list(reversed(values)), [a]*90):
            with self.assertRaises(ValueError):
                verify_fade(wrong)
