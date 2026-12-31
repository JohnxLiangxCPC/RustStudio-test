import unittest
from audio_probe_report import interrupted_pulses


class InterruptedTraceTests(unittest.TestCase):
    prefix = ("Interrupted pulse probe: 48480 of 288000 frames at 48000 Hz\n"
              "Interrupted pulse second 0: system missing 512, markers 1, microphone missing 0, markers 1\n"
              "Interrupted pulse second 1: system missing 480, markers 0, microphone missing 0, markers 0\n")

    reads = ("Interrupted pulse probe: 1440 of 288000 frames at 48000 Hz\n"
             "Interrupted pulse second 0: system missing 500, markers 0, microphone missing 230, markers 0, both missing 210\n"
             "Interrupted pulse ending: system missing 480, microphone missing 200 frames\n"
             "Interrupted pulse reads: 3 blocks, mix origin -24 frames from reference\n"
             "Pulse read 0: 50000000 to 50100000 ns, missing 20/30/10\n"
             "Pulse read 480: 60000000 to 60100000 ns, missing 0/0/0\n"
             "Pulse read 960: 70000000 to 70100000 ns, missing 480/200/200\n"
             + "".join(f"Interrupted {name} input: 3 accepted packets, 1440 accepted frames, 0 resets\n"
                       f"{name} resampling: 1440 output frames, 0 added, 0 removed, 0 input frames with limited correction\n"
                       for name in ("system", "microphone")))

    @staticmethod
    def mixer(peak, shared, both, delay, zeros=""):
        return (f"Longest gap on one or both inputs: {peak} at 48000 Hz\n"
                f"Longest shared gap: {shared} at 48000 Hz\n"
                + "".join(f"Shared gap {name}: expired 0, holes 0, underrun {shared.split()[0]}\n"
                          for name in ("system", "microphone"))
                + "".join(f"Shared loss totals (system {kind}): microphone expired 0, holes 0, "
                          f"underrun {both if kind == 'underrun' else 0}\n"
                          for kind in ("expired", "holes", "underrun"))
                + "50 ms continuous input after longest simultaneous gap (delay in full mix frames): "
                + f"system {delay}, microphone {delay}, both {delay}\n" + zeros)

    def test_worker_footer_preserves_interrupted_mix_and_read_window(self):
        mix = self.mixer("480 stereo frames from 960", "200 stereo frames from 1240", 210, "unconfirmed")
        text = self.reads.replace("Interrupted pulse reads:", mix + "Interrupted pulse reads:")
        line = ("Interrupted PipeWire probe worker: elapsed 182000000 ns, CPU 1500000 ns, "
                "runnable wait 0 ns, timeslices 49\n")
        data = interrupted_pulses(text + line, 6)
        self.assertEqual(data.pop("interrupted_worker"), dict(
            elapsed_ns=182000000, runtime_ns=1500000, runnable_wait_ns=0, timeslices=49))
        self.assertEqual(data, interrupted_pulses(text, 6))
        for bad in (text + line*2, line + text, self.prefix + line, text + line.removeprefix("Interrupted ")):
            with self.assertRaisesRegex(ValueError, "worker"):
                interrupted_pulses(bad, 6)

    def test_interrupted_packet_waits_match_input_and_worker_coverage(self):
        line = ("Interrupted PipeWire probe worker: elapsed 182000000 ns, CPU 1500000 ns, "
                "runnable wait 0 ns, timeslices 49\n")
        waits = "".join(f"Interrupted {name} waits: 3 raw packets, 1 timestamp gaps, "
                        "contiguous 0/0/1, gap 1/0/0, other 0/0/0\n"
                        for name in ("system", "microphone"))
        result = interrupted_pulses(self.reads + waits + line, 6)
        self.assertEqual(result.pop("interrupted_worker")["timeslices"], 49)
        self.assertEqual(result, interrupted_pulses(self.reads + waits, 6))
        summary = result.pop("interrupted_waits")
        self.assertEqual(summary["system"]["runnable_waits"]["contiguous"]["unavailable"], 1)
        self.assertEqual(summary["microphone"]["timestamp_gaps"], 1)
        self.assertEqual(result, interrupted_pulses(self.reads, 6))
        too_few = waits.replace("3 raw", "2 raw").replace("0/0/1", "0/0/0")
        with self.assertRaisesRegex(ValueError, "accepted packets"):
            interrupted_pulses(self.reads + too_few, 6)
        with self.assertRaisesRegex(ValueError, "worker"):
            interrupted_pulses(self.reads + line + waits, 6)
        with self.assertRaisesRegex(ValueError, "waits"):
            interrupted_pulses(self.prefix + waits, 6)

    def test_terminal_shared_peak_never_claims_a_return(self):
        mix = self.mixer("480 stereo frames from 960", "200 stereo frames from 1240", 210, "unconfirmed")
        text = self.reads.replace("Interrupted pulse reads:", mix + "Interrupted pulse reads:")
        result = interrupted_pulses(text, 6)
        self.assertEqual(result["longest_incomplete_gap"], dict(start=960, frames=480))
        gap = result["longest_shared_gap"]
        self.assertEqual(gap["recovery"], dict(system=None, microphone=None, both=None))
        self.assertNotIn("joint_window", gap)
        self.assertEqual(result["shared_loss_totals"]["underrun"]["underrun"], 210)
        self.assertEqual(len(result["read_window"]["reads"]), 3)
        for bad in (mix * 2, mix.replace("1240", "1239"), mix.replace("210", "211"),
                    mix.replace("unconfirmed", "0"), mix.replace("system:", "unknown:"),
                    mix.split("50 ms")[0], mix + "unrecognized row\n"):
            with self.assertRaises(ValueError):
                interrupted_pulses(text.replace(mix, bad), 6)

    def test_preserve_channel_counts_from_a_confirmed_window_before_device_loss(self):
        zeros = ("Joint recovery leading zeros (first 2400 frames before volume): "
                 "system left 0, right 2400, microphone left 512, right 0\n")
        mix = self.mixer("480 stereo frames from 0", "480 stereo frames from 0", 480, 0, zeros)
        text = ("Interrupted pulse probe: 3840 of 288000 frames at 48000 Hz\n"
                "Interrupted pulse second 0: system missing 960, markers 0, microphone missing 480, markers 0, both missing 480\n"
                "Interrupted pulse ending: system missing 480, microphone missing 0 frames\n" + mix
                + "Interrupted pulse reads: 8 blocks, mix origin -24 frames from reference\n"
                + "".join(f"Pulse read {i*480}: {i*2} to {i*2+1} ns, missing {row}\n" for i, row in enumerate(
                    ["480/480/480"] + ["0/0/0"] * 6 + ["480/0/0"]))
                + "".join(f"Interrupted {name} input: 8 accepted packets, 3840 accepted frames, 0 resets\n"
                          f"{name} resampling: 3840 output frames, 0 added, 0 removed, 0 input frames with limited correction\n"
                          for name in ("system", "microphone")))
        row = interrupted_pulses(text, 6)
        window = row["longest_shared_gap"]["joint_window"]
        self.assertEqual((window["start"], window["frames"]), (480, 2400))
        self.assertEqual(window["leading_zeros"]["microphone"], dict(left=512, right=0))
        self.assertNotIn("pulse_trace", row)
        with self.assertRaisesRegex(ValueError, "ignores continuous coverage"):
            interrupted_pulses(text.replace(zeros, "").replace(
                "system 0, microphone 0, both 0", "system unconfirmed, microphone unconfirmed, both unconfirmed"), 6)
        for bad in (text.replace(zeros, ""), text.replace("right 2400", "right 2401"),
                    text.replace("from 0 at", "from 480 at"), text.replace("both 0\n", "both 960\n"),
                    text.split("Interrupted system input")[0]):
            with self.assertRaises(ValueError):
                interrupted_pulses(bad, 6)

    def test_alternating_missing_inputs_can_extend_the_terminal_union(self):
        before = ("Interrupted pulse probe: 960 of 288000 frames at 48000 Hz\n"
                  "Interrupted pulse second 0: system missing 480, markers 0, microphone missing 480, markers 0, both missing 0\n"
                  "Interrupted pulse ending: system missing 480, microphone missing 0 frames\n"
                  "Longest gap on one or both inputs: 960 stereo frames from 0 at 48000 Hz\n"
                  "Longest shared gap: none\n")
        text = before + self.reads[self.reads.index("Interrupted system input"):]
        row = interrupted_pulses(text, 6)
        self.assertNotIn("longest_shared_gap", row)
        self.assertEqual(row["longest_incomplete_gap"]["frames"], 960)

    def test_bounded_reads_require_contiguous_measured_blocks_counts_and_suffixes(self):
        window = interrupted_pulses(self.reads, 6)["read_window"]
        self.assertEqual(window["origin_frames"], -24)
        self.assertEqual([row["start"] for row in window["reads"]], [0, 480, 960])
        self.assertEqual(window["reads"][0]["missing"], dict(system=20, microphone=30, both=10))
        for old, new in (("3 blocks", "4 blocks"), ("read 480", "read 481"), ("read 960", "read 480"),
                         ("60000000", "50000000"), ("60100000", "59999999"), ("20/30/10", "20/30/25"),
                         ("0/0/0", "1/0/0"), ("missing 210", "missing 211"),
                         ("480/200/200", "480/199/199"), ("system missing 480", "system missing 481")):
            with self.assertRaises(ValueError, msg=old):
                interrupted_pulses(self.reads.replace(old, new), 6)

    def test_interrupted_resampling_must_cover_each_measured_input_without_inventing_drift(self):
        prefix = self.prefix + "Interrupted pulse ending: system missing 992, microphone missing 0 frames\n"
        a = ("Interrupted system input: 100 accepted packets, 47489 accepted frames, 1 resets\n"
             "system resampling: 47488 output frames, 0 added, 1 removed, 480 input frames with limited correction\n")
        b = ("Interrupted microphone input: 101 accepted packets, 48480 accepted frames, 0 resets\n"
             "microphone resampling: 48480 output frames, 0 added, 0 removed, 0 input frames with limited correction\n")
        self.assertNotIn("inputs", interrupted_pulses(prefix, 6))
        row = interrupted_pulses(prefix + a + b, 6)
        self.assertEqual(row["inputs"]["system"]["resampling"]["removed"], 1)
        self.assertEqual(row["inputs"]["microphone"]["accepted_frames"], 48480)
        self.assertNotIn("clock", row["inputs"]["system"])
        for extra in (a, b, b + a, a + a, a + b + b, a.replace("1 resets", "100 resets") + b,
                      a.replace("47488", "47487") + b, a + b.replace("48480", "48479"),
                      a.replace("100 accepted", "4 accepted") + b):
            with self.assertRaises(ValueError):
                interrupted_pulses(prefix + extra, 6)

    def test_interrupted_suffix_crosses_seconds_and_keeps_unknown_distinct_from_zero(self):
        def ending(system, microphone):
            return f"Interrupted pulse ending: system missing {system}, microphone missing {microphone} frames\n"

        self.assertNotIn("ending_frames", interrupted_pulses(self.prefix, 6))
        row = interrupted_pulses(self.prefix + ending(992, 0), 6)
        self.assertEqual(row["ending_frames"], dict(system=992, microphone=0, both=0))
        shared = self.prefix.replace("microphone missing 0, markers 0", "microphone missing 23, markers 0")
        row = interrupted_pulses(shared + ending(480, 23), 6)
        self.assertEqual(row["ending_frames"], dict(system=480, microphone=23, both=23))
        for line in (ending(479, 0), ending(993, 0), ending(480, 1), ending(48481, 0),
                     ending(480, 0) * 2, ending(480, 0).replace("frames", "frames /private")):
            with self.subTest(line=line), self.assertRaises(ValueError):
                interrupted_pulses(self.prefix + line, 6)

    def test_interrupted_intersection_uses_only_the_measured_tail(self):
        prefix = ("Interrupted pulse probe: 48480 of 288000 frames at 48000 Hz\n"
                  "Interrupted pulse second 0: system missing 512, markers 1, microphone missing 512, markers 1, both missing 0\n"
                  "Interrupted pulse second 1: system missing 420, markers 0, microphone missing 200, markers 0, both missing 160\n"
                  "Interrupted pulse ending: system missing 180, microphone missing 160 frames\n")
        report = interrupted_pulses(prefix, 6)
        self.assertEqual(report["both_missing"], 160)
        self.assertEqual(report["seconds"][-1]["missing"]["both"], 160)
        for n in (139, 159, 201):
            with self.assertRaisesRegex(ValueError, "simultaneous"):
                interrupted_pulses(prefix.replace("both missing 160", f"both missing {n}"), 6)

    def test_interrupted_suffix_cannot_supply_the_quiet_end_of_a_marker(self):
        # The first bucket supplies 240 leading quiet frames and 192
        # active frames. The next 480 are needed for the end and guard.
        trace = self.prefix.replace("missing 512", "missing 47568").replace("missing 480,", "missing 0,")
        line = "Interrupted pulse ending: system missing 0, microphone missing 0 frames\n"
        self.assertEqual(interrupted_pulses(trace + line, 6)["ending_frames"]["system"], 0)
        shorter = trace.replace("system missing 0,", "system missing 1,")
        with self.assertRaisesRegex(ValueError, "impossible interrupted"):
            interrupted_pulses(shorter + line.replace("system missing 0", "system missing 1"), 6)

    def test_reject_invented_tail_excess_markers_and_misaligned_durations(self):
        for old, new in [("48480", "0"), ("48480", "288000"), ("48480", "48481"),
                         ("48480", "48000"), ("288000", "144000"), ("second 1:", "second 2:"),
                         ("480, markers", "481, markers"), ("480, markers 0", "0, markers 1"),
                         ("markers 1", "markers 73"), ("48000 Hz", "48000 Hz /private")]:
            with self.subTest(old=old, new=new), self.assertRaises(ValueError):
                interrupted_pulses(self.prefix.replace(old, new), 6)
        for text in ("", self.prefix * 2, self.prefix.splitlines()[0], self.prefix + "unexpected\n"):
            with self.assertRaises(ValueError):
                interrupted_pulses(text, 6)
