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
    def test_nine_frame_blend_can_cross_file_boundary_but_a_cut_fails(self):
        from lite_overlay import verify_fade
        a = 128+round(.4392*88-.3989*217-.0403*186)
        b = 128+round(.4392*249-.3989*121-.0403*109)
        values = [a]*29+[round(a+i*(b-a)/9) for i in range(10)]+[b]*51
        self.assertEqual(verify_fade(values)["first"], 29)
        for wrong in (values[:-1], [a]*35+[b]*55, list(reversed(values)), [a]*90):
            with self.assertRaises(ValueError):
                verify_fade(wrong)
