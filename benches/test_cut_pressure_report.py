"""The paired comparison must preserve overlapping losses and clock attribution."""
import unittest

from cut_pressure import cases
from cut_pressure_report import report


class PairedCuts(unittest.TestCase):
    def setUp(self):
        self.lines = []
        for fps, event, edit, full, shared, cpu in cases():
            mix = (48000 if event == "hide" else 96000) + (9600 if fps == 30 else 4800)
            self.lines.append(
                f"MATCH {fps} {event} {edit} {int(full)} {int(shared)} "
                f"cpus={cpu}/{cpu if shared else 1-cpu} encoded=27 load_us=1000 mix={mix} "
                f"packets=112/110 jumps=1/3 missing=200/300/100 cycles=100 xruns=4/1 "
                f"wall_us=2500000 cpu_us=6000 wait_us={1+2*shared+full} slices=230")

    def test_paired_delta_and_union(self):
        summary = report(reversed(self.lines))
        self.assertIsNone(summary.pop("quantum"))
        for group in summary.values():
            self.assertEqual((group["longer_shared_wait"], group["median_delta_us"]), (8, 2))
            for arm in ("shared", "separate"):
                self.assertEqual(group[arm]["missing"], 3200)
                self.assertEqual(group[arm]["both"], 800)
                self.assertEqual(group[arm]["xruns"], [32, 8])
                self.assertEqual(group[arm]["jumps"], [8, 24])
                self.assertEqual(group[arm]["mixed"], 633600)

    def test_first_jump_is_counted_once_per_route(self):
        rows = [s+" first=0/100/10/0/200/0/0/0" for s in self.lines]
        self.assertEqual(report(rows)["first_jumps"],
                         [dict(observed=32, frames=[0, 3200, 320, 0]),
                          dict(observed=32, frames=[6400, 0, 0, 0])])
        for extra in ("", " first=0/0/0/0/200/0/0/0", " first=0/96/0/0/200/0/0/0",
                      " first=0/46401/0/0/200/0/0/0", " first=1/100/1/0/200/0/0/0"):
            with self.assertRaises(ValueError):
                report([self.lines[0]+extra]+rows[1:])

    def test_no_pooling_of_mixed_periods(self):
        lines = [s+" quantum=256" for s in self.lines]
        self.assertEqual(report(lines)["quantum"], 256)
        for extra in ("", " quantum=128", " quantum=255"):
            with self.assertRaises(ValueError):
                report([self.lines[0]+extra]+lines[1:])

    def test_only_complete_matched_quartets(self):
        with self.assertRaises(ValueError):
            report(self.lines[1:])
        with self.assertRaises(ValueError):
            report(self.lines + self.lines[:1])
        for old, new in (("cpus=0/1", "cpus=1/0"), ("cpus=0/1", "cpus=0/0"),
                         ("mix=57600", "mix=52800"), ("load_us=1000", "load_us=0"),
                         ("encoded=27", "encoded=0"), ("wait_us=1", "wait_us=1 wait_us=1"),
                         ("jumps=1/3", "jumps=112/3"), ("200/300/100", "200/300/201"),
                         ("xruns=4/1", "xruns=4"), ("slices=230", "slices=-1")):
            self.assertIn(old, self.lines[0])
            with self.subTest(old=old), self.assertRaises(ValueError):
                report([self.lines[0].replace(old, new)] + self.lines[1:])


if __name__ == "__main__":
    unittest.main()
