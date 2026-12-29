"""The paired comparison must preserve overlapping losses and clock attribution."""
import unittest

from cut_pressure import blocks, cases
from cut_pressure_report import report, unpinned_report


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

    def unpinned_lines(self):
        rows = []
        for quantum, group in blocks(None, True):
            for rate, event, edit, full, load, _ in group:
                saved = 46400 if event == "hide" else 94400
                mixed = saved + 1600 + (9600 if rate == 30 else 4800)
                lost = 4 if load else 0
                rows.append(
                    f"UNPINNED {rate} {event} {edit} {int(full)} {int(load)} allowed=2 "
                    f"encoded={30*load} load_us={8000*load} mix={mixed} packets=180/180 "
                    f"jumps=0/0 missing={lost}/{lost}/{lost} cycles=180 xruns=0/0 "
                    f"wall_us=1000000 cpu_us=600 wait_us={1+5*load+full} slices=100 "
                    f"retained={saved}/0/0/0 energy=" + "/".join(["0"]*16)
                    + " recovery=0/0/0/0/0 playback=" + "/".join(["0"]*18)
                    + f" first=0/0/0/0/0/0/0/0 quantum={quantum} batch={'a'*32} index={len(rows)}")
        return rows

    def test_unpinned_scope_and_comparison(self):
        rows = self.unpinned_lines()
        summary = unpinned_report(reversed(rows))
        self.assertEqual([(r["quantum"], r["queued"]) for r in summary],
                         [(128, 0), (128, 12), (256, 0), (256, 12)])
        for group in summary:
            self.assertEqual((group["longer"], group["shorter"], group["median_delta_us"]), (8, 0, 5))
            self.assertEqual(group["baseline"]["encoded"], 0)
            self.assertEqual(group["load"]["encoded"], 240)
            self.assertEqual(group["load"]["later_missing"], 32)
            self.assertEqual(group["load"]["saved_missing"], 0)
        with self.assertRaises(ValueError):
            report(rows)

    def test_unpinned_reject_mispaired_or_incomplete_data(self):
        rows = self.unpinned_lines()
        for old, new in [("encoded=0", "encoded=1"), ("encoded=30", "encoded=0"),
                         ("load_us=8000", "load_us=0"), ("allowed=2", "allowed=3"),
                         ("allowed=2", "allowed=1"), ("index=0", "index=1"),
                         ("quantum=128", "quantum=256"), ("batch=a", "batch=b")]:
            changed = rows.copy()
            i = next(i for i, row in enumerate(rows) if old in row)
            changed[i] = changed[i].replace(old, new)
            with self.subTest(old=old, new=new), self.assertRaises(ValueError):
                unpinned_report(changed)
        for invalid in (rows[:-1], rows + rows[:1], self.lines):
            with self.assertRaises(ValueError):
                unpinned_report(invalid)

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

    def test_energy_is_weighted_by_confirmed_samples_only(self):
        rows = []
        for line in self.lines:
            saved = 46400 if "hide" in line else 94400
            lost = 10 if "hide" in line else 90
            power = lost * (10**9 if lost == 10 else 0)
            values = [0]*14+[power, power//4]
            rows.append(line+f" retained={saved-lost}/0/0/{lost} energy="+"/".join(map(str, values)))
        levels = report(rows)["empty"]["shared"]["levels"]
        self.assertEqual(levels["both_missing"], [400, 0, 0, 0.316228, 0.158114])
        self.assertNotIn("mic_missing", levels)
        self.assertEqual(levels["both_present"][0], 8*70400-400)
        for invalid in (self.lines[0], rows[0].replace("46390", "46389"),
                        rows[0].replace("46390/0/0/10", "46299/0/0/101"),
                        rows[0].replace("energy=0", "energy=0/1"),
                        rows[0].replace("0/0/10000000000", "1/0/10000000000")):
            with self.assertRaises(ValueError):
                report([invalid]+rows[1:])

    def test_same_take_level_and_unpublished_loss(self):
        with self.assertRaisesRegex(ValueError, "decoded audio coverage"):
            report(self.lines, publication=True)
        rows = []
        for line in self.lines:
            count = 46400 if "hide" in line else 94400
            lost = 0 if "hide" in line else 100
            valid = count - lost
            # Decoded left RMS is 0.2 during a shared loss and 0.4 at full
            # coverage. Right has no measurable reference and must be skipped.
            power = [0, 0, valid*160000000, 0]+[0]*10+[lost*40000000, 0]
            rows.append(line+f" retained={valid}/0/0/{lost} energy="+"/".join(map(str, power)))
        group = report(rows, publication=True)["shared"]
        self.assertEqual((group["with_saved_loss"], group["only_later_loss"]), (8, 8))
        self.assertEqual((group["saved_missing"], group["saved_shared"]), (800, 800))
        self.assertEqual((group["later_missing"], group["later_shared"]), (5600, 800))
        self.assertEqual(group["median_decoded_fraction"], [0.5, None])
        self.assertEqual(group["compared"], [8, 0])
        silent = [row.replace("/4000000000/0", "/0/0") for row in rows]
        self.assertEqual(report(silent, publication=True)["shared"]["median_decoded_fraction"], [0, None])

    def test_first_jump_is_counted_once_per_route(self):
        rows = [s+" first=0/100/10/0/200/0/0/0" for s in self.lines]
        self.assertEqual(report(rows)["first_jumps"],
                         [dict(observed=32, frames=[0, 3200, 320, 0]),
                          dict(observed=32, frames=[6400, 0, 0, 0])])
        for extra in ("", " first=0/0/0/0/200/0/0/0", " first=0/96/0/0/200/0/0/0",
                      " first=0/46401/0/0/200/0/0/0", " first=1/100/1/0/200/0/0/0"):
            with self.assertRaises(ValueError):
                report([self.lines[0]+extra]+rows[1:])

    def test_only_stable_published_recoveries_count(self):
        zero = "/".join(["0"]*16)
        rows = []
        for line in self.lines:
            saved = 46400 if "hide" in line else 94400
            rows.append(line+f" retained={saved-100}/0/0/100 energy={zero} "
                        "recovery=2/2/120/100/0 playback=" + "/".join(["0"]*18))
        self.assertEqual(report(rows)["full"]["shared"]["affected"], 8)
        for field in ("2/0/0/0/0", "2/2/90/45/0", "2/2/120/121/0", "2/2/120/100/1",
                      "2/2/45600/45000/0", "0/0/0/0/0", "2/2/120/30/0"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                report([rows[0].replace("2/2/120/100/0", field)] + rows[1:])
        for bad in (rows[0].split(" recovery=")[0], rows[0][:-1]+"1"):
            with self.assertRaises(ValueError):
                report([bad]+rows[1:])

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
