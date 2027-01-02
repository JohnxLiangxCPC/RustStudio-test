import unittest

from lite_pause_retry import interrupted
from lite_pause_report import marker_counts


class LitePauseRetry(unittest.TestCase):
    def setUp(self):
        self.weak = {
            "microphone": {s: list(range(26, 44))+list(range(72, 96)) for s in ("left", "right")},
            "system": {"left": [], "right": []},
        }

    def test_rejected_repeats_stay_with_the_original_attempt(self):
        from lite_pause_retry import verify_repeats
        first = "Lite retry repeats system 1 8 120 0\nLite retry repeats microphone unavailable"
        first += "\nLite stopped interval system 500 100 -2 0"
        saved = "Lite retry repeats system 0\nLite retry repeats microphone 0"
        text = """Lite archived Rejected repeated starts  ·  System audio  ·  1 immediately after a one-packet gap. Each repeated the previous start and length. Counted separately from missing audio.
Lite archived First rejected repeat  ·  System audio  ·  Compared with buffered audio at rejection  ·  8 identical, 120 different, 0 unavailable stereo frames
Lite archived Return to first rejected repeat  ·  System audio  ·  dequeue 500 ns, mixer delivery 100 ns, graph clock -2 frames, stream ticks 0 frames"""

        def check(trace=first, output=text, gaps=1):
            old = dict(system=dict(gaps=gaps), microphone=dict(gaps=0))
            new = dict(system=dict(gaps=0), microphone=dict(gaps=0))
            verify_repeats(trace, output, "archived", old)
            verify_repeats(saved, output, "copied", new)
            return old, new

        old, new = check()
        self.assertEqual(old["system"]["rejected_repeats"]["first"]["different"], 120)
        self.assertIsNone(old["microphone"]["rejected_repeats"])
        self.assertEqual(new["system"]["rejected_repeats"], dict(packets=0))
        # On a microphone switch the same label can describe a different device.
        # Reusing a valid first-take row on the new input must still fail.
        mic = text.replace("System audio", "Microphone")
        original = "Lite retry repeats system 0\nLite retry repeats microphone 1 8 120 0"
        original += "\nLite stopped interval microphone 500 100 -2 0"
        inputs = dict(system=dict(gaps=0), microphone=dict(gaps=1))
        verify_repeats(original, mic, "archived", inputs)
        self.assertEqual(inputs["microphone"]["rejected_repeats"]["packets"], 1)
        self.assertEqual(inputs["microphone"]["rejected_repeats"]["first_timing"]["stream_step"], 0)
        sample = original+"\nLite stopped dispatch microphone true -128"
        decision = mic+"\nLite archived First repeat dispatch  ·  Microphone  ·  same dispatch true, queue change -128 frames"
        verify_repeats(sample, decision, "archived", inputs)
        self.assertEqual(inputs["microphone"]["rejected_repeats"]["first_dispatch"],
                         dict(same_dispatch=True, queue_change=-128))
        for stale in (mic, decision.replace("-128", "128"), decision.replace("true", "false"),
                      decision.replace("First repeat dispatch", "Other")):
            with self.assertRaisesRegex(ValueError, "dispatch"):
                verify_repeats(sample, stale, "archived", inputs)
        replacement = original.replace("500 100", "40 125")
        copied = mic.replace("archived", "copied").replace("500 ns", "40 ns").replace("100 ns", "125 ns")
        verify_repeats(replacement, mic+"\n"+copied, "copied", inputs)
        self.assertEqual(inputs["microphone"]["rejected_repeats"]["first_timing"]["delivery_ns"], 125)
        with self.assertRaises(ValueError):
            verify_repeats(original, mic+"\n"+copied, "copied", inputs)
        with self.assertRaises(ValueError):
            verify_repeats(saved, mic.replace("archived", "copied"), "copied", inputs)
        for bad in (text.splitlines()[0], text.replace("120", "119"), text+"\n"+text,
                    text.replace("System audio", "Microphone"), text+"\n"+text.replace("archived", "copied")):
            with self.assertRaises(ValueError):
                check(output=bad)
        # The snapshots and reports agree even in the invalid cases.
        for frames in (96, 97, 9600, 9601):
            value = str(frames-8)
            pair = first.replace("120", value), text.replace("120", value)
            if 97 <= frames <= 9600:
                check(*pair)
            else:
                with self.assertRaisesRegex(ValueError, "first repeat length"):
                    check(*pair)
        for bad in (first.splitlines()[0], saved, first.replace(" 8 120 0", ""), first.replace("8 120", "0 0")):
            with self.assertRaises(ValueError):
                check(trace=bad)
        with self.assertRaises(ValueError):
            check(gaps=0)

    def test_archived_return_and_replacement_are_independent(self):
        from lite_pause_retry import verify_zero_returns
        first = "Lite return counts system 2 1 1 128 80 16 8 24\nLite return counts microphone 0 0 0 0"
        saved = "Lite return counts system 0 0 0 0\nLite return counts microphone 1 1 0 0"
        text = """Lite archived Input timestamp gaps  ·  System audio  ·  2 before mixing  ·  First packet entirely zero after 1 of 1 EMPTY-marked gaps (128 raw frames before clock acceptance, separate from missing frames)
Lite archived First all-zero return positions  ·  System audio  ·  Before gain 80 zero, 16 with signal, 8 missing, 24 unchecked
Lite archived Input timestamp gaps  ·  Microphone  ·  0 before mixing
Lite copied Input timestamp gaps  ·  System audio  ·  0 before mixing
Lite copied Input timestamp gaps  ·  Microphone  ·  1 before mixing"""
        def check(trace=first, output=text):
            old = dict(system=dict(gaps=2), microphone=dict(gaps=0))
            new = dict(system=dict(gaps=0), microphone=dict(gaps=1))
            verify_zero_returns(trace, output, "archived", old)
            verify_zero_returns(saved, output, "copied", new)
            return old["system"]["empty_returns"], new["microphone"]["empty_returns"]

        before, after = check()
        self.assertEqual(before["first_read"], dict(zero=80, signal=16, missing=8, unchecked=24))
        self.assertEqual(after, dict(marked=1, packets=0, frames=0))
        for altered in (first.replace("128", "129"), saved, first+"\n"+first, first.splitlines()[0],
                        first.replace("80 16 8 24", "80 16 8 25"), first.replace("80 16 8 24", "").strip()):
            with self.assertRaises(ValueError):
                check(trace=altered)
        traced = first + """
system gap trace: 2 intervals, 0 omitted
system gap markers: 0 of 2 forward gaps without a discontinuity flag
system empty markers: 1 of 2 forward gaps with an EMPTY chunk
system all-zero returns: 1 of 1 EMPTY-marked gaps, 128 raw frames before clock acceptance
system first zero return positions: before gain 80 zero, 16 with signal, 8 missing, 24 unchecked
microphone gap markers: 0 of 0 forward gaps without a discontinuity flag
microphone empty markers: 0 of 0 forward gaps with an EMPTY chunk"""
        self.assertEqual(check(trace=traced), (before, after))
        for verdict in ("accepted", "rejected"):
            raw = traced.replace("8 24", "8 24 "+verdict)+"\nsystem zero return clock: "+verdict
            line = "\nLite archived First all-zero return clock  ·  System audio  ·  "+verdict
            self.assertEqual(check(raw, text+line)[0]["first_clock"], verdict)
            for invalid in (text, text+line+line, text+line.replace("archived", "copied"),
                            text+line.replace("System audio", "Microphone"), text+line+" extra"):
                with self.assertRaises(ValueError):
                    check(raw, invalid)
            with self.assertRaises(ValueError):
                check(raw.rsplit("\n", 1)[0], text+line)
        for altered in (traced.replace("80 zero, 16", "81 zero, 15"),
                        traced.replace(" empty markers:", " removed:"),
                        traced.rsplit("\n", 1)[0]):
            with self.assertRaises(ValueError):
                check(trace=altered)
        line = text.splitlines()[1]
        for altered in (text.replace("80 zero", "81 zero"), text.replace("128 raw", "127 raw"),
                        text.replace(line, ""), text+"\n"+line, text+"\n"+line.replace("archived", "copied"),
                        text.replace(line, line.replace("System audio", "Microphone"))):
            with self.assertRaises(ValueError):
                check(output=altered)

    def test_return_audio_uses_the_reported_stereo_window_across_an_edit(self):
        import math
        from lite_pause_retry import return_audio

        sizes = [48000, 48000]
        window = dict(inside=480, first_file=1, start=47760, last_file=2, end=240)
        separate = [0.] * 192000
        for i in range(480):
            for ch, hz in enumerate((660, 440)):
                separate[2*(47760+i)+ch] = .1*math.sin(2*math.pi*i*hz/48000)
        joined = separate+[0.]*(2048*94-len(separate))
        levels = return_audio(window, sizes, separate, joined)
        self.assertEqual((levels["crossing"], levels["cut_delta"]), (True, -240))
        for ch, side in enumerate(("left", "right")):
            before, stable, after = levels[side]["mp4"]
            self.assertEqual(before+after, [0.]*4)
            self.assertAlmostEqual(stable[ch], .1, places=3)
            self.assertLess(stable[1-ch], .02)
            self.assertEqual(levels[side]["mp4"], levels[side]["aac"])
        joined[2*48000+1] += .002
        with self.assertRaisesRegex(ValueError, "differs"):
            return_audio(window, sizes, separate, joined)
        for bad in (None, dict(window, inside=479), dict(window, end=241), dict(window, first_file=0)):
            with self.assertRaises(ValueError):
                return_audio(bad, sizes, separate, joined)

    def test_return_replay_never_shifts_to_the_nearest_packet(self):
        from lite_pause_retry import compare_return_history, run
        counts = [47, 47]
        ref = [.1, -.1] * (94*1024)
        calls = []

        def decode(start, end):
            calls.append((start, end))
            pcm = ref[start*2048:end*2048]
            if start == 47:
                pcm[:2048:2] = [0.]*1024
            return pcm

        def check(delta, decoder=decode):
            return compare_return_history(counts, [48000, 48000], ref, delta, decoder)

        result = check(0)
        self.assertEqual(calls, [(0, 94), (47, 94), (46, 94), (44, 94)])
        self.assertEqual((result["packet_delta"], result["overlap"]), (-128, 352))
        cold, one, three = result["trials"]
        self.assertEqual(cold["left"]["changed"], 352)
        self.assertEqual(cold["right"]["changed"], 0)
        self.assertEqual(one["left"]["peak"], three["left"]["peak"])
        for delta, n in ((-352, 0), (-351, 1), (128, 480), (1151, 1), (1152, 0)):
            self.assertEqual(check(delta)["overlap"], n)
        with self.assertRaisesRegex(ValueError, "reference"):
            check(0, lambda a, b: [])
        with self.assertRaisesRegex(ValueError, "three prior"):
            check(0, lambda a, b: [0.] * (2048*(b-a)) if a == 44 else decode(a, b))
        with self.assertRaisesRegex(ValueError, "timed interruption"):
            run(None, None, "system", replay_return=True)

    def test_playout_checks_due_slot_counts_and_peak_breakdown(self):
        from lite_pause_retry import playout_delay

        lines = ("Lite Playout after preview  ·  61 slots checked, 1 more than 1/30 s late, 60 submitted\n"
                 "Lite Peak playout delay  ·  34.000 ms at slot 60 (before final poll 31.001 ms, "
                 "audio poll 1.900 ms, video drain 1.100 ms)")
        self.assertEqual(playout_delay(lines, 60, True)["audio_us"], 1900)
        for text, frames, failed in ((lines, 60, False), (lines, 59, True), (lines*2, 60, True),
                                     (lines.replace("slot 60", "slot 61"), 60, True),
                                     (lines.replace("31.001", "31.010"), 60, True),
                                     (lines.replace("1 more", "0 more"), 60, True)):
            with self.assertRaisesRegex(ValueError, "playout delay"):
                playout_delay(text, frames, failed)

    def test_received_silence_checks_partial_publication_and_channel_intersection(self):
        from lite_pause_retry import received_silence

        bounds = "Lite return mix bounds 480 960\n"
        line = ("Lite System audio received silence before gain  ·  Both channels zero at mix frames "
                "432..560 (end excluded, first 10 ms of stable return)  ·  80 frames in published video, 48 outside\n")
        zeros = [[128, 480], [0, 480]]
        self.assertEqual(received_silence(bounds+line, 432, zeros),
                         {"System audio": dict(start=432, frames=128, inside=80)})
        self.assertEqual(received_silence(bounds, 432, [[0, 1], [0, 0]]), {})
        for invalid in (line, bounds, bounds*2+line, bounds+line*2,
                        bounds+line.replace("80 frames", "81 frames"),
                        bounds+line.replace("432..560", "431..559"),
                        bounds+line.replace("System audio", "Microphone")):
            with self.assertRaisesRegex(ValueError, "received silence"):
                received_silence(invalid, 432, zeros)

    def test_return_zeros_require_exact_pcm_and_channel_order(self):
        from lite_pause_retry import return_zeros

        report = ("Lite Stable return leading zeros before gain (first 480 frames): "
                  "system left 0, right 479, microphone left 480, right 1\n")
        raw = "Private return zeros: 12001 0 479 480 1\n"
        self.assertEqual(return_zeros(report + raw, 12001), [[0, 479], [480, 1]])
        for invalid in (report, raw, report * 2 + raw, report + raw * 2,
                        report + raw.replace("12001", "12000"), report + raw.replace("0 479", "479 0"),
                        report.replace("left 480", "left 481") + raw.replace("480", "481")):
            with self.assertRaisesRegex(ValueError, "stable return zeros"):
                return_zeros(invalid, 12001)

    def test_return_tones_keep_both_channels_on_the_same_mix_frame(self):
        from lite_pause_retry import return_stages, run

        rows = [f"Private return tones: 46399 {shift} {route} {ch} {route}.{ch} {ch}.{route}"
                for shift in (-2, 0, 1) for route in range(2) for ch in range(2)]
        stages = return_stages("\n".join(rows), 46399)
        self.assertEqual(stages["input"]["right"][1], [.1, 1.1])
        self.assertEqual(stages["limited"]["left"][0], [0., .1])
        for invalid in (rows[:-1], rows + rows[:1], rows[::-1], [rows[0].replace("46399", "46400")]+rows[1:],
                        [rows[0].replace("0.0", "nan")]+rows[1:]):
            with self.assertRaises(ValueError):
                return_stages("\n".join(invalid), 46399)
        with self.assertRaisesRegex(ValueError, "explicit stereo order"):
            run(None, None, "mic", return_tones=True)

    def test_relink_only_command_order(self):
        from lite_pause_retry import return_commands, run

        left = dict(FL=(10, 15), FR=(15, 21))
        right = dict(FL=(22, 26), FR=(10, 20))
        both = dict(FL=(12, 16), FR=(10, 15))
        self.assertEqual(return_commands("left", left)["right"], [5, 11])
        self.assertEqual(return_commands("right", right)["left"], [12, 16])
        self.assertEqual(return_commands("parallel", both)["left"], [2, 6])
        for order, spans in (("left", right), ("right", both), ("parallel", left),
                             ("left", dict(FL=(10, 10), FR=(11, 20))), ("right", {})):
            with self.assertRaises(ValueError):
                return_commands(order, spans)
        with self.assertRaisesRegex(ValueError, "timed cut"):
            run(None, None, "system", cut_order="right")

    def test_cut_delay_requires_both_edited_takes(self):
        from lite_pause_retry import run
        for amount in (549, 721, 650.5):
            with self.assertRaisesRegex(ValueError, "cut return"):
                run(None, None, "mic", cut_delay_ms=amount, aac_edits=True, two_files=True)
        for case, keep, edited in (("clean", True, True), ("mic", False, True), ("system", True, False)):
            with self.assertRaisesRegex(ValueError, "cut return"):
                run(None, None, case, cut_delay_ms=640, aac_edits=edited, two_files=keep)

    def test_saved_return_offsets_use_edits_preroll_and_exclusive_end(self):
        from lite_pause_retry import saved_return

        edits = [dict(frames=48000), dict(frames=48000)]

        def check(stable, inside, files=""):
            text = (f"Lite Longest recovered wait in full mix at 48 kHz: start frame 1, stable from frame {stable}, "
                    f"{stable-1} missing, 0 briefly complete\nLite return mix bounds 120 94520\n"
                    f"Lite Stable 10 ms after longest recovered wait (stereo frames): "
                    f"{inside} in published MP4s, {480-inside} outside")
            if files:
                text += f"\nLite Saved return at 48 kHz: {files} (end excluded)"
            return saved_return(text, edits)

        self.assertIsNone(saved_return("", edits))
        self.assertEqual(check(94520, 0)["inside"], 0)
        self.assertEqual(check(60, 420, "00001.mp4 frame 1600 to 00001.mp4 frame 2020")["start"], 1600)
        self.assertEqual(check(46040, 480, "00001.mp4 frame 47520 to 00001.mp4 frame 48000")["last_file"], 1)
        self.assertEqual(check(46519, 480, "00001.mp4 frame 47999 to 00002.mp4 frame 479")["last_file"], 2)
        self.assertEqual(check(94519, 1, "00002.mp4 frame 47999 to 00002.mp4 frame 48000")["inside"], 1)
        with self.assertRaises(ValueError):
            check(94519, 0)
        with self.assertRaises(ValueError):
            check(46040, 480, "00001.mp4 frame 47520 to 00002.mp4 frame 0")

    def test_after_preview_wait_does_not_use_saved_video_or_cap_charged_time(self):
        from lite_pause_report import worker_timing

        line = "Lite worker timing ns 2000 190 4000 1000 150 2200"
        self.assertIsNone(worker_timing("Lite saved 12 frames"))
        self.assertEqual(worker_timing(line), dict(lifetime=[2000, 190, 4000], recording=[1000, 150, 2200]))
        self.assertEqual(worker_timing(line.replace("2200", "0"))["recording"][2], 0)
        for bad in (line+"\n"+line, line+" 0", line[:-5], line.replace("2200", "4001"),
                    line.replace("150", "191"), line.replace("1000", "2000"), line.replace("1000", "0")):
            with self.assertRaisesRegex(ValueError, "worker timing"):
                worker_timing(bad)

    def test_edited_windows_keep_the_cut_and_only_fill_the_unpresented_tail(self):
        from array import array
        from lite_pause_retry import edited_window_pcm, paired_marker
        from recording_content import LEAD_IN, weak_stereo_windows

        sizes = [48000, 6400]
        frames = sum(sizes)-LEAD_IN
        original = array("f", [0.]) * (sum(sizes)*2)
        original[96000] = 0.5
        full = original + array("f", [0.25]) * (896*2)
        padded = edited_window_pcm(original, full, frames)
        self.assertEqual(len(original), 108800)
        self.assertEqual(padded[:len(original)], original)
        self.assertFalse(any(padded[len(original):]))
        self.assertEqual(weak_stereo_windows(padded, frames), weak_stereo_windows(full, frames))
        info = paired_marker(padded, full, sizes, frames, 46400, "left", edited=True)
        self.assertEqual(info["restart_frames"], 480)
        with self.assertRaises(ValueError):
            paired_marker(padded, full, sizes, frames, 46400, "left")
        for short, raw in [(original[:-2], full), (original, full[:-2]), (full, full)]:
            with self.assertRaises(ValueError):
                edited_window_pcm(short, raw, frames)

    def test_playback_uses_file_local_edits_without_realigning_a_shift(self):
        from array import array
        from lite_pause_retry import player_windows

        blank = array("f", [0.])
        ref = blank * (6*2048)
        ref[9601] = 0.75
        lengths = [4800, 960]
        segments = [dict(padding=320), dict(padding=384)]
        first, second = ref[:9600], ref[9600:11520]
        raw = first + blank*640

        def check(parts, **options):
            return player_windows(parts, segments, lengths, ref, **options)

        measured = check([raw, second])
        self.assertEqual(measured["changed"], {})
        a, b = measured["files"]
        self.assertEqual([a["frames"], b["offset"], b["raw_peak"], b["peak"]], [5120, 320, .75, 0.])
        second[1] = 0.
        b = check([first, second], exact=True)["files"][1]
        self.assertEqual([b["count"], b["first"], b["last"], b["peak"]], [1, 0, 0, .75])
        with self.assertRaises(ValueError):
            check([raw, second], exact=True)
        for parts in ([first], [first, second, second], [first, second[:-2]],
                      [raw+blank*2, second], [first, second+array("f", [float("nan"), 0.])]):
            with self.assertRaises(ValueError):
                check(parts)

    def test_players_require_edited_audio(self):
        from lite_pause_retry import run
        with self.assertRaisesRegex(ValueError, "players require"):
            run(None, None, "mic", players=True)

    def test_interrupted_duration_excludes_one_lead_and_all_unpublished_frames(self):
        from lite_pause_retry import interrupted_pictures, run

        for n in (1, 2):
            frames = (n+1)*30-1
            text = f"Lite submitted audio: {frames*1600} stereo frames, {n*48000-1600} published, 48000 outside"
            self.assertEqual(interrupted_pictures(text, n), frames)
            for bad in (text.replace("48000 outside", "0 outside"), text.replace("48000 outside", "1 outside"),
                        text.replace(" published", "0 published"), text+"\n"+text):
                with self.assertRaises(ValueError):
                    interrupted_pictures(bad, n)
            with self.assertRaises(ValueError):
                interrupted_pictures(text, 3-n)
        for case, edited in [("mic", False), ("access-clean", True)]:
            with self.assertRaisesRegex(ValueError, "two published files"):
                run(None, None, case, aac_edits=edited, two_files=True)

    def test_original_needs_a_return_before_the_terminal_loss(self):
        self.assertEqual(interrupted(self.weak, 96, "microphone"), [[26, 44], [72, 96]])
        self.weak["microphone"]["right"] = list(range(26, 44))
        with self.assertRaises(ValueError):
            interrupted(self.weak, 96, "microphone")

    def test_recovery_must_be_stereo(self):
        self.weak["system"]["right"] = list(range(47, 69))
        with self.assertRaisesRegex(ValueError, "stable tones"):
            interrupted(self.weak, 96, "microphone")

    def test_peer_must_remain_audible(self):
        self.weak["system"]["left"] = [84]
        with self.assertRaisesRegex(ValueError, "other input"):
            interrupted(self.weak, 96, "microphone")

    def test_reject_early_end(self):
        with self.assertRaisesRegex(ValueError, "terminal"):
            interrupted(self.weak, 98, "microphone")

    def test_saved_and_archived_are_independent(self):
        text = """Lite archived Input timestamp gaps  ·  System audio  ·  0 before mixing, widest 0 frames  ·  0 matched
Lite archived Input timestamp gaps  ·  Microphone  ·  1 before mixing, widest 9216 frames  ·  1 with a PipeWire stream pause
Lite copied Input timestamp gaps  ·  Microphone  ·  0 before mixing, widest 0 frames  ·  0 matched
Lite copied Input timestamp gaps  ·  System audio  ·  1 before mixing, widest 9216 frames  ·  1 with a PipeWire stream pause"""
        self.assertEqual(marker_counts(text, ["microphone"], "archived")["microphone"]["marked"], 1)
        self.assertEqual(marker_counts(text, ["system"], "copied")["microphone"]["marked"], 0)
        for bad in [text.replace("copied", "archived"), text.replace("archived", "copied"), text+text]:
            with self.assertRaises(ValueError):
                marker_counts(bad, ["microphone"], "archived")
        with self.assertRaises(ValueError):
            marker_counts(text, ["microphone"], "copied")

    def test_compare_retry_reports_to_their_own_original_packets(self):
        from lite_pause_retry import verify_runs
        text = """Lite archived Input timestamp gaps  ·  System audio  ·  2 before mixing  ·  Gap runs 2, longest 1 in a row
Lite copied Input timestamp gaps  ·  System audio  ·  2 before mixing  ·  Gap runs 1, longest 2 in a row"""
        trace = """system gap trace: 2 intervals, 0 omitted
system gap late: 0 packet 12 unavailable
system gap late: 1 packet 33 unavailable
system gap position: 0 starts -2 for 512 frames
system gap position: 1 starts 45 for 1024 frames
system pause return: 0 dequeue
system pause return: 1 dequeue"""
        row = dict(gaps=2, widest=1024, marked=2, pause_frames=1536)
        verify_runs(text, trace, "archived", "system", row)
        self.assertEqual((row["runs"], row["pause_packets"]), ([2, 1], [12, 33]))
        verify_runs(text, trace.replace("33", "13"), "copied", "system", row)
        self.assertEqual(row["runs"], [1, 2])
        for bad in ("13", "12", "11"):
            with self.assertRaises(ValueError):
                verify_runs(text, trace.replace("33", bad), "archived", "system", row)
        for bad in (trace.replace("512", "511"), trace.replace("0 omitted", "1 omitted"),
                    trace.replace("return: 1", "return: 2")):
            with self.assertRaises(ValueError):
                verify_runs(text, bad, "archived", "system", row)

    def test_repeated_pause_empty_supports_partial_coverage(self):
        from lite_pause_access import pause_empty
        text = ("Lite copied Pause and EMPTY  ·  Microphone  ·  1 of 2 pause-marked gaps also flagged EMPTY"
                "  ·  EMPTY overlaps 128 of 480 raw gap frames with known positions")
        row = dict(marked=2, pause_frames=960)
        self.assertEqual(pause_empty(text, "microphone", row, archived=False), dict(positioned=480, overlap=128))
        for bad in (text.replace("1 of 2", "3 of 2"), text.replace("1 of 2", "1 of 3"), text.replace("480", "961")):
            with self.assertRaises(ValueError):
                pause_empty(bad, "microphone", row, archived=False)

    def test_input_marker_can_trace_a_single_switch_without_extra_interruptions(self):
        from pathlib import Path
        from unittest.mock import patch
        from lite_pause_retry import run

        def complete(lite, portal, rate, row, **options):
            row["stage"] = "complete"

        with patch("pipewire_retry_recording.trial", side_effect=complete):
            for case in ("switch-clean", "switch-mic", "switch-system"):
                row = run(Path(__file__), Path(__file__), case, input_marker=True)
                self.assertTrue(row["input_marker"])
                self.assertNotIn("repeat", row)
            row = run(Path(__file__), Path(__file__), "switch-mic", input_marker=True,
                      aac_edits=True, system_hz=2640)
            self.assertEqual(row["system_hz"], 2640)
            self.assertTrue(row["aac_edits"])
            for options in (dict(), dict(players=True, input_marker=True),
                            dict(input_marker=True, retry_delay_ms=140)):
                with self.assertRaises(ValueError):
                    run(None, None, "switch-mic", aac_edits=True, system_hz=2640, **options)
            with self.assertRaisesRegex(ValueError, "microphone switch"):
                run(None, None, "mic", input_marker=True)

    def test_early_first_outage_requires_a_repeated_first_take(self):
        from lite_pause_retry import run
        for repeat, delay in ((None, 100), ("retry", 100), ("both", 0), ("first", 300)):
            with self.assertRaisesRegex(ValueError, "early first interruption"):
                run(None, None, "switch-system", repeat=repeat, first_delay_ms=delay)

    def test_early_first_outage_leaves_retry_and_reconnect_delays_unchanged(self):
        from unittest.mock import patch, call
        from lite_pause_access import observe_link
        with patch("lite_pause_access.interrupt") as change, patch("lite_pause_access.time.sleep") as wait:
            for options, start, retry in (({}, .20, .30), (dict(first_delay_ms=100), .10, .30),
                                          (dict(first_delay_ms=100, retry_delay_ms=140), .10, .14)):
                row = dict(repeat="both", **options)
                for first in (True, False):
                    observe_link(row, None, None, None, "system", None, None, first=first)
                self.assertEqual(wait.call_args_list, [call(start), call(.15), call(retry), call(.15)])
                self.assertEqual(change.call_count, 4)
                change.reset_mock()
                wait.reset_mock()

    def test_repeated_interruptions_require_two_access_attempts(self):
        from lite_pause_retry import run
        for case in ("access-clean", "switch-clean", "mic", "system"):
            with self.assertRaises(ValueError):
                run(None, None, case, repeat="both")
