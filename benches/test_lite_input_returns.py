from unittest import TestCase

from lite_input_returns import COVERAGE, LOCATION, longest, verify


class InputReturns(TestCase):
    def test_two_short_losses_around_a_single_complete_packet(self):
        text = ("Private missing system: 1440 frames, 2 runs 352+128 608+128\n"
                "Private missing microphone: 1440 frames, 1 runs 352+128\n"
                + LOCATION + "start frame 352, stable from frame 736, 256 missing, 128 briefly complete\n"
                + COVERAGE + "system 736, microphone 480")
        self.assertEqual(verify(text, 1600)["inputs"], [736, 480])
        for a, b in (("microphone 480", "microphone 736"), ("system 736", "system uninterrupted"),
                     ("608+128", "607+128"), ("480", "481"), ("128 briefly", "127 briefly")):
            with self.subTest(a=a), self.assertRaises(ValueError):
                verify(text.replace(a, b), 1600)
        for bad in (text+"\n"+text.splitlines()[-1], "\n".join(text.splitlines()[1:])):
            with self.assertRaises(ValueError):
                verify(bad, 1600)

    def test_alternating_inputs_and_shorter_overlapping_runs(self):
        self.assertEqual(longest([[(1, 65), (97, 111)], [(64, 98)]], 591),
                         dict(start=1, end=111, missing=110, brief=0, inputs=[111, 98]))
        self.assertIsNone(longest([[(1, 65), (97, 111)], [(64, 98)]], 590))

    def test_first_tie_at_exact_confirmation_excludes_an_open_tail(self):
        runs = [[(0, 10), (980, 1460)], [(490, 500)]]
        self.assertEqual(longest(runs, 1500)["inputs"], [10, None])
        self.assertEqual(longest([[(0, 10)], [(489, 500)]], 980)["inputs"], [10, 500])

    def test_uninterrupted_and_unconfirmed_are_distinct(self):
        text = ("Private missing system: 960 frames, 0 runs\n"
                "Private missing microphone: 960 frames, 1 runs 0+480\n"
                + LOCATION + "start frame 0, stable from frame 480, 480 missing, 0 briefly complete\n"
                + COVERAGE + "system uninterrupted, microphone 480")
        self.assertEqual(verify(text, 960)["inputs"], [None, 480])
        partial = text.replace("0+480", "0+481")
        with self.assertRaisesRegex(ValueError, "unconfirmed"):
            verify(partial, 960)
        self.assertIsNone(verify("\n".join(partial.splitlines()[:2]), 960))
