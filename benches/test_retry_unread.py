"""Conservation checks for snapshots of the next unread mixer block."""
import unittest

from linux_encoder import retry_phases

PHASE = ("Encoder retry phases: recovered slot 12, elapsed 10000000 ns, budget 100000000 ns, "
         "1 waits, 1 polls, 0 signals, vacancy 8000000 ns, audio 1000000 ns (lock 0, drain 0), "
         "system 1 packets 0 gaps, microphone 1 packets 0 gaps, crossed none")
ROW = ("Encoder retry unread: recovered slot 12, system ready 480 to 240, gained 0, expired 240, "
       "invalidated 0, microphone ready 0 to 480, gained 480, expired 0, invalidated 0")


class Unread(unittest.TestCase):
    def test_both_inputs_and_legacy(self):
        phase = retry_phases(ROW + "\n" + PHASE, 60)["recovered"]
        self.assertEqual(phase["unread"]["system"]["expired"], 240)
        self.assertEqual(phase["unread"]["microphone"]["gained"], 480)
        self.assertNotIn("unread", retry_phases(PHASE, 60)["recovered"])

    def test_timeout(self):
        phase = PHASE.replace("recovered", "timeout").replace("elapsed 10000000", "elapsed 101000000")
        text = "\n".join([ROW.replace("recovered", "timeout"), phase.replace("crossed none", "crossed retry"),
                          "missed the 100 ms playout limit by 1.000 ms."])
        result = retry_phases(text, 60, interrupted={"reason": "encoder_queue"})
        self.assertEqual(result["timeout"]["unread"]["system"]["before"], 480)

    def test_bad_pairings(self):
        for text in (ROW, ROW + "\n" + ROW + "\n" + PHASE, ROW + "\n" + PHASE.replace("12", "13"),
                     ROW.replace("recovered", "timeout") + "\n" + PHASE, ROW[:-1] + "\n" + PHASE):
            with self.subTest(text=text), self.assertRaises(ValueError):
                retry_phases(text, 60)

    def test_impossible_changes(self):
        text = ROW + "\n" + PHASE
        for old, new in (("system 1", "system 0"), ("microphone 1", "microphone 0"),
                         ("expired 240", "expired 239"), ("480 to 240", "481 to 241"),
                         ("0 to 480, gained 480", "0 to 481, gained 481"),
                         ("gained 0, expired 240", "gained 1, expired 241")):
            with self.subTest(new=new), self.assertRaises(ValueError):
                retry_phases(text.replace(old, new), 60)
