"""Reconstruct per-minute rates using decoded duration and raw saved counts."""
import unittest

from lite_compare import check, single_worker_rates, worker_rates


class PacketDuration(unittest.TestCase):
    def test_slice_retry_checks_both_workers_against_the_unchanged_leader(self):
        from lite_compare import check_slices
        from capture_slice import SHORT_NS
        default = dict(worker_ns=2100000, leader_ns=2100000)
        short = dict(default, worker_ns=SHORT_NS)
        check_slices([default, default], retried=True)
        check_slices([default, short], retried=False)
        for first, second, retried in ((short, default, True), (default, short, True),
                                       (default, default, False), (default, dict(default, leader_ns=2100001), True),
                                       (dict(short, leader_ns=SHORT_NS), short, False)):
            with self.subTest(first=first, second=second, retried=retried), self.assertRaises(ValueError):
                check_slices([first, second], retried=retried)

    def test_latency_tip_needs_the_same_affected_input_in_both_takes(self):
        from lite_compare import check_latency_tip, run
        pair = [dict(packets=["128", "256"], holes=[3, 0, 0]),
                dict(packets=["128", "256"], holes=[0, 3, 0])]
        none = "Lite latency tip none\n"
        self.assertFalse(check_latency_tip(none, pair, 1024))
        pair[1]["holes"][0] = 1
        with self.assertRaises(ValueError):
            check_latency_tip(none, pair, 1024)
        pair[1]["packets"][0] = "128–256"
        self.assertFalse(check_latency_tip(none, pair, 1024))
        for options in (dict(second_request=960), dict(second_request=1024, uninterrupted=True),
                        dict(second_request=2048, hold_second=True)):
            with self.assertRaises(ValueError):
                run(".", ".", 512, pause_latency=True, **options)

    def test_slice_retry_excludes_other_changes(self):
        from lite_compare import run
        from unittest.mock import patch
        with patch("pipewire_retry_recording.trial") as trial:
            for option in (dict(short_second=True), dict(retry_between=True), dict(repeat_period=128),
                           dict(hold_second=True), dict(second_request=1024), dict(pin_first=True)):
                with self.subTest(option=option), self.assertRaises(ValueError):
                    run(".", ".", 512, retry_slice=True, **option)
            trial.assert_not_called()
            self.assertTrue(run(".", ".", 512, retry_slice=True)["retry_slice"])
            trial.assert_called_once()

    def test_short_slice_tip_tracks_distinct_duration_and_rounded_rates(self):
        from lite_compare import check_slice_tip, run
        pair = [dict(packets=["128", "128"], holes=[16, 16, 16], decoded=dict(pictures=30)),
                dict(packets=["128", "128"], holes=[32, 32, 0], decoded=dict(pictures=60))]
        tip = ("Lite slice tip Saved buffer gaps rose from 20.00 to 40.00 ms/min with the short time slice on. "
               "Try turning it off for another take under similar load.\n")
        self.assertTrue(check_slice_tip(tip, pair))
        no_tip = "Lite slice tip none\n"
        for bad in ("", tip*2, no_tip, tip.replace("40.00", "80.00")):
            with self.assertRaises(ValueError):
                check_slice_tip(bad, pair)
        self.assertFalse(check_slice_tip(no_tip, pair[::-1]))
        pair[1]["holes"][2] = 32
        self.assertFalse(check_slice_tip(no_tip, pair))
        pair[0]["decoded"]["pictures"] = 300000
        pair[1]["decoded"]["pictures"] = 300000
        self.assertFalse(check_slice_tip(no_tip, pair))
        with self.assertRaises(ValueError):
            run(".", ".", 128, pause_short=True)
        with self.assertRaises(ValueError):
            run(".", ".", 128, short_second=True, pause_short=True, uninterrupted=True)

    def test_short_slice_compares_inputs_independently_of_increased_overlap(self):
        from lite_compare import check_slice_tip
        pair = [dict(packets=["128", "128"], holes=[16, 16, 0], decoded=dict(pictures=30)),
                dict(packets=["128", "128"], decoded=dict(pictures=60))]
        for holes, detail in (([32, 48, 32], "Mic gaps rose from 20.00 to 30.00 ms/min"),
                              ([48, 32, 32], "System audio gaps rose from 20.00 to 30.00 ms/min"),
                              ([48, 48, 32], "Gap rates rose on both inputs")):
            pair[1]["holes"] = holes
            tip = (f"Lite slice tip {detail} with the short time slice on. "
                   "Compare both inputs before keeping this setting.\n")
            self.assertTrue(check_slice_tip(tip, pair))
            with self.assertRaises(ValueError):
                check_slice_tip("Lite slice tip none\n", pair)
        pair[1]["packets"][0] = "256"
        self.assertFalse(check_slice_tip("Lite slice tip none\n", pair))

    def test_fixed_hint_requires_published_holes_on_the_short_input(self):
        from lite_compare import fixed_short_suggestions
        for holes, packets, mask in (([0, 128], ["128", "128"], 2),
                                     ([128, 0], ["512", "128"], 1),
                                     ([128, 128], ["128", "512"], 3),
                                     ([128, 128], ["128–512", "960"], 0)):
            takes = [dict(holes=holes, packets=packets) for _ in range(2)]
            text = f"Lite fixed short suggestion 0\nLite fixed short suggestion {mask}\n"
            fixed_short_suggestions(text, takes, (False, True), 960)
            self.assertEqual([t["fixed_short_tip"] for t in takes], [0, mask])
            for bad in ("", text*2, text.replace(f" {mask}\n", f" {mask ^ 1}\n")):
                with self.assertRaises(ValueError):
                    fixed_short_suggestions(bad, takes, (False, True), 960)

    def test_fixed_packets_compare_changed_input_or_combined_rates(self):
        from lite_compare import packet_report
        sizes = [("128", "128")]*4
        counts = [48000, 96000]
        inputs = [("128", "128", "128")]*2
        raw = ("Lite recording scheduling 1000000000 10000000 3000000\n"
               "Lite recording scheduling 2000000000 20000000 2000000\n")
        delta = "Lite comparison After preview  ·  Audio thread CPU unchanged  ·  Runnable wait down 2.00 ms/s\n"
        self.assertEqual(packet_report(raw+delta, sizes, counts, inputs), raw)
        with self.assertRaises(ValueError):
            packet_report(raw, sizes, counts, inputs)
        # Equal combined rate with a different distribution of lost samples.
        for sample in (("128", "128", "0"), ("256", "255", "255"), ("255", "256", "255")):
            inputs[1] = sample
            self.assertEqual(packet_report(raw+delta, sizes, counts, inputs), raw)
            with self.assertRaises(ValueError):
                packet_report(raw, sizes, counts, inputs)
        inputs[1] = ("256", "256", "256")
        self.assertEqual(packet_report(raw, sizes, counts, inputs), raw)

    def test_duration_and_wait_come_from_observed_inputs(self):
        from lite_compare import packet_report
        packets = [("128", "128")]*2+[("256", "256")]*2
        raw = ("Lite recording scheduling 1000000000 10000000 3000000\n"
               "Lite recording scheduling 2000000000 20000000 2000000\n")
        line = "Lite comparison Packet duration on both inputs  ·  128 frames (2.67 ms) → 256 frames (5.33 ms)\n"
        delta = "Lite comparison After preview  ·  Audio thread CPU unchanged  ·  Runnable wait down 2.00 ms/s\n"
        self.assertEqual(packet_report(raw+line+delta, packets), raw)
        self.assertEqual(packet_report(line, packets), "")
        for wrong in (raw+line, raw+delta, raw+line*2+delta, raw+line.replace("2.67", "2.66")+delta,
                      raw+line+delta.replace("down", "up"), line+delta):
            with self.assertRaises(ValueError):
                packet_report(wrong, packets)
        with self.assertRaises(ValueError):
            packet_report(line, packets[::-1])


