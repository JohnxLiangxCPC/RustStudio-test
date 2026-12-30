import unittest

from lite_callback_windows import compare, frame_clock


def fixture():
    windows = [dict(start=480*i, frames=480, offset_ns=i*10_000_000, elapsed_ns=10_000_000,
                    wait_ns=i*13_000_000, missing=[240, 0, 0], edges=0, xruns=None)
               for i in range(2)]
    gap = dict(start=240, frames=480, overlap=480, callback=1, delivery=1,
               callback_ns=[15_100_000, 15_100_002], delivery_lag_ns=200)
    return dict(windows=windows, skipped=0, loss_spans=dict(system=[[240, 720]], microphone=[]),
                events=[dict(edge=4, kind="boundary", start=240, frames=480,
                             xruns=[2, 0], missing=[480, 0, 0])],
                groups=dict(boundary=dict(edges=1, xruns=[2, 0]), within=dict(edges=0, xruns=[0, 0])),
                callbacks=dict(system=dict(omitted=0, gaps=[gap]), microphone=dict(omitted=0, gaps=[])))


class RecoveryClockTests(unittest.TestCase):
    def test_full_match_with_deferred_worker_wait(self):
        row, = compare(fixture())
        self.assertEqual(row["status"], "matched")
        self.assertEqual((row["onset"], row["recovery"], row["callback"], row["delivery"]), (0, 1, 1, 1))
        self.assertTrue(row["rising"])
        self.assertEqual(row["callback_minus_recovery_ns"], [79_166, 100_002])
        self.assertEqual(row["sample_wait_ns"], 13_000_000)
        self.assertGreater(row["sample_wait_ns"], row["sample_elapsed_ns"])

    def test_callback_bracket_crosses_a_read_and_delivery_does_not(self):
        mix = fixture()
        gap = mix["callbacks"]["system"]["gaps"][0]
        gap.update(callback_ns=[9_999_999, 10_000_000], callback=None)
        row, = compare(mix)
        self.assertIsNone(row["sample_wait_ns"])
        self.assertEqual(row["delivery"], 1)
        self.assertEqual(row["callback_minus_recovery_ns"], [-5_020_835, -5_000_000])

    def test_never_pick_an_arbitrary_raw_gap_or_unknown_clock(self):
        mix = fixture()
        gaps = mix["callbacks"]["system"]["gaps"]
        def status():
            row, = compare(mix)
            return row["status"]
        gaps.append(gaps[0].copy())
        self.assertEqual(status(), "ambiguous")
        gaps.pop()
        gaps[0].update(start=230, frames=490)
        self.assertEqual(status(), "partial")
        gaps[0] = dict(start=240, frames=480, overlap=480, callback=None, delivery=None)
        self.assertEqual(status(), "no_clock")
        gaps[0].update(start=720, overlap=0)
        self.assertEqual(status(), "no_raw_gap")

    def test_incomplete_observation_never_implies_a_return(self):
        mix = fixture()
        mix["loss_spans"]["system"][0][1] = 960
        mix["windows"][1]["missing"][0] = 480
        row, = compare(mix)
        self.assertEqual(row["status"], "cut_off")
        self.assertNotIn("callback_minus_recovery_ns", row)

    def test_every_sample_constrains_the_same_frame_clock(self):
        windows = fixture()["windows"]
        windows[1].update(offset_ns=10_010_000, elapsed_ns=9_990_000)
        self.assertEqual(frame_clock(windows), (480_000_000, 999_999_999))
        windows[1]["offset_ns"] += 11_000
        with self.assertRaisesRegex(ValueError, "mix clock"):
            frame_clock(windows)

    def test_reject_mislabeled_windows_missing_trace_and_bad_overlap(self):
        for bad in (dict(callback=0), dict(delivery=None), dict(delivery_lag_ns=-1),
                    dict(callback_ns=[80, 79]), dict(overlap=0)):
            mix = fixture()
            mix["callbacks"]["system"]["gaps"][0].update(bad)
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                list(compare(mix))
        mix = fixture()
        mix["callbacks"]["system"]["omitted"] = 1
        with self.assertRaisesRegex(ValueError, "incomplete"):
            list(compare(mix))
        del mix["callbacks"]
        with self.assertRaisesRegex(ValueError, "required"):
            list(compare(mix))
