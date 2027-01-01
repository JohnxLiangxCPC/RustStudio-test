import unittest

from probe_continuity import interruptions, summarize


def report(missing, shared):
    body = []
    for name in ("system", "microphone"):
        body.extend([
            f"{name}: {240000-missing}/240000 aligned frames, missing {missing}, "
            f"missing runs {int(bool(missing))}, longest {missing} frames",
            f"{name} missing frames: expired 0, holes {missing}, underrun 0",
            f"{name} input: 500 packets, forward gaps 0, widest 0 frames,",
            f"{name} packet sizes: 240000 raw frames, 0 rejected frames,",
            f"{name} clock coverage: 240000 accepted frames, 192000 measured, 0 interrupted, 48000 pending",
            f"{name} clock: 4 windows, 192000 input frames over 192000 ticks, "
            "mean +0.00 ppm, min +0.00 ppm, max +0.00 ppm, outside correction limit 0",
        ])
    return "\n".join([*body, f"Both inputs missing: {shared} stereo frames"])


class ContinuityTests(unittest.TestCase):
    def test_intersection(self):
        self.assertTrue(summarize(report(0, 0), 5)["continuous"])
        result = summarize(report(960, 480), 5)
        self.assertFalse(result["continuous"])
        self.assertEqual(result["either"], 1440)
        self.assertEqual(result["system"]["clock"]["mean_ppm"], 0)

    def test_unmeasured(self):
        text = report(0, 0).replace("192000 measured, 0 interrupted", "0 measured, 192000 interrupted")
        text = "\n".join(line.split(":")[0] + ": unavailable" if " clock: " in line else line
                         for line in text.splitlines())
        self.assertIsNone(summarize(text, 5)["microphone"]["clock"])

    def test_inconsistent(self):
        for text in (report(0, 1), report(200000, 1), report(0, 0).replace("0 rejected", "1 rejected"),
                     report(64, 0).replace("64, underrun", "63, underrun"),
                     report(0, 0).replace("192000 input", "180000 input")):
            with self.assertRaises(ValueError):
                summarize(text, 5)


def counters(closed, pending, total, longest):
    return (f"Mix interruptions (10 ms return): {closed} confirmed, {pending} unconfirmed, "
            f"wait {total} frames total, {longest} frames longest")