class InterveningTake(unittest.TestCase):
    def test_retry_input_and_cancel_option(self):
        from unittest.mock import patch
        from lite_compare import run

        with patch("pipewire_retry_recording.trial") as trial:
            def read(source, cancel):
                return run(".", ".", 128, repeat_period=512, uninterrupted=True,
                           retry_between=source, cancel_retry=cancel)

            for source in (None, 1, "video", ""):
                with self.assertRaises(ValueError):
                    read(source, True)
            with self.assertRaises(ValueError):
                read(False, True)
            trial.assert_not_called()
            self.assertEqual(read(True, False)["retry_between"], "microphone")
            for route in ("system", "microphone"):
                row = read(route, True)
                self.assertEqual(row["retry_between"], route)
                self.assertTrue(row["cancel_retry"])

    def test_retry_requires_a_single_unchanged_interrupted_take(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from unittest.mock import Mock
        from lite_compare import intervening_result
        from pipewire_retry_recording import snapshot

        read = Mock(return_value={"segments": 1})
        repeats = "Lite intervening repeats 2 0"
        line = repeats+"\nLite intervening failure 44 1"
        self.assertIsNone(intervening_result("", None, None, read))
        with self.assertRaises(ValueError):
            intervening_result(repeats, None, None, read)
        with self.assertRaises(ValueError):
            intervening_result(line, None, None, read)
        with TemporaryDirectory() as path:
            folder = Path(path)
            saved, partial = folder/"00001.mp4", folder/"00002.partial.mp4"
            saved.write_bytes(b"saved")
            partial.write_bytes(b"partial")
            before = snapshot(folder)
            for wrong in ("", line+"\n"+line, line+"\nLite intervening failure", line[:-1]+"2",
                          line.replace("44", "0"), line.splitlines()[-1], repeats+"\n"+line,
                          line.replace("2 0", "2 -1"), line.replace("2 0", f"2 {2**64}")):
                with self.assertRaises(ValueError):
                    intervening_result(wrong, folder, before, read)
            for file in (saved, partial):
                previous = file.read_bytes()
                file.write_bytes(b"changed")
                with self.assertRaises(ValueError):
                    intervening_result(line, folder, before, read)
                file.write_bytes(previous)
            read.assert_not_called()
            self.assertEqual(intervening_result(line, folder, before, read),
                             {"segments": 1, "rejected_repeats": [2, 0]})
            read.assert_called_once_with(folder, 30, 44, interrupted=True)
            read.return_value = {"segments": 2}
            with self.assertRaises(ValueError):
                intervening_result(line, folder, before, read)


class SingleWorkerRates(unittest.TestCase):
    def test_comparison_uses_each_post_preview_slice_count(self):
        from lite_compare import scheduling_change, worker_readings
        text = ("Lite recording scheduling 1000000000 1 0\n"
                "Lite recording slices 12 CPU <0.01 ms/s  ·  Runnable wait unavailable  ·  12.00 scheduling slices/s\n"
                "Lite recording scheduling 2000000000 2 0\n"
                "Lite recording slices 12 CPU <0.01 ms/s  ·  Runnable wait unavailable  ·  6.00 scheduling slices/s\n")
        delta = ("Lite comparison After preview  ·  Audio thread CPU unchanged  ·  Runnable wait unavailable"
                 "  ·  Scheduling down 6.00 slices/s\n")
        a, b = worker_readings(text, "recording")
        self.assertTrue(a["line"].endswith("12.00 scheduling slices/s"))
        self.assertTrue(b["line"].endswith("6.00 scheduling slices/s"))
        self.assertEqual(scheduling_change(text+delta), text)
        for bad in (text, text+delta.replace("down", "up"), text.replace("slices 12", "slices 4")+delta,
                    text.replace("slices 12", "slices -1")+delta, text.replace("slices 12", "missing", 1)+delta):
            with self.assertRaises(ValueError):
                scheduling_change(bad)

    def test_each_snapshot_keeps_its_own_counters(self):
        text = ("Lite saved slices 10 CPU 1.00 ms/s  ·  Runnable wait unavailable  ·  5.00 scheduling slices/s\n"
                "Lite recording slices unavailable\n"
                "Lite saved slices unavailable\n"
                "Lite recording slices 7 CPU <0.01 ms/s  ·  Runnable wait 0.50 ms/s  ·  7.00 scheduling slices/s\n")
        takes = [dict(worker=worker_rates("2000000000 2000000 0")),
                 dict(recording_worker=worker_rates("1000000000 1 500000"))]
        single_worker_rates(text, takes)
        self.assertEqual(takes[0]["worker"]["slices"], 10)
        self.assertEqual(takes[1]["recording_worker"]["slices"], 7)
        for bad in (text.replace("5.00", "10.00"), text.replace("unavailable", "0.00 ms/s"),
                    text.replace("slices 7", "slices -1"), text.replace("0.50", "0.05"), text+text):
            with self.assertRaises(ValueError):
                single_worker_rates(bad, takes)


REPORT = """Lite saved 30 frames
Lite saved holes 48 96 24
Lite saved packets 128 512
Lite saved packets 512 512
Lite saved holes 0 0 0
Lite saved packets 1024 1024
Lite saved packets 256 512
Lite comparison Buffer gaps per minute of saved video (48 kHz, before volume)
Lite comparison Either input (overlap counted once)  ·  150.00 → 0.00 ms/min  ·  down 150.00 ms/min
Lite comparison System down 60.00 ms/min  ·  Mic down 120.00 ms/min
Lite comparison Previous  ·  720p30  ·  1.000 s  ·  960 frames requested
Lite comparison Raw packet sizes (frames)  ·  System 128–512  ·  Mic 512
Lite comparison System audio  ·  48 frames  ·  60.00 ms/min
Lite comparison Microphone  ·  96 frames  ·  120.00 ms/min
Lite comparison Both at once  ·  24 frames  ·  30.00 ms/min
Lite comparison Latest  ·  720p30  ·  2.000 s  ·  960 frames requested
Lite comparison Raw packet sizes (frames)  ·  System 1024  ·  Mic 256–512
Lite comparison System audio  ·  0 frames  ·  0.00 ms/min
Lite comparison Microphone  ·  0 frames  ·  0.00 ms/min
Lite comparison Both at once  ·  0 frames  ·  0.00 ms/min
Lite comparison System audio packets were longer in the latest take with the same 960-frame request. Check which playback apps were active.
Lite comparison Shared frames count toward both inputs. Expired frames and waits for input are excluded. Check that the sources and load were similar.
Lite saved 60 frames
"""


class CompareSaved(unittest.TestCase):
    def test_validate_short_slice_before_comparing_other_measures(self):
        from lite_compare import slice_report
        tag = "Lite comparison Audio CPU time slice  ·  Previous inherited  ·  Latest 500 µs\n"
        sample = "Lite slice request 0\nLite slice request 1\n"+tag+REPORT
        self.assertEqual(len(check(slice_report(sample), ["a", "b"], self.inspect)), 2)
        for wrong in (sample.replace("request 1", "request 0"), sample.replace("inherited", "500 µs"),
                      sample.replace(tag, ""), sample.replace(tag, tag+tag)):
            with self.assertRaisesRegex(ValueError, "slice comparison"):
                slice_report(wrong)

    def test_slice_change_is_independent_of_saved_length_and_preview(self):
        from lite_compare import slice_report
        header = ("Lite slice request 0\nLite slice request 1\n"
                  "Lite comparison Audio CPU time slice  ·  Previous inherited  ·  Latest 500 µs\n"
                  "Lite saved scheduling 9000000000 0 0\n"
                  "Lite recording scheduling 1000000000 10000000 2000000\n"
                  "Lite recording scheduling 2000000000 20000001 1000000\n")
        delta = "Lite comparison After preview  ·  Audio thread CPU up <0.01 ms/s  ·  Runnable wait down 1.50 ms/s\n"
        self.assertNotIn("After preview", slice_report(header+delta))
        for line in ("", delta*2, delta.replace("down", "up"), delta.replace("1.50", "1.00")):
            with self.assertRaisesRegex(ValueError, "scheduling change"):
                slice_report(header+line)
        missing = header.replace("2000000000 20000001 1000000", "unavailable")
        self.assertNotIn("After preview", slice_report(missing))
        with self.assertRaisesRegex(ValueError, "scheduling change"):
            slice_report(missing+delta)
        slice_report(header.replace("20000001 1000000", "20000001 0")+delta.replace("down 1.50 ms/s", "unavailable"))

    def test_period_comparison_requires_both_selections_in_order(self):
        tag = "Lite comparison Keep audio period steady  ·  Previous off  ·  Latest on\n"
        anchor = "Lite comparison System audio packets were longer"
        sample = REPORT.replace(anchor, tag+anchor)
        pair = check(sample, ["a", "b"], self.inspect, hold_second=True)
        self.assertEqual([row["steady_requested"] for row in pair], [False, True])
        for wrong in (REPORT, sample.replace("Previous off", "Previous on"),
                      sample.replace("Latest on", "Latest off"), sample.replace(tag, tag*2)):
            with self.assertRaisesRegex(ValueError, "period comparison"):
                check(wrong, ["a", "b"], self.inspect, hold_second=True)
        with self.assertRaises(ValueError):
            check(sample, ["a", "b"], self.inspect)

    def test_packet_sequences_stay_with_their_original_save(self):
        a = "Raw packet lengths  ·  System audio  ·  512 → 128 → 512 frames  ·  2 packets at 128 frames before mixing"
        b = "Raw packet lengths  ·  Microphone  ·  256 → 512 → 256 frames  ·  1 packet at 512 frames before mixing"
        raw = "".join(f"Lite length report {s}\nLite length report end\n" for s in (a, b))
        anchor = "Lite comparison System audio  ·  "
        start, middle, last = REPORT.split(anchor)
        text = raw+start+"Lite comparison "+a+"\n"+anchor+middle+"Lite comparison "+b+"\n"+anchor+last
        self.assertEqual(check(text, ["a", "b"], self.inspect)[0]["holes"], [48, 96, 24])
        for bad in (text.replace("Lite comparison "+a, "Lite comparison "+b),
                    text.replace("Lite comparison "+b+"\n", ""),
                    text.replace("2 packets", "3 packets", 1), text+"Lite length report end\n"):
            with self.assertRaises(ValueError):
                check(bad, ["a", "b"], self.inspect)

    def test_packet_return_uses_both_totals_and_clears_on_repeat(self):
        from lite_compare import verify_return
        takes = [dict(packets=["128–512"]*2), dict(packets=["512"]*2)]
        text = ("Lite raw totals 4 1280 2\nLite raw totals 4 1664 2\n"
                "Lite length report Raw packet lengths  ·  System audio  ·  512 → 128 → 512 frames"
                "  ·  2 packets at 128 frames before mixing\n"
                "Lite length report Raw packet lengths  ·  Microphone  ·  512 → 128 → 512 frames"
                "  ·  1 packet at 128 frames before mixing\nLite length report end\n"
                "Lite raw totals 5 2560 0\nLite raw totals 5 2560 0\nLite length report end\n")
        verify_return(text, 512, 128, takes)
        self.assertEqual([s["middle_packets"] for s in takes[0]["lengths"]], [2, 1])
        first, second, _ = text.split("Lite length report end\n")
        reverse = second+"Lite length report end\n"+first+"Lite length report end\n"
        verify_return(reverse, 512, 128, takes[::-1], hold_first=True)
        self.assertEqual([s["middle_packets"] for s in takes[1]["lengths"]], [0, 0])
        with self.assertRaises(ValueError):
            verify_return(reverse, 512, 128, takes[::-1])
        for bad in (text.replace("1280", "1664"), text.replace("1 packet ", "1 packets "),
                    text.replace("2560 0", "2560 2"), text+"Lite length report old\n",
                    text.replace("System audio", "Microphone"), text.replace("2 packets", "3 packets")):
            with self.assertRaises(ValueError):
                verify_return(bad, 512, 128, takes)

    def test_worker_count_and_advice_belong_to_the_matching_take(self):
        cpu = "Audio worker at stop  ·  Allowed logical CPUs "
        advice = ". If your launcher restricts CPUs, compare a take with normal desktop settings."
        text = REPORT.replace("Lite saved holes 48", "Lite saved worker CPUs 1\nLite saved holes 48")
        text = text.replace("Lite saved holes 0", "Lite saved worker CPUs 4\nLite saved holes 0")
        text = text.replace("Raw packet sizes (frames)  ·  System 128",
                            cpu+"1"+advice+"\nLite comparison Raw packet sizes (frames)  ·  System 128")
        text = text.replace("Raw packet sizes (frames)  ·  System 1024",
                            cpu+"4\nLite comparison Raw packet sizes (frames)  ·  System 1024")
        result = check(text, ["a", "b"], self.inspect)
        self.assertEqual([r["worker_cpus_at_stop"] for r in result], [1, 4])
        for before, after in [(advice, ""), (cpu+"4", cpu+"1"), ("worker CPUs 1", "worker CPUs 0"),
                              ("worker CPUs 4", ""), (cpu+"4", cpu+"4"+advice)]:
            with self.subTest(before=before), self.assertRaises(ValueError):
                check(text.replace(before, after), ["a", "b"], self.inspect)
        with self.assertRaises(ValueError):
            check(text, ["a", "b"], self.inspect, expected_cpus=4)

    def test_cpu_readings_at_open_use_the_matching_take_and_allow_older_reports(self):
        tag = "Audio worker at open  ·  Allowed logical CPUs "
        text = REPORT.replace("Lite saved holes 48", "Lite opened worker CPUs 1\nLite saved holes 48")
        text = text.replace("Lite saved holes 0", "Lite opened worker CPUs 4\nLite saved holes 0")
        for count, lo in [(1, 128), (4, 1024)]:
            row = f"Raw packet sizes (frames)  ·  System {lo}"
            text = text.replace(row, f"{tag}{count}\nLite comparison "+row)
        takes = check(text, ["a", "b"], self.inspect)
        self.assertEqual([r["worker_cpus_at_open"] for r in takes], [1, 4])
        for bad in (text.replace(tag+"4", tag+"1"), text.replace("opened worker CPUs 4", ""),
                    text.replace("opened worker CPUs 1", "opened worker CPUs 0"),
                    text.replace(tag, tag.replace("open", "stop"))):
            with self.assertRaises(ValueError):
                check(bad, ["a", "b"], self.inspect)

    def test_worker_rates_allow_either_missing_without_moving_the_other_take(self):
        row = "Audio worker incl. preview  ·  2.000 s  ·  CPU 5.01 ms/s  ·  Runnable wait <0.01 ms/s"
        for index in range(2):
            readings = ["unavailable", "unavailable"]
            readings[index] = "2000000000 10010000 1"
            text = "".join(f"Lite saved scheduling {r}\n" for r in readings)+REPORT
            tag = f"Raw packet sizes (frames)  ·  System {(128, 1024)[index]}"
            text = text.replace(tag, row+"\nLite comparison "+tag)
            result = check(text, ["a", "b"], self.inspect)
            self.assertEqual(result[index]["worker"]["wait_ns"], 1)
            self.assertIsNone(result[1-index]["worker"])
            for bad in (text.replace("5.01 ms/s", "5.00 ms/s"), text.replace("2000000000", "0"),
                        text.replace("unavailable", "10 0 0"), text.replace("<0.01", "0.00")):
                with self.assertRaises(ValueError):
                    check(bad, ["a", "b"], self.inspect)

    def test_zero_wait_requires_accounting_caveat_and_invalid_counters_fail(self):
        from lite_compare import worker_rates
        expected = ("Audio worker incl. preview  ·  1.001 s  ·  CPU 0.00 ms/s"
                    "  ·  Runnable wait unavailable (0 ns recorded, kernel wait accounting may be off)")
        self.assertEqual(worker_rates("1000500000 0 0")["line"], expected)
        raw = "Lite saved scheduling 1000500000 0 0\nLite saved scheduling unavailable\n"
        legacy = expected.replace("unavailable (0 ns recorded, ", "0.00 ms/s (")
        anchor = "Lite comparison Raw packet sizes"
        for shown in (expected, legacy):
            text = raw+REPORT.replace(anchor, "Lite comparison "+shown+"\n"+anchor, 1)
            saved = check(text, ["a", "b"], self.inspect)[0]["worker"]
            self.assertEqual((saved["line"], saved["wait_ns"]), (shown, 0))
            for bad in (text.replace("1000500000 0 0", "1000500000 0 1"),
                        text.replace(" (kernel wait accounting may be off)", "").replace(
                            " (0 ns recorded, kernel wait accounting may be off)", "")):
                with self.assertRaises(ValueError):
                    check(bad, ["a", "b"], self.inspect)
        for raw in ("", "1 -1 5", "1 2", "0 0 0", "1 2 18446744073709551616"):
            with self.assertRaises(ValueError):
                worker_rates(raw)

    def inspect(self, folder, fps, submitted):
        self.assertEqual(fps, 30)
        self.assertEqual(folder, {30: "a", 60: "b"}[submitted])
        return dict(pictures=submitted)

    def test_changed_request_only_reports_equal_fixed_lengths_for_affected_inputs(self):
        text = "".join(s for s in REPORT.splitlines(True) if "packets were" not in s)
        text = text.replace("2.000 s  ·  960", "2.000 s  ·  1024")
        text = text.replace("packets 256 512", "packets 512 512").replace("Mic 256–512", "Mic 512")
        note = "Microphone used 512-frame packets in both takes despite the change in requested latency."
        line = "Lite comparison "+note+"\n"
        text = text.replace("Lite comparison Shared", line+"Lite comparison Shared")
        result = check(text, ["a", "b"], self.inspect, second_request=1024)
        self.assertEqual(result[1]["fixed_notes"], [note])
        for replacement in ("", line+line, line.replace("Microphone", "System audio"), line.replace("512", "256")):
            with self.assertRaises(ValueError):
                check(text.replace(line, replacement), ["a", "b"], self.inspect, second_request=1024)

    def test_changed_period_note_requires_disjoint_ranges_and_correct_direction(self):
        note, = check(REPORT, ["a", "b"], self.inspect)[1]["shift_notes"]
        self.assertIn("System audio packets were longer", note)
        for bad in (REPORT.replace("longer", "shorter"), REPORT.replace("System audio packets", "Microphone packets"),
                    REPORT.replace("1024", "512"), REPORT.replace(note, "")):
            with self.assertRaises(ValueError):
                check(bad, ["a", "b"], self.inspect)

    def test_recording_worker_uses_its_own_elapsed_time(self):
        label = "Raw packet sizes (frames)  ·  System 1024"
        line = "Audio worker after preview  ·  0.500 s  ·  CPU 2.00 ms/s  ·  Runnable wait 0.10 ms/s"
        text = ("Lite recording scheduling unavailable\nLite recording scheduling 500000000 1000000 50000\n"
                + REPORT.replace(label, line+"\nLite comparison "+label))
        a, b = check(text, ["a", "b"], self.inspect)
        self.assertIsNone(a["recording_worker"])
        self.assertEqual(b["recording_worker"]["wait_ns"], 50000)
        for bad in (text.replace("after preview", "incl. preview"), text.replace("0.10 ms/s", "0.11 ms/s"),
                    text.replace("Lite recording scheduling unavailable\n", "")):
            with self.assertRaises(ValueError):
                check(bad, ["a", "b"], self.inspect)

    def test_saved_intervals_do_not_migrate_across_reports_or_inputs(self):
        from lite_compare import first_intervals

        a = "dequeue 17 ns, mixer delivery 9 ns, graph clock 0 frames, stream ticks 0 frames"
        b = "dequeue 11 ns, mixer delivery 8 ns, graph clock -1 frames, stream ticks unavailable"
        text = (f"Lite saved interval System audio {a}\nLite saved interval Microphone none\n"
                f"Lite saved interval System audio none\nLite saved interval Microphone {b}")
        lines = [f"System audio return to first rejected repeat  ·  Previous  ·  {a}",
                 f"Microphone return to first rejected repeat  ·  Latest  ·  {b}"]
        counts = [1, None, 0, 2]
        original = lines+["remaining"]
        rows = first_intervals(text, counts, original)
        self.assertEqual(rows[0]["stream_step"], 0)
        self.assertIsNone(rows[3]["stream_step"])
        self.assertEqual(original, ["remaining"])
        self.assertIsNone(first_intervals("", counts, []))
        for bad in (lines[:1], lines*2, [lines[0].replace("Previous", "Latest"), lines[1]],
                    [lines[0], lines[1].replace(b, a)]):
            with self.assertRaises(ValueError):
                first_intervals(text, counts, bad)
        for bad in (text.replace("17", str(2**64)), text.replace("System audio", "Microphone"),
                    text.replace("none", a), text.replace(a, "none"), ""):
            with self.assertRaises(ValueError):
                first_intervals(bad, counts, lines.copy())

    def test_saved_dispatches_follow_the_matching_timing_and_take(self):
        from lite_compare import first_dispatches

        a = "System audio first repeat dispatch  ·  Previous  ·  same dispatch true, queue change -128 frames"
        b = "Microphone first repeat dispatch  ·  Latest  ·  same dispatch false, queue change 0 frames"
        text = ("Lite saved first dispatch System audio true -128\nLite saved first dispatch Microphone none\n"
                "Lite saved first dispatch System audio none\nLite saved first dispatch Microphone false 0")
        intervals = [dict(graph_step=0), None, None, dict(graph_step=512)]
        lines = [b, "other", a]
        results = first_dispatches(text, intervals, lines)
        self.assertEqual(lines, ["other"])
        self.assertEqual(results, [dict(same_dispatch=True, queue_change=-128), None, None,
                                   dict(same_dispatch=False, queue_change=0)])
        self.assertIsNone(first_dispatches("", intervals, []))
        for bad in ([a], [b, a, a], [a, b.replace("Latest", "Previous")], [a.replace("-128", "128"), b],
                    [a, b.replace("false", "true")]):
            with self.assertRaises(ValueError):
                first_dispatches(text, intervals, bad)
        for bad in ("", text.replace("none", "true 0"), text.replace("-128", str(2**65))):
            with self.assertRaises(ValueError):
                first_dispatches(bad, intervals, [a, b])
        intervals[0]["graph_step"] = None
        with self.assertRaises(ValueError):
            first_dispatches(text, intervals, [a, b])

    def test_repeat_comparison_requires_both_inputs_in_each_saved_take(self):
        values = ("6 1 0", "6 2 1", "unavailable", "6 1 0")
        raw = "".join(f"Lite saved repeats {v}\n" for v in values)
        row = ("Lite comparison Microphone rejected repeated starts after one-packet gaps"
               "  ·  Previous 1  ·  Latest 0  ·  Raw counts, separate from missing frames.\n")
        text = raw+REPORT.replace("Lite comparison Shared", row+"Lite comparison Shared")
        a, b = check(text, ["a", "b"], self.inspect)
        self.assertEqual(a["rejected_repeats"], [0, 1])
        self.assertEqual(b["rejected_repeats"], [None, 0])
        self.assertNotIn("first_repeats", a)
        system = "Lite first repeat System audio none\n"
        mic = "Lite first repeat Microphone 9 500 3\n"
        clean = "Lite first repeat Microphone none\n"
        reports = system+mic+system+clean
        comparison = ("Lite comparison Microphone first rejected repeat vs buffered audio  ·  "
                      "Previous 9 identical, 500 different, 3 unavailable stereo frames  ·  Latest no repeat\n")
        updated = text+comparison
        first, second = check(updated+reports, ["a", "b"], self.inspect)
        for bad in ("", comparison*2, comparison.replace("500", "499"), comparison.replace("no repeat", "unavailable"),
                    comparison.replace("Microphone", "System audio")):
            with self.assertRaises(ValueError):
                check(text+bad+reports, ["a", "b"], self.inspect)
        self.assertEqual(first["first_repeats"], [None, dict(equal=9, different=500, unavailable=3)])
        self.assertEqual(second["first_repeats"], [None, None])
        for bad in (reports+clean, system+mic, mic+system+system+clean, system+clean+system+mic,
                    reports.replace("500", "501"), reports.replace("9 500", "-1 510"),
                    reports.replace("System audio none", "System audio 0 128 0")):
            with self.subTest(comparisons=bad), self.assertRaises(ValueError):
                check(updated+bad, ["a", "b"], self.inspect)
        self.assertEqual(b["holes"], [0, 0, 0])
        for bad in (text.replace(row, ""), text+row, text.replace("Previous 1", "Previous 2"),
                    text.replace("6 2 1", "6 0 1"), text.replace("6 2 1", "2 1 1"),
                    text.replace("6 2 1", "6 5 1"), text.replace("repeats unavailable", "missing"),
                    text.replace(raw, ""), text.replace("Microphone rejected", "System audio rejected")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                check(bad, ["a", "b"], self.inspect)
        unknown = text.replace("6 1 0\nLite saved 30", "unavailable\nLite saved 30")
        unknown = unknown.replace("Latest 0  ·  Raw", "Latest unavailable  ·  Raw")
        self.assertEqual(check(unknown, ["a", "b"], self.inspect)[1]["rejected_repeats"], [None, None])

    def test_overlap_is_in_both_and_the_second_take_can_be_clear(self):
        result = check(REPORT, ["a", "b"], self.inspect)
        self.assertEqual([r["holes"] for r in result], [[48, 96, 24], [0, 0, 0]])

    def test_shared_change_tracks_the_saved_intersection_in_clipboard_order(self):
        anchor = "Lite comparison Previous"
        tag = "Both inputs together  ·  30.00 → 0.00 ms/min  ·  down 30.00 ms/min"
        line = "Lite comparison "+tag+"\n"
        text = REPORT.replace(anchor, line+anchor)
        result = check(text, ["a", "b"], self.inspect)
        self.assertEqual(result[1]["shared_change"], tag)
        self.assertNotIn("shared_change", check(REPORT, ["a", "b"], self.inspect)[1])
        for wrong in (line*2, line.replace("down", "up"), line.replace("30.00", "150.00"),
                      line.replace("→ 0.00", "→ 30.00")):
            with self.assertRaises(ValueError):
                check(text.replace(line, wrong), ["a", "b"], self.inspect)

    def test_combined_change_uses_each_saved_duration_and_deduplicates_shared_gaps(self):
        text = REPORT.replace("holes 0 0 0", "holes 144 144 144").replace(
            "0 frames  ·  0.00 ms/min", "144 frames  ·  90.00 ms/min").replace(
            "→ 0.00 ms/min  ·  down 150.00", "→ 90.00 ms/min  ·  down 60.00").replace(
            "System down 60.00 ms/min  ·  Mic down 120.00", "System up 30.00 ms/min  ·  Mic down 30.00")
        result = check(text, ["a", "b"], self.inspect)
        self.assertTrue(result[1]["change"].endswith("down 60.00 ms/min"))
        tag = "Both inputs together  ·  30.00 → 90.00 ms/min  ·  up 60.00 ms/min"
        with_shared = text.replace("Lite comparison Previous", f"Lite comparison {tag}\nLite comparison Previous")
        self.assertEqual(check(with_shared, ["a", "b"], self.inspect)[1]["shared_change"], tag)
        self.assertEqual(result[1]["input_changes"], "System up 30.00 ms/min  ·  Mic down 30.00 ms/min")
        for before, after in [("System up", "System down"), ("Mic down", "Mic up"), ("Mic down 30", "Mic down 60")]:
            with self.assertRaises(ValueError):
                check(text.replace(before, after), ["a", "b"], self.inspect)
        for before, after in [("down", "up"), ("down 60.00", "down 30.00"),
                              ("→ 90.00", "→ 180.00"), ("150.00 →", "180.00 →")]:
            with self.assertRaises(ValueError):
                check(text.replace(before, after), ["a", "b"], self.inspect)

    def test_mismatched_totals_durations_and_swapped_takes_fail(self):
        for before, after in [("48 96 24", "48 96 49"), ("48 96 24", "47 96 24"),
                              ("1.000 s", "1.033 s"), ("120.00", "60.00"),
                              ("System 128–512", "System 960"), ("Mic 256–512", "Mic 512"),
                              ("packets 512 512", "packets 512 128"), ("packets 1024 1024", ""),
                              ("Previous", "Latest"), ("960 frames requested", "1024 frames requested"),
                              ("Lite saved 30 frames", ""), ("Lite comparison Both at once", "Both at once")]:
            with self.subTest(before=before), self.assertRaises(ValueError):
                check(REPORT.replace(before, after), ["a", "b"], self.inspect)

    def test_decoded_pictures_are_the_denominator(self):
        with self.assertRaises(ValueError):
            check(REPORT, ["a", "b"], lambda _path, _fps, n: dict(pictures=n+1))

    def test_individual_reports_keep_shared_frames_once_and_match_saved_lengths(self):
        a = ("Lite rates Saved buffer gaps  ·  720p30  ·  1.000 s  ·  ms/min"
             "  ·  System 60.00  ·  Mic 120.00  ·  Both 30.00  ·  Either input (overlap counted once) 150.00\n")
        b = ("Lite rates Saved buffer gaps  ·  720p30  ·  2.000 s  ·  ms/min"
             "  ·  System 0.00  ·  Mic 0.00  ·  Both 0.00  ·  Either input (overlap counted once) 0.00\n")
        result = check(REPORT+a+b, ["a","b"], self.inspect)
        self.assertTrue(result[0]["rates"].endswith("150.00"))
        for extra in [a, b+a, a+b+b, a.replace("150.00","180.00")+b, a+b.replace("2.000","1.000")]:
            with self.assertRaises(ValueError):
                check(REPORT+extra, ["a","b"], self.inspect)
