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