class InterruptionTests(unittest.TestCase):
    def test_distinguish_old_reports_and_unconfirmed_returns(self):
        text = report(1, 1)
        self.assertNotIn("interruptions", summarize(text, 5))
        result = summarize(text + "\n" + counters(0, 1, 0, 0), 5)
        self.assertEqual(result["interruptions"]["unconfirmed"], 1)
        self.assertFalse(result["continuous"])

    def test_independent_replay_at_exact_window_threshold(self):
        spans = [(0, 1), (480, 481), (961, 962), (1442, 1443)]
        text = counters(2, 1, 482, 481)
        result = interruptions(text, 1922, 4, spans)
        self.assertEqual(result["wait_frames"], 482)
        with self.assertRaisesRegex(ValueError, "source intervals"):
            interruptions(text, 1923, 4, spans)
        with self.assertRaisesRegex(ValueError, "source intervals"):
            interruptions(counters(2, 1, 481, 480), 1922, 4, spans)

    def test_short_coverage_is_confined_to_completed_waits(self):
        spans = [(0, 1), (480, 481), (961, 962), (970, 971)]
        base = counters(1, 1, 481, 481)
        line = "\nMix brief returns in confirmed waits: 479 frames"
        self.assertNotIn("brief_frames", interruptions(base, 1200, 4, spans))
        self.assertEqual(interruptions(base+line, 1200, 4, spans)["brief_frames"], 479)
        # With only totals, a third confirmed missing frame would also fit.
        with self.assertRaisesRegex(ValueError, "source intervals"):
            interruptions(base+line.replace("479", "478"), 1200, 4, spans)

    def test_reject_orphan_duplicate_and_inconsistent_brief_counts(self):
        line = "\nMix brief returns in confirmed waits: 1 frames"
        base = counters(1, 0, 3, 3)
        self.assertEqual(interruptions(base+line, 483, 2)["brief_frames"], 1)
        for bad in (line, base+line*2, base+line[:-1], base+line.replace("1", "0"),
                    base+line.replace("1", "2"), counters(0, 1, 0, 0)+line):
            with self.assertRaises(ValueError):
                interruptions(bad, 1000, 2)

    def test_verify_longest_recovered_wait_across_sources_and_ties(self):
        base = report(2, 2).replace("missing runs 1, longest 2", "missing runs 2, longest 1")
        prefix = (base + "\n" + counters(2, 0, 2, 1) +
                  "\nMix brief returns in confirmed waits: 0 frames")
        where = ("\nLongest recovered wait in full mix at 48 kHz: start frame 40, "
                 "stable from frame 41, 1 missing, 0 briefly complete")
        ranges = "".join(f"\n{k} mix losses: unavailable\n{k} mix ranges: 2 spans"
                         f"\n{k} mix range: 40 for 1 frames\n{k} mix range: 780 for 1 frames"
                         for k in ("system", "microphone"))
        values = summarize(prefix+where+ranges, 5)["interruptions"]
        self.assertTrue(values["verified_ranges"])
        self.assertEqual(values["longest_wait"]["start"], 40)
        self.assertFalse(summarize(prefix+where, 5)["interruptions"]["verified_ranges"])
        with self.assertRaisesRegex(ValueError, "source intervals"):
            summarize(prefix+where.replace("40,", "780,").replace("41,", "781,")+ranges, 5)
        for bad in (where+where, where[:-2], where.replace("41,", "42,"),
                    where.replace("40,", "239520,").replace("41,", "239521,")):
            with self.assertRaisesRegex(ValueError, "wait location"):
                summarize(prefix+bad, 5)
        with self.assertRaises(ValueError):
            summarize(report(0, 0)+where, 5)

    def test_recovered_sources_only_count_the_selected_wait(self):
        base = report(4, 1)
        base = base.replace("microphone: 239996/240000 aligned frames, missing 4, missing runs 1, longest 4",
                            "microphone: 239996/240000 aligned frames, missing 4, missing runs 2, longest 2")
        text = (base + "\n" + counters(2, 0, 7, 5) + "\nMix brief returns in confirmed waits: 0 frames"
                "\nLongest recovered wait in full mix at 48 kHz: start frame 5, "
                "stable from frame 10, 5 missing, 0 briefly complete")
        sources = "\nRecovered wait loss at 48 kHz: 3 system only, 1 microphone only, 1 both missing"
        ranges = ("\nsystem mix losses: unavailable\nsystem mix ranges: 1 spans\nsystem mix range: 5 for 4 frames"
                  "\nmicrophone mix losses: unavailable\nmicrophone mix ranges: 2 spans"
                  "\nmicrophone mix range: 8 for 2 frames\nmicrophone mix range: 490 for 2 frames")
        zeros = ("\nStable return leading zeros before gain (first 480 frames): "
                 "system left 1, right 0, microphone left 479, right 480")
        self.assertEqual(summarize(text+sources+zeros+ranges, 5)["interruptions"]["return_zeros"],
                         [[1, 0], [479, 480]])
        for bad in (zeros, sources+zeros+zeros, sources+zeros[:-1]+"1", sources+zeros.replace("left 1", "1")):
            with self.assertRaisesRegex(ValueError, "stable return zeros"):
                summarize(text+bad+ranges, 5)
        returns = "\nContinuous coverage after last miss in this wait (48 kHz mix frame): system 9, microphone 10"
        values = summarize(text+sources+returns+zeros+ranges, 5)["interruptions"]
        self.assertEqual(values["input_returns"], dict(system=9, microphone=10))
        for bad in (returns+returns, returns.replace("9,", "uninterrupted,"), returns.replace("9,", "8,"),
                    returns.replace("9,", "10,"), returns.replace("10", "9")):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "per-input return"):
                summarize(text+sources+bad+ranges, 5)
        with self.assertRaisesRegex(ValueError, "per-input return"):
            summarize(text+returns, 5)
        values = summarize(text+sources+ranges, 5)["interruptions"]
        self.assertNotIn("input_returns", values)
        self.assertEqual(values["wait_sources"], dict(system=3, microphone=1, both=1))
        self.assertTrue(values["verified_ranges"])
        swapped = sources.replace("3 system", "1 system").replace("1 microphone", "3 microphone")
        self.assertFalse(summarize(text+swapped, 5)["interruptions"]["verified_ranges"])
        with self.assertRaisesRegex(ValueError, "source intervals"):
            summarize(text+swapped+ranges, 5)
        for invalid in (sources+sources, sources[:-1], sources.replace("3 system", "2 system"),
                        sources.replace("3 system", "2 system").replace("1 both", "2 both")):
            with self.assertRaises(ValueError):
                summarize(text+invalid, 5)
        with self.assertRaises(ValueError):
            summarize(base+sources, 5)

    def test_save_hour_end_with_one_complete_confirmation_window(self):
        from audio_probe_report import saved_mix_losses

        end = 3600*48000 - 480
        text = (counters(1, 0, 384, 384)+"\nMix brief returns in confirmed waits: 128 frames"
                f"\nLongest recovered wait in full mix at 48 kHz: start frame {end-384}, "
                f"stable from frame {end}, 256 missing, 128 briefly complete"
                "\nRecovered wait loss at 48 kHz: 128 system only, 0 microphone only, 128 both missing"
                f"\nContinuous coverage after last miss in this wait (48 kHz mix frame): system {end}, "
                f"microphone {end-256}")
        ranges = (f"\nsystem mix losses: 2 spans\nsystem mix loss: {end-384} for 128 frames, observed"
                  f"\nsystem mix loss: {end-128} for 128 frames, unseen"
                  f"\nmicrophone mix losses: 1 spans\nmicrophone mix loss: {end-384} for 128 frames, unseen")

        def read(data, host=False):
            result = dict(mixed_frames=end+480, both_missing=128, system=dict(missing=256, longest_gap=128),
                          microphone=dict(missing=128, longest_gap=128))
            saved_mix_losses(data, result, host=host, gap=None)
            return result

        saved = read(text+ranges)
        self.assertTrue(saved["interruptions"]["verified_ranges"])
        self.assertEqual(saved["interruptions"]["input_returns"], dict(system=end, microphone=end-256))
        self.assertEqual(saved["system"]["mix_losses"]["observed"], 128)
        self.assertFalse(read(text)["interruptions"]["verified_ranges"])
        partial = ranges.split("\nmicrophone")[0]+"\nmicrophone mix losses: unavailable"
        self.assertFalse(read(text+partial)["interruptions"]["verified_ranges"])
        mic_only = "\nsystem mix losses: unavailable\nmicrophone" + ranges.split("\nmicrophone", 1)[1]
        with self.assertRaisesRegex(ValueError, "source intervals"):
            read(text.replace(str(end-256), str(end-255))+mic_only)
        self.assertNotIn("interruptions", read(ranges))
        with self.assertRaisesRegex(ValueError, "host mix"):
            read(text+ranges, host=True)
        with self.assertRaisesRegex(ValueError, "source intervals"):
            read(text.replace(str(end-256), str(end-255))+ranges)

    def test_recovery_without_an_outage_on_the_other_input(self):
        text = (counters(1, 0, 128, 128)+"\nMix brief returns in confirmed waits: 0 frames"
                "\nLongest recovered wait in full mix at 48 kHz: start frame 0, "
                "stable from frame 128, 128 missing, 0 briefly complete"
                "\nRecovered wait loss at 48 kHz: 0 system only, 128 microphone only, 0 both missing"
                "\nContinuous coverage after last miss in this wait (48 kHz mix frame): "
                "system uninterrupted, microphone 128")
        self.assertEqual(interruptions(text, 608, 128)["input_returns"], dict(system=None, microphone=128))
        with self.assertRaisesRegex(ValueError, "per-input return"):
            interruptions(text.replace("uninterrupted", "0"), 608, 128)

    def test_short_complete_run_belongs_to_the_peak(self):
        text = (counters(1, 0, 481, 481)+"\nMix brief returns in confirmed waits: 479 frames"
                "\nLongest recovered wait in full mix at 48 kHz: start frame 3, "
                "stable from frame 484, 2 missing, 479 briefly complete")
        result = interruptions(text, 964, 2, [(3, 4), (483, 484)])
        self.assertEqual(result["longest_wait"], dict(start=3, end=484, missing=2, brief=479))
        with self.assertRaises(ValueError):
            interruptions(text.replace("2 missing, 479", "3 missing, 478"), 964, 2)

    def test_reject_impossible_and_ambiguous_reports(self):
        good = counters(1, 0, 2, 2)
        for text in [good + "\n" + good, good[:-1], counters(0, 2, 0, 0),
                     counters(1, 0, 1, 1), counters(1, 0, 482, 482),
                     counters(2, 0, 2, 2), counters(0, 1, 1, 0)]:
            with self.subTest(text=text), self.assertRaises(ValueError):
                interruptions(text, 48000, 2)
        with self.assertRaises(ValueError):
            interruptions(good, 481, 2)
