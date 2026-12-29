"""Counterexamples for the recovered Linux recording verifier."""
import math
from pathlib import Path
import tempfile
import unittest

from recording_content import LEAD_IN, recovery_edges
from pipewire_retry_recording import (active_offsets, align, cancel_report, capture_links,
                                      check_staggered_return, collision_report, failed_mix,
                                      channel_boundaries, combined_gap, connect_channels, retained_files,
                                      dropout, follower_edges, input_gap, inventory, native_span, return_timing,
                                      packet_pair, restore_links, retry_report, return_payload, schedule,
                                      retry_budget, retry_commands, retry_tail, route_window, stereo_bookends, tail_error)


def output(fps):
    return f"""Retry requires the original PipeWire microphone.
Software preflight: first
Recording interrupted: PipeWire microphone stopped delivering audio
Linux retry budget at {fps} fps: {fps-fps//30} saved, {1+fps//30} unconfirmed, {fps-1} unused by whole-second rounding, up to {3*fps} new frames.
Retry after {fps+1} submitted frames, up to 3 s.
Software preflight: second
Playout start: 10.000 ms of common audio lead applied, first deadline in {40+1000/fps:.3f} ms
Playout wake: {3*fps} slots, mean 0.010 ms late, 0 over 1/{fps} s, peak 1.000 ms at slot 4 (before poll 0.000 ms late, audio poll 3.540 ms, video drain 0.000 ms)
Audio at peak wake: slot 4, lock 0.010 ms, wait 3.000 ms (budget 4.000 ms), drain 0.530 ms
system: 144000/144000 aligned frames, missing 0
microphone: 143990/144000 aligned frames, missing 10
Both inputs missing: 0 stereo frames
Source pictures: {3*fps} submitted, repeats 0
Recovery completed separately."""


class RestartedAudio(unittest.TestCase):
    def test_decode_reads_only_the_requested_units(self):
        from io import BytesIO
        from unittest.mock import patch
        from pipewire_retry_recording import decode_packets

        stream = BytesIO(b"aaaBBBBcc")
        with patch("pipewire_retry_recording.sp.check_output", return_value=bytes(2048*4)) as run:
            self.assertEqual(len(decode_packets(stream, [0, 3, 7, 9], 1, 2)), 2048)
            self.assertEqual(run.call_args.kwargs["input"], b"BBBB")
            for bounds in ((-1, 1), (2, 2), (0, 4), (1, 3)):
                with self.assertRaises(ValueError):
                    decode_packets(stream, [0, 3, 7, 9], *bounds)
            with self.assertRaises(ValueError):
                decode_packets(stream, [0, 12], 0, 1)

    def test_restart_preserves_grid_and_excludes_only_history_and_final_padding(self):
        from pipewire_retry_recording import replay_cuts

        ref = [0.] * (96*2048)
        calls = []

        def decode(a, b):
            calls.append((a, b))
            data = ref[a*2048:b*2048]
            data[0] = 10.
            data[3*2048+1] = .25
            data[-1] = -.75
            return data

        pcm, cuts = replay_cuts([47, 47, 2], 96000, 3, ref, decode)
        self.assertEqual(calls, [(44, 94), (91, 96)])
        self.assertEqual(len(pcm), len(ref))
        self.assertEqual([pcm[i*2048+1] for i in (47, 94)], [.25, .25])
        self.assertEqual([(c["start"], c["frames"]) for c in cuts], [(46528, 48128), (94656, 1344)])
        self.assertEqual([c["first_peak"] for c in cuts], [.25, .25])
        self.assertEqual([c["rest_peak"] for c in cuts], [.75, 0.])

    def test_reject_missing_history_short_output_or_invalid_presentation(self):
        from pipewire_retry_recording import replay_cuts

        ref = [0.] * (96*2048)
        for counts, frames, n in [([1, 95], 96000, 3), ([96], 96000, 0),
                                 ([47, 49], 96000, -1), ([47, 49], 98000, 1)]:
            with self.assertRaisesRegex(ValueError, "invalid continuous"):
                replay_cuts(counts, frames, n, ref, lambda a, b: [])
        with self.assertRaisesRegex(ValueError, "incomplete restarted"):
            replay_cuts([47, 49], 96000, 0, ref, lambda a, b: ref[:-1])


class WeakPositions(unittest.TestCase):
    def setUp(self):
        self.audio = dict(windows=200)
        for mode in ("independent", "continuous"):
            self.audio[mode] = {name: dict(left=[], right=[]) for name in ("system", "microphone")}
        self.segments = [dict(audio_packets=n) for n in (47, 47, 2)]

    def test_compare_modes_across_aac_cut_and_partial_final_packet(self):
        from pipewire_retry_recording import weak_positions

        self.audio["independent"]["system"]["left"] = [96, 99, 199]
        self.audio["continuous"]["microphone"]["right"] = [96, 100]
        results = weak_positions(self.audio, self.segments, {46079, 46080, 46559, 46560})
        self.assertEqual([r["start"] for r in results], [46080, 47520, 48000, 95520])
        self.assertEqual([r["restart_frames"] for r in results], [32, 32, 0, 160])
        self.assertEqual(results[0]["files"], [dict(file="00001.mp4", start=47680, frames=448),
                                               dict(file="00002.mp4", start=0, frames=32)])
        self.assertEqual(results[0]["shared_frames"], 2)
        self.assertEqual(results[0]["independent"], ["system_left"])
        self.assertEqual(results[0]["continuous"], ["microphone_right"])
        self.assertEqual(results[1]["continuous"], [])
        self.assertEqual(results[2]["independent"], [])

    def test_edit_list_maps_weak_positions_to_presented_frames_and_coded_samples(self):
        from pipewire_retry_recording import weak_positions

        edits = [dict(start=0, frames=48000, leading=0, padding=128),
                 dict(start=48000, frames=48000, leading=2944, padding=256),
                 dict(start=96000, frames=1600, leading=2816, padding=704)]
        self.audio["independent"]["system"]["left"] = [96, 197]
        first, last = weak_positions(self.audio, self.segments, {94560}, edits=edits)
        self.assertEqual(first["files"], [
            dict(file="00001.mp4", start=47680, media_start=47680, frames=320),
            dict(file="00002.mp4", start=0, media_start=2944, frames=160)])
        self.assertEqual(last["files"], [
            dict(file="00003.mp4", start=160, media_start=2976, frames=480)])
        self.assertEqual((first["restart_frames"], last["restart_frames"], last["shared_frames"]), (0, 0, 1))
        for bad in (edits[:-1], [edits[0], dict(edits[1], leading=3072), edits[2]],
                    [*edits[:2], dict(edits[2], start=96001)],
                    [*edits[:2], dict(edits[2], frames=1599, padding=705)]):
            with self.assertRaisesRegex(ValueError, "AAC edit"):
                weak_positions(self.audio, self.segments, set(), edits=bad)

    def test_require_unique_complete_windows_and_matching_duration(self):
        from pipewire_retry_recording import weak_positions

        self.assertEqual(weak_positions(self.audio, self.segments, set()), [])
        with self.assertRaises(ValueError):
            weak_positions(self.audio, self.segments[:-1], set())
        with self.assertRaises(ValueError):
            weak_positions(self.audio, self.segments, {96000})
        for indices in ([0, 0], [-1], [200], [2, 1]):
            self.audio["independent"]["system"]["right"] = indices
            with self.assertRaises(ValueError):
                weak_positions(self.audio, self.segments, set())


class UnilateralLoss(unittest.TestCase):
    def setUp(self):
        self.text = ("system mix losses: 2 spans\n"
                     "system mix loss: 448 for 32 frames, observed\n"
                     "system mix loss: 480 for 512 frames, unseen\n"
                     "microphone mix losses: 1 spans\n"
                     "microphone mix loss: 960 for 64 frames, unseen\n")
        self.shared = set(range(960, 992))
        self.windows = [dict(start=i, shared_frames=32 if i == 960 else 0,
                             independent=["system_left"], continuous=["system_right"])
                        for i in (0, 480, 960, 1440)]
        self.take = dict(mix_frames=1920, system=544, microphone=64, both=32,
                         standalone=dict(weak_positions=self.windows))
        self.edge = dict(start=448, frames=544, xrun_delta=2, wait_ns=11000000, prior_frames=512,
                         window="matched", aligned=True)
        self.edges = dict(system=[self.edge], microphone=[])

    def parse(self):
        from pipewire_retry_recording import unilateral_losses
        return unilateral_losses(self.text, self.take, self.shared, self.edges)

    def test_two_windows_one_exclusive_gap_and_one_unrelated_window(self):
        result = self.parse()
        run, = result["system"]
        self.assertEqual((run["start"], run["frames"]), (448, 512))
        self.assertTrue(run["gap"]["waited_period"] and run["gap"]["aligned"])
        self.assertEqual(run["gap"]["xrun_delta"], 2)
        self.assertEqual(result["microphone"], [dict(start=992, frames=32, gap=dict(status="unmatched"))])
        self.assertEqual([(w["system"], w["microphone"], w["shared"]) for w in result["windows"]],
                         [(32, 0, 0), (480, 0, 0), (0, 32, 32), (0, 0, 0)])
        self.assertEqual(result["windows"][1]["continuous"], ["system_right"])

    def test_verify_wait_categories_per_position_and_reject_duplicate_reports(self):
        from pipewire_retry_recording import check_recording_waits
        self.edges["system"] += [
            dict(self.edge, start=959, frames=1),
            dict(self.edge, start=992, frames=1, wait_ns=None),
            dict(self.edge, start=993, frames=1, wait_ns=0)]
        exclusive = dict(system={447, 448, 959, 992, 993}, microphone=set())
        text = ("System audio capture wait overlap for 5 single-input missing frames. "
                "At least one packet period 1, shorter 1, unmeasured 1, ambiguous timestamp gap 1, "
                "no timestamp gap 1.\n")
        self.assertEqual(check_recording_waits(text, set(), exclusive, self.edges), 1)
        for invalid in ("", text*2, text.replace("shorter 1", "shorter 2")):
            with self.assertRaisesRegex(ValueError, "incorrect recording wait"):
                check_recording_waits(invalid, set(), exclusive, self.edges)

    def test_unique_ambiguous_and_unmatched_ranges_are_separate(self):
        self.edge.update(frames=300, window="unmatched", xrun_delta=None, wait_ns=None)
        self.edge.pop("aligned")
        self.edges["system"].append(dict(self.edge, start=648, frames=200))
        runs = self.parse()["system"]
        self.assertEqual([(r["frames"], r["gap"]["status"]) for r in runs],
                         [(200, "unique"), (100, "ambiguous"), (100, "unique"), (112, "unmatched")])
        self.assertIsNone(runs[0]["gap"]["waited_period"])
        self.assertIsNone(runs[0]["gap"]["aligned"])
        self.assertIsNone(runs[2]["gap"]["xrun_delta"])

    def test_shifted_shared_positions_stale_windows_and_incomplete_reports(self):
        self.shared = set(range(961, 993))
        with self.assertRaisesRegex(ValueError, "positions disagree"):
            self.parse()
        self.shared = set(range(960, 992))
        self.windows[2]["shared_frames"] = 31
        with self.assertRaisesRegex(ValueError, "weak window"):
            self.parse()
        for self.text in ("", "system mix losses: unavailable\nmicrophone mix losses: unavailable\n"):
            with self.assertRaisesRegex(ValueError, "complete per-input"):
                self.parse()


class PressureControl(unittest.TestCase):
    def test_plan_reverses_both_placement_and_priority(self):
        from pipewire_retry_recording import recording_pressure

        block = [("idle", 0), ("separate", 0), ("shared", 0), ("shared", 19)]
        for i, (mode, nice) in enumerate(block + block[::-1], 1):
            self.assertEqual(recording_pressure(i), dict(attempt=i, mode=mode, worker_nice=nice))
        for attempt in (0, 9):
            with self.assertRaises(ValueError):
                recording_pressure(attempt)

    def test_pin_only_capture_and_check_every_external_thread(self):
        from unittest.mock import Mock, patch
        from pipewire_retry_recording import pressure_placement

        task = Path("/proc/10/task/11/schedstat")
        cpus = {0: {0, 1}, 10: {0, 1}, 11: {0, 1}, 20: {1}, 21: {1}}
        encoder = Mock(pid=20)
        encoder.poll.return_value = None
        load = ((0, 1), object(), encoder)
        with (patch("os.sched_getaffinity", side_effect=cpus.__getitem__),
              patch("os.sched_setaffinity", side_effect=cpus.__setitem__) as pin,
              patch.object(Path, "read_bytes", return_value=b"pipewire-audio"),
              patch.object(Path, "iterdir", return_value=[Path("20"), Path("21")])):
            pressure_placement(task, load, apply=True)
            pressure_placement(task, load)
            pin.assert_called_once_with(11, {0})
            with self.assertRaisesRegex(ValueError, "already pinned"):
                pressure_placement(task, load, apply=True)
            cpus[21] = {0, 1}
            with self.assertRaisesRegex(ValueError, "external encoder"):
                pressure_placement(task, load)
            pressure_placement(task, ((0, 0), None, None))
            cpus[11] = {1}
            with self.assertRaisesRegex(ValueError, "capture placement"):
                pressure_placement(task, load)


class ContinuousRecording(unittest.TestCase):
    def setUp(self):
        self.take = dict(both=32, system=32, microphone=32, mix_frames=96000, fps=60, retry_frames=120)
        self.cycles = {"system": [], "microphone": []}
        self.text = ("Shared mix trace: 1 intervals, 0 omitted\nBoth inputs missing: 32 stereo frames\n"
                     "Shared mix gap: 0 starts 960 for 32 frames\n")
        for name in self.cycles:
            self.text += (f"{name} input: 90 packets, forward gaps 0, widest 0 frames,\n"
                          f"{name} gap trace: 0 intervals, 0 omitted\n"
                          f"{name} missing frames: expired 0, holes 0, underrun 32\n")

    def parse(self, text):
        from pipewire_retry_recording import continuous_audio
        return continuous_audio(text, self.take, self.cycles)

    def test_shared_without_input_jump_is_unmatched(self):
        result = self.parse(self.text)
        self.assertEqual(result["shared_scheduling"]["unmatched"], 32)
        self.assertEqual(result["system"]["underrun"], 32)
        self.assertNotIn("refresh", result["microphone"])

    def test_video_slot_excludes_previously_fetched_blocks(self):
        text = self.text + ("system pre-mix refresh: 1 attempts, 1 extensions, 928 of 960 pending frames covered\n"
                            "system refresh outcome: exchanged 1 attempts, 960 pending frames\n")
        self.assertEqual(self.parse(text)["system"]["refresh"]["covered"], 928)
        larger = text.replace("928 of", "929 of").replace("960 pending", "961 pending")
        for bad in [larger, text.replace("928 of", "927 of"), text.replace("underrun 32", "underrun 31"),
                    text.replace("forward gaps 0", "forward gaps 1")]:
            with self.assertRaises(ValueError):
                self.parse(bad)
        self.take.update(fps=30, retry_frames=60)
        self.assertEqual(self.parse(larger)["system"]["refresh"]["covered"], 929)


class Retry(unittest.TestCase):
    def test_initial_interruption_after_rotation_uses_the_presented_track_length(self):
        report = """Published mix (48000 Hz, end excluded): 0..94400 of 97920 stereo frames, 3520 after the published range
Interrupted mix (48 kHz, before volume). May include unsaved audio.
Microphone missing 44400 frames (925 ms), longest 925 ms at 00:00:01.115
Microphone loss in frames: expired 0, holes 0, underrun 44400 (0 arrived late)
Interrupted input coverage: 97920 mixed, 0 preroll, 44400 incomplete, longest 44400 from 53520 at 48000 Hz
Longest input gap (stereo frames): 40880 in published MP4s, 3520 outside
Published gap range: 00002.mp4 frame {} to 00002.mp4 frame {} (end excluded)"""
        for fps in (30, 60):
            files = [dict(video_packets=fps, audio_packets=47)] * 2
            for edited, start in ((True, 7120), (False, 6992)):
                text = report.format(start, start+40880)
                gap = failed_mix(text, fps, 61*fps//30, files, edited=edited)["gap"]
                self.assertEqual(gap["files"], [dict(file="00002.mp4", start=start, frames=40880)])
                self.assertEqual(gap["carry_frames"], 320)
                with self.assertRaises(ValueError):
                    failed_mix(text, fps, 61*fps//30, files, edited=not edited)

    def test_failed_mix_uses_the_published_video_cut_without_aac_overhang(self):
        report = """Published mix (48000 Hz, end excluded): 0..46400 of 67200 stereo frames, 20800 after the published range
Interrupted mix (48 kHz, before volume). May include unsaved audio.
Microphone missing 5760 frames (120 ms), longest 120 ms at 00:00:00.920
Microphone loss in frames: expired 0, holes 0, underrun 5760 (0 arrived late)
Interrupted input coverage: 67200 mixed, 0 preroll, 5760 incomplete, longest 5760 from 44160 at 48000 Hz
Longest input gap (stereo frames): 2240 in published MP4s, 3520 outside
Published gap range: 00001.mp4 frame 45760 to 00001.mp4 frame 48000 (end excluded)"""
        for fps in (30, 60):
            first = dict(video_packets=fps, audio_packets=47)
            for edited in (True, False):
                def check(text, cut="microphone", files=(first,)):
                    return failed_mix(text, fps, 7*fps//5, files, edited=edited, cut=cut)

                gap = check(report)["gap"]
                self.assertEqual(gap["files"], [dict(file="00001.mp4", start=45760, frames=2240)])
                self.assertEqual(gap["submitted_unpublished_frames"], 3520)
                line = report.splitlines()[0]
                self.assertEqual(check(line, None)["tail"], 20800)
                for bad in (line, report.replace(line, ""), line+"\n"+report,
                            report.replace("46400", "46528").replace("20800", "20672"),
                            report.replace("2240", "2368").replace("3520", "3392").replace("frame 48000", "frame 48128"),
                            report.replace("0..46400", "1..46401"), report.replace("20800", "20799"),
                            report.replace("67200 mixed", "67680 mixed"), report.split("Longest input gap")[0]):
                    with self.subTest(bad=bad), self.assertRaises(ValueError):
                        check(bad)
                with self.assertRaises(ValueError):
                    check(report, "system")
                with self.assertRaises(ValueError):
                    check(report, files=[first, dict(video_packets=3, audio_packets=5)])

    def test_collision_is_a_failure_even_when_the_partial_file_was_synced(self):
        for fps in (30, 60):
            text = output(fps).split("Playout start:")[0] + f"""Source pictures: {3*fps//2} submitted, repeats 0
Published video 720p{fps} segments=1 duration_ms=1000
Recording directory: recovered
Published MP4: 00001.mp4
MP4 segment 2 failed while publishing 00002.mp4. 00002.partial.mp4 was finalized and synced."""
            folder = Path("recovered")
            _, _, row = collision_report(text, fps, folder)
            self.assertEqual(row["retry_frames"], 3*fps//2)
            for bad in (text.replace("segments=1", "segments=2"), text.replace("00001.mp4", "00002.mp4"),
                        text.replace("was finalized and synced", "may be unplayable"),
                        text + "\nRecovery completed separately.", text + "\nStop to final MP4: 1 ms",
                        text.replace(f"{3*fps//2} submitted", f"{3*fps} submitted")):
                with self.assertRaises(ValueError):
                    collision_report(bad, fps, folder)

    def test_retry_diagnostics_are_limited_to_the_current_attempt(self):
        from pipewire_retry_recording import retry_exit
        first = output(30).split("Retry after ")[0]
        self.assertEqual(retry_exit(first, 1), dict(status=1, retry=False, signals=[]))
        retry = first+"Retry after 31 submitted frames, up to 3 s.\nRecording directory: /private/take\n"
        self.assertEqual(retry_exit(retry, None), dict(status=None, retry=True, signals=[]))
        text = retry+"Linux software encoder queue full at playout deadline\nMP4 segment 2 failed while publishing"
        self.assertEqual(retry_exit(text, 1), dict(status=1, retry=True, signals=["queue", "publication"]))

    def test_retry_command_diagnostics_exclude_port_names_and_external_paths(self):
        from subprocess import CalledProcessError
        from pipewire_retry_recording import retry_exit
        failure = CalledProcessError(2, ("pw-link", "-d", "private:mic", "private:input"))
        self.assertEqual(retry_exit("", None, failure),
                         dict(status=None, retry=False, signals=[],
                              command=dict(tool="pw-link", status=2, action="disconnect")))
        for cmd in (["/private/tool", "private:input"], "pw-link -d private:mic", []):
            self.assertEqual(retry_exit("", 1, CalledProcessError(3, cmd))["command"],
                             dict(tool="other", status=3))

    def test_command_is_delivered_once_and_rejects_an_exited_reader(self):
        import subprocess
        import sys
        from pipewire_retry_recording import send_retry_command
        script = "import sys; sys.exit(17 if sys.stdin.buffer.readline() == b'cancel\\n' else 2)"
        with subprocess.Popen([sys.executable, "-c", script], stdin=subprocess.PIPE) as child:
            send_retry_command(child, b"cancel\n")
            self.assertEqual(child.wait(timeout=5), 17)
            with self.assertRaises(BrokenPipeError):
                send_retry_command(child, b"\n")

    def test_cancelled_picker_cannot_report_a_replacement(self):
        for fps in (30, 60):
            msg = "Recording recovery cancelled. No replacement recording created."
            text = output(fps).split("Playout start:")[0] + "Second picker pending.\n" + msg
            _, row = cancel_report(text, fps)
            self.assertEqual(row, dict(submitted=fps+1, remaining=3, saved=fps-fps//30))
            for bad in (text.replace(msg, ""), text + msg, text.replace("Second picker pending.", ""),
                        text + "\nRecovery completed separately.", text + "\nLinux AAC edits: 0",
                        text + "\nSource pictures: 1 submitted", text + "\nStop to final MP4",
                        text + "\nPublished mix (48000 Hz, end excluded): 0..0",
                        text + "\nPublished MP4: 00001.mp4", text + "\nInterrupted input coverage:"):
                with self.assertRaises(ValueError):
                    cancel_report(bad, fps)
            with self.assertRaises(ValueError):
                retry_report(text, fps)

    def test_cancelled_mix_preserves_the_saved_and_unsaved_parts_of_the_gap(self):
        from pipewire_retry_recording import check_cancelled_mix
        gap = dict(start=54000, frames=43920, files=[dict(frames=40400)], outside_published_frames=3520)
        data = dict(saved=94400, mixed=97920, tail=3520, gap=gap, ending=dict(microphone=gap))
        check_cancelled_mix(data)
        with self.assertRaises(ValueError):
            check_cancelled_mix(dict(data, ending=dict(system=gap)))
        for bad in (None, dict(gap, start=54001), dict(gap, outside_published_frames=3519),
                    dict(gap, files=[]), dict(gap, files=[dict(frames=40401)])):
            with self.assertRaises(ValueError):
                check_cancelled_mix(dict(data, gap=bad))

    def test_cancelled_picker_includes_partial_and_rejects_replacement(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root) / "first"
            folder.mkdir()
            (folder / "00001.mp4").write_bytes(b"original")
            part = folder / "00002.partial.mp4"
            part.touch()
            original = retained_files(folder)
            part.write_bytes(b"changed")
            self.assertNotEqual(original, retained_files(folder))
            replacement = Path(root) / "recovered"
            replacement.mkdir()
            with self.assertRaises(ValueError):
                retained_files(folder)
            replacement.rmdir()
            replacement.symlink_to(folder / "absent")
            with self.assertRaises(ValueError):
                retained_files(folder)

    def test_rates_and_partial_second(self):
        for fps in (30, 60):
            row = retry_report(output(fps), fps)
            self.assertEqual((row["remaining"], row["submitted"], row["microphone"]), (3, fps+1, 10))

    def test_early_stop_uses_only_submitted_slots_and_actual_mix_duration(self):
        for fps in (30, 60):
            frames = 3*fps//2
            text = (output(fps).replace(f"{3*fps} slots", f"{frames} slots")
                    .replace(f"{3*fps} submitted", f"{frames} submitted")
                    .replace("144000", "72000").replace("143990", "71990")
                    + "\nStop to final MP4: 5000.000 ms")
            row = retry_report(text, fps, early=True)
            self.assertEqual((row["retry_frames"], row["mix_frames"]), (frames, 72000))
            row.update(stop_on_retry=True, initial=dict(pictures=row["saved"]), retry=dict(pictures=frames))
            self.assertEqual(retry_budget(row, fps)["stopped_early"], frames)
            with self.assertRaises(ValueError):
                retry_report(text, fps)
            for bad in (text.replace("5000.000", "5000.001"), text.split("\nStop to")[0],
                        text.replace("72000", "144000"), text.replace(f"{frames} slots", f"{frames-1} slots"),
                        "Stop to final MP4: 1.000 ms\n"+text):
                with self.assertRaises(ValueError):
                    retry_report(bad, fps, early=True)

    def test_incorrect_budget_or_duplicate(self):
        budget, = [line for line in output(30).splitlines() if line.startswith("Linux retry budget")]
        for old, new in [("30 fps:", "60 fps:"), ("2 unconfirmed", "1 unconfirmed"),
                         ("29 unused", "30 unused"), ("90 new", "89 new"),
                         (budget, ""), (budget, budget+"\n"+budget)]:
            with self.subTest(old=old), self.assertRaises(ValueError):
                retry_report(output(30).replace(old, new), 30)

    def test_inconsistent_reports(self):
        for old, new in [("up to 3", "up to 4"), ("73.333", "66.667"), ("wake: slot 4", "wake: slot 7"),
                         ("3.540", "1.100"), ("missing: 0", "missing: 1"), ("143990", "144000"),
                         ("1/30", "1/60"), ("90 slots", "89 slots"), ("second", "Retry after ")]:
            with self.subTest(old=old), self.assertRaises(ValueError):
                retry_report(output(30).replace(old, new), 30)

    def test_partial_is_never_counted_as_published(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "00001.mp4"
            first.touch()
            self.assertEqual(inventory(root, False), [first])
            (root / "00002.partial.mp4").touch()
            self.assertEqual(inventory(root, True), [first])
            with self.assertRaises(ValueError):
                inventory(root, False)
            (root / "00004.mp4").touch()
            with self.assertRaises(ValueError):
                inventory(root, True)


class StartupAdvice(unittest.TestCase):
    def test_corroborated_prefix_including_partial_first_packet(self):
        from pipewire_retry_recording import check_startup_advice

        text = ("Microphone started with zeros on the right channel for the first 464 frames of the initial "
                "480-frame block. Accepted packet positions and pre-gain readings agree. "
                "If you expected stereo, check both input links before recording.")
        system = dict(packets=[[0, 0, 512, 0]], missing=0, absent=0, ambiguous=0, onsets=[0, 0])
        mic = dict(system, packets=[[0, -48, 512, 2], [1, 464, 512, 0]], onsets=[0, 464])
        tracks = dict(system=system, microphone=mic)
        self.assertEqual(check_startup_advice(text, tracks), 1)
        for line in ("", text.replace("464", "512"), text.replace("right", "left"),
                     text.replace("Microphone", "System audio")):
            with self.assertRaisesRegex(ValueError, "startup channel advice"):
                check_startup_advice(line, tracks)
        for delta in (dict(onsets=[0, 463]), dict(onsets=[464, 464]), dict(missing=1),
                      dict(absent=1), dict(ambiguous=1), dict(packets=[[0, 0, 480, 3]])):
            self.assertEqual(check_startup_advice("", dict(tracks, microphone=dict(mic, **delta))), 0)


class StartupVideo(unittest.TestCase):
    def test_wait_uses_latest_completion_and_deducts_existing_overhead(self):
        from unittest.mock import Mock, patch
        from pipewire_retry_recording import timed_video_link

        links = dict(FL=(20, 100), FR=(40, 90))
        connect = Mock()
        with patch("time.monotonic_ns", side_effect=[1000100, 12000107, 12000188]), patch("time.sleep") as sleep:
            result = timed_video_link(links, 12, connect)
        sleep.assert_called_once_with(.011)
        connect.assert_called_once_with()
        self.assertEqual(result, dict(gap_ns=12000007, duration_ns=81, late_ns=7))

    def test_zero_gap_and_overdue_requests_never_add_another_interval(self):
        from unittest.mock import patch
        from pipewire_retry_recording import timed_video_link

        for gap in (0, 12):
            with patch("time.monotonic_ns", side_effect=[13000000, 13000001, 13000003]), patch("time.sleep") as sleep:
                result = timed_video_link(dict(FL=(1, 2), FR=(5, 8)), gap, lambda: None)
            sleep.assert_not_called()
            self.assertEqual(result["late_ns"], 12999993-gap*1000000)

    def test_early_request_and_incomplete_mic_links_fail_before_connect(self):
        from unittest.mock import Mock, patch
        from pipewire_retry_recording import timed_video_link

        connect = Mock()
        for links in (dict(FL=(2, 4)), dict(FL=(1, 2), FR=(2, 3))):
            with patch("time.monotonic_ns", side_effect=[5, 6]), patch("time.sleep"), self.assertRaises(ValueError):
                timed_video_link(links, 12, connect)
        connect.assert_not_called()

    def test_driver_offsets_preserve_sign_and_unknown_cycles(self):
        from pipewire_retry_recording import startup_video_offsets

        ticks = [dict(stamp=1000), dict(stamp=1100)]
        offsets = dict(FL=[-70, -50], FR=[-80, -60])
        video = dict(gap_ns=20, duration_ns=40)
        packets = [dict(seq=i, index=index, overlap=160) for i, index in enumerate((0, 1, None))]
        result = startup_video_offsets(video, offsets, packets, ticks)
        self.assertEqual(result, dict(command_ns=[-30, 10], after_video=[[0, 160, -10], [1, 160, 90], [2, 160, None]]))
        self.assertIsNone(startup_video_offsets(video, None, packets, ticks))


class StartupCycles(unittest.TestCase):
    def setUp(self):
        self.packets = [[0, -512, 512, 2], [1, 0, 512, 2], [2, 512, 512, 0]]
        self.ticks = [dict(stamp=n*10000000, duration=480, inputs={"ruststudio-mic": n//2})
                      for n in (1, 2, 3)]
        self.text = """microphone startup timing: packet 0 cycle 480, unavailable
microphone startup timing: packet 1 cycle 960, elapsed 100 ns, CPU 22 ns, runnable wait 0 ns, timeslices 1
microphone startup timing: packet 2 cycle 1440, elapsed 80 ns, CPU 8 ns, runnable wait 14 ns, timeslices 2"""

    def read(self, text=None):
        from pipewire_retry_recording import startup_cycles
        return startup_cycles(text or self.text, "microphone", self.packets, self.ticks)

    def test_first_window_and_both_adjacent_dispatches(self):
        result = self.read()
        self.assertEqual([p["overlap"] for p in result], [0, 480, 0])
        self.assertEqual([p["xruns"] for p in result], [None, 1, 0])
        self.assertEqual([p["timing"] for p in result], [None, [100, 22, 0, 1], [80, 8, 14, 2]])

    def test_no_interpolation_or_pairing_across_rejected_packets(self):
        for line in (self.text.replace("cycle 960", "cycle 961"), self.text.replace("cycle 960", "cycle 480")):
            self.assertIsNone(self.read(line)[1]["xruns"])
        self.ticks[1]["inputs"] = {}
        self.assertTrue(all(p["xruns"] is None for p in self.read()))
        self.packets[-1][0] = 3
        result = self.read(self.text.replace("packet 2", "packet 3"))
        self.assertIsNone(result[-1]["timing"])

    def test_reject_mispaired_or_ambiguous_cycles(self):
        for bad in (self.text.replace("packet 2", "packet 3"), self.text + "\n" + self.text,
                    self.text.replace("unavailable", "elapsed 50 ns, CPU 4 ns, runnable wait 0 ns, timeslices 1")):
            with self.assertRaises(ValueError):
                self.read(bad)
        self.ticks.append(self.ticks[-1])
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            self.read()


class Startup(unittest.TestCase):
    trace = """microphone first read: starts 0, pre-gain zeros neither 256, left 0, right 210, both 4, missing 10, first nonzero offsets 10 and 224
microphone startup accepted: 2 retained, 0 omitted
microphone startup packet: 0 starts -32 for 256 frames, zero channels 2
microphone startup packet: 2 starts 224 for 512 frames, zero channels 0
microphone zero packets: 1 retained, 0 omitted
microphone zero packet: 0 starts -32 for 256 frames, channels 2, clock accepted
microphone zero cycles: 0 packet 0 cycle 100, previous none, next 356 offset 0"""

    def test_raw_positions_can_overlap_or_disagree_with_actual_coverage(self):
        from pipewire_retry_recording import first_read
        for offset, raw, absent, ambiguous in ((224, [256, 0, 224, 0], 0, 0),
                                                (220, [256, 0, 220, 0], 0, 4),
                                                (230, [250, 0, 224, 0], 6, 0)):
            data = self.trace.replace("starts 224", f"starts {offset}")
            start = first_read(data, "microphone", set(range(10)))
            self.assertEqual((start["raw"], start["absent"], start["ambiguous"]), (raw, absent, ambiguous))
            self.assertEqual(start["onsets"], [10, 224])
            self.assertEqual(start["missing"], 10)

    def test_delayed_link_requires_one_sided_raw_read_and_both_decoders(self):
        from pipewire_retry_recording import check_delayed_start
        levels = dict(system=[.12, .12], microphone=[.25, .003])
        tones = dict(independent=levels, continuous=levels)
        row = dict(startup_mic_first="FL", startup_delay_ns=96000000, startup_delay_ms=96,
                   standalone=dict(first_tones=tones))
        mic = dict(zeros=[0, 0, 479, 1], raw=[0, 0, 480, 0], missing=0, onsets=[0, None])
        check_delayed_start(row, mic)
        for change in (dict(raw=[1, 0, 479, 0]), dict(missing=1), dict(zeros=[0, 1, 478, 1]),
                       dict(onsets=[None, None]), dict(onsets=[0, 479])):
            with self.assertRaisesRegex(ValueError, "delivery"):
                check_delayed_start(row, dict(mic, **change))
        tones["continuous"] = dict(levels, microphone=[.25, .02])
        with self.assertRaisesRegex(ValueError, "continuous decoding"):
            check_delayed_start(row, mic)

    def test_reject_invalid_first_read_or_unmatched_packet(self):
        from pipewire_retry_recording import first_read
        for old, new in (("missing 10", "missing 9"), ("2 retained", "1 retained"),
                         ("0 omitted", "1 omitted"), ("clock accepted", "clock rejected"),
                         ("offsets 10", "offsets 9"), ("and 224", "and 225"),
                         ("zero channels 2", "zero channels 1"), ("starts -32 for 256 frames, zero", "starts 0 for 256 frames, zero")):
            with self.subTest(old=old), self.assertRaises(ValueError):
                first_read(self.trace.replace(old, new), "microphone", set(range(10)))


class PacketEdges(unittest.TestCase):
    def setUp(self):
        self.text = """microphone gap offsets: widest input 44800, longest missing 44803 frames from mix start
microphone widest graph gap: length 480 driver 1920 cycle 1920 timestamp 1920
microphone input: 10 packets, forward gaps 1, widest 1440 frames, overlaps 0
microphone zero packets: 0 retained, 0 omitted
microphone gap trace: 1 intervals, 0 omitted
microphone gap position: 0 starts 44800 for 1440 frames
microphone gap native: 0 packet 3 driver 1920, available 0 to 0, discontinuity false to false, reasons none to none, empty none
microphone gap cycles: 480 to 2400, missing 1440 input frames
microphone gap buffer: 0 prior 480 frames held 40 ns, next dequeue 40000000 ns after return
microphone gap handoff: 0 prior producer 5 ns consumer 10 ns, next held 40 ns producer 6 ns consumer 20 ns"""
        self.gap = dict(start=44803, length=1440)
        self.ticks = [dict(stamp=i*10000000+1, duration=480, inputs={} if i in (2, 3)
                           else {"ruststudio-mic": i}) for i in range(7)]

        self.records = []
        for i in (1, 4, 5):
            self.records.extend([dict(type="clock", nsec=self.ticks[i]["stamp"]),
                                 dict(type="follower", name="ruststudio-mic", xrun_count=i)])

    def test_last_packet_and_pre_gain_run_before_the_cut(self):
        def read(log):
            raw = input_gap(log, self.gap)
            return packet_pair(log, raw, self.ticks, self.records)["prior"]

        self.assertEqual(read(self.text), dict(zero_channels=0, frames=480))
        text = self.text.replace("0 retained", "2 retained") + """
microphone zero packet: 0 starts 43840 for 480 frames, channels 2, clock accepted
microphone zero cycles: 0 packet 1 cycle 0, previous none, next 480 offset 0
microphone zero packet: 1 starts 44320 for 480 frames, channels 2, clock accepted
microphone zero cycles: 1 packet 2 cycle 480, previous 0 offset 0, next 2400 offset 1440
microphone zero read: packet 1 pre-gain zeros neither 0, left 0, right 950, both 0, missing 6, unchecked 4"""
        prior = read(text)
        self.assertEqual(prior["zero_channels"], 2)
        self.assertEqual(prior["run"], dict(packets=2, frames=960, xruns=1, absent_frames=0))
        self.assertEqual(prior["pre_gain"]["right"], 950)
        pair = ("\nmicrophone gap late: 0 packet 3 prior accepted [0, 0, 0], next accepted [0, 0, 0], "
                "dispatch interval 200 ns")
        old = text.replace(", clock accepted", "") + pair
        self.assertEqual(read(old), prior)
        self.assertNotIn("run", read(old.replace("right 950", "right 949")))
        with self.assertRaisesRegex(ValueError, "conflicting clock"):
            read(text + pair.replace("prior accepted", "prior rejected"))
        self.assertNotIn("pre_gain", read(text.replace("right 950", "right 949")))
        self.assertNotIn("run", read(text.replace("clock accepted", "clock rejected")))
        for a, b in (("offset 1440", "offset 0"), ("44320", "44321"),
                     ("previous 0", "previous 1"), ("next 480", "next 481")):
            with self.subTest(field=a), self.assertRaises(ValueError):
                read(text.replace(a, b))

    def test_distinguish_delivered_zero_samples_from_skipped_buffers(self):
        raw = input_gap(self.text, self.gap)
        def read(text):
            return return_payload(text, "microphone", 0, 480, 2400, raw)

        self.assertEqual(read(self.text), dict(zero_channels=0))
        trace = self.text.replace("0 retained", "1 retained") + (
            "\nmicrophone zero packet: 0 starts 46240 for 512 frames, channels 3"
            "\nmicrophone zero cycles: 0 packet 3 cycle 2400, previous 480 offset 1440, next 2912 offset 0")
        self.assertEqual(read(trace), dict(zero_channels=3, frames=512, clock=None))
        single = trace.replace("channels 3", "channels 2, clock rejected")
        self.assertEqual(read(single), dict(zero_channels=2, frames=512, clock="rejected"))
        unrelated = trace.replace("packet 3 cycle", "packet 4 cycle")
        self.assertEqual(read(unrelated), dict(zero_channels=0))
        for a, b in (("0 omitted", "1 omitted"), ("cycle 2400", "cycle 2401"),
                     ("starts 46240", "starts 46241"), ("offset 1440", "offset 0"), ("1 retained", "2 retained")):
            with self.subTest(field=a), self.assertRaises(ValueError):
                read(trace.replace(a, b))

    def test_silent_side_ends_at_the_first_contiguous_two_sided_delivery(self):
        raw = input_gap(self.text, self.gap)
        ticks = [dict(stamp=i*10000000, duration=480, inputs={"ruststudio-mic": int(i > 5)})
                 for i in range(5, 8)]
        text = self.text.replace("0 retained", "2 retained") + """
microphone zero packet: 0 starts 46240 for 480 frames, channels 1
microphone zero cycles: 0 packet 3 cycle 2400, previous 480 offset 1440, next 2880 offset 0
microphone zero packet: 1 starts 46720 for 480 frames, channels 1
microphone zero cycles: 1 packet 4 cycle 2880, previous 2400 offset 0, next 3360 offset 0"""
        def read(log):
            return return_payload(log, "microphone", 0, 480, 2400, raw, ticks=ticks)["run"]

        self.assertEqual(read(text), dict(packets=2, frames=960, cycle_frames=960,
                                          last_cycle_frames=480, xruns=1, absent_frames=0))
        ticks[-1]["inputs"] = {}
        self.assertIsNone(read(text)["xruns"])
        for old, new in (("46720", "46721"), ("next 2880", "next 2879"), ("2880", "2879"),
                         ("previous 2400", "previous 2399"), ("next 3360 offset 0", "next none"),
                         ("46720 for 480 frames, channels 1", "46720 for 480 frames, channels 2"),
                         ("10 packets", "5 packets"), ("3360 offset 0", "3360 offset 1")):
            with self.subTest(field=old), self.assertRaises(ValueError):
                read(text.replace(old, new))

    def test_raw_and_pre_gain_span_must_describe_the_same_delivery(self):
        from pipewire_retry_recording import pre_gain_span

        line = ("system zero read: packet 72 pre-gain zeros neither 1, left 2, right 500, both 3, "
                "missing 4, unchecked 2")
        self.assertEqual(pre_gain_span(line, "system", 72, 512),
                         dict(neither=1, left=2, right=500, both=3, missing=4, unchecked=2))
        for source, number, frames in (("system", 7, 512), ("microphone", 72, 512), ("system", 72, 1024)):
            self.assertIsNone(pre_gain_span(line, source, number, frames))
        for bad in (line+"\n"+line, line.replace("500", "501"), line.replace("unchecked", "lost")):
            with self.assertRaises(ValueError):
                pre_gain_span(bad, "system", 72, 512)

    def test_post_gap_clock_is_taken_from_next_packet(self):
        raw = input_gap(self.text, self.gap)
        def read(text):
            return return_payload(text, "microphone", 0, 480, 2400, raw)

        prefix = self.text + "\nmicrophone gap late: 0 packet 3 "
        self.assertEqual(read(prefix+"unavailable"), dict(zero_channels=0))
        pair = "prior rejected [0, 0, 0], next accepted [16, 12, 1], dispatch interval 22000 ns"
        self.assertEqual(read(prefix+pair), dict(zero_channels=0, clock="accepted", late_bins=[16, 12, 1]))
        zero = prefix.replace("0 retained", "1 retained") + pair + (
            "\nmicrophone zero packet: 0 starts 46240 for 512 frames, channels 1"
            "\nmicrophone zero cycles: 0 packet 3 cycle 2400, previous 480 offset 1440, next none")
        self.assertEqual(read(zero)["clock"], "accepted")
        for old, new in (("channels 1", "channels 1, clock rejected"), ("next accepted", "next rejected"),
                         ("prior rejected [0", "prior rejected [2"), ("packet 3 prior", "packet 2 prior")):
            with self.subTest(field=old), self.assertRaises(ValueError):
                read(zero.replace(old, new))
        with self.assertRaises(ValueError):
            read(prefix+pair+"\nmicrophone gap late: 0 packet 3 unavailable")

    def test_native_declaration_belongs_to_next_packet(self):
        raw = input_gap(self.text, self.gap)
        line = ("microphone gap native: 0 packet 3 driver 1920, available 1 to 0, "
                "discontinuity false to true, reasons none to empty_sized, empty 1 chunks 480 frames at 960")
        found = native_span(line, 0, raw)
        self.assertEqual(found["empty"]["overlap"], 480)
        self.assertEqual(found["empty"]["trailing"], 0)
        for variant in (line.replace("1920", "480"), line.replace("empty_sized", "header"),
                        line.replace("false to true", "true to false")):
            with self.assertRaises(ValueError):
                native_span(variant, 0, raw)

    def test_partition_empty_span_across_missing_and_visible_followers(self):
        raw = input_gap(self.text, self.gap)
        for offset, expected in ((960, (960, 0, 480, 0)), (720, (720, 240, 240, 240)),
                                 (-240, (720, 240, 0, 480)), (1200, (960, 0, 240, 240))):
            line = self.text.replace("false to false, reasons none to none, empty none",
                                     f"false to true, reasons none to empty_sized, empty 1 chunks 480 frames at {offset}")
            pair = packet_pair(line, raw, self.ticks, self.records)
            self.assertEqual(pair["coverage"], dict(zip(("absent", "absent_empty", "visible_empty", "visible"),
                                                        expected, strict=True)))

    def test_unknown_or_unaligned_clocks_cannot_partition_an_empty_span(self):
        from pipewire_retry_recording import gap_coverage

        raw = input_gap(self.text, self.gap)
        empty = dict(status="positioned", frames=480, offset=960, overlap=480)
        for variant in (dict(driver=None), dict(driver=960), dict(timestamp=1440, driver=1440), dict(prior=240)):
            self.assertIsNone(gap_coverage(self.ticks, 480, 2400, dict(raw, **variant), "microphone", empty))
        with self.assertRaises(ValueError):
            gap_coverage(self.ticks, 480, 2400, raw, "microphone", dict(empty, overlap=120))

    def test_signal_order_and_unobserved_cycle(self):
        records = []
        for i in (1, 4, 5):
            now = self.ticks[i]["stamp"]
            records.extend([dict(type="clock", nsec=now),
                            dict(type="follower", name="ruststudio-mic", xrun_count=i,
                                 status="finished", signal=now+5, awake=now+i, finish=now+10)])
        records[1]["status"] = "not-triggered"
        self.assertEqual(follower_edges(records, self.ticks, 480, 2400),
                         [[0, "not_triggered", None], [1440, "wake_before_signal", None],
                          [1920, "ordered", [5, 0, 5]]])
        with self.assertRaises(ValueError):
            follower_edges(records[:-1], self.ticks, 480, 2400)

    def test_system_pair_uses_monitor_clocks_and_counts(self):
        text = self.text.replace("microphone", "system")
        for tick in self.ticks:
            tick["inputs"] = {"ruststudio-system": v for v in tick["inputs"].values()}
            tick["inputs"]["ruststudio-mic"] = 0
        for item in self.records:
            if item["type"] == "follower":
                item["name"] = "ruststudio-system"
        raw = input_gap(text, self.gap, "system")
        pair = packet_pair(text, raw, self.ticks, self.records, "system")
        self.assertEqual(pair["absent_frames"], 960)
        self.assertEqual(pair["xruns"], 4)
        with self.assertRaises(ValueError):
            packet_pair(text, raw, self.ticks, self.records)

    def test_match_relative_cycle_and_delivery(self):
        raw = input_gap(self.text, self.gap)
        self.assertEqual(raw["overlap"], 1437)
        pair = packet_pair(self.text, raw, self.ticks, self.records)
        self.assertEqual(pair.pop("native")["empty"], {"status": "none"})
        self.assertEqual(pair.pop("payload"), {"zero_channels": 0})
        self.assertEqual(pair.pop("prior"), {"zero_channels": 0, "frames": 480})
        self.assertEqual(pair.pop("followers")[1], [1440, "unknown", None])
        self.assertEqual(pair, dict(interior=3, visible=[3], absent_frames=960, outside=0,
                                    endpoints=[True, True], xruns=4,
                                    dequeue_ns=40000040, delivery_ns=40000051))
        self.ticks[1]["inputs"] = {}
        self.records = self.records[2:]
        pair = packet_pair(self.text, raw, self.ticks, self.records)
        self.assertIsNone(pair["xruns"])
        self.assertEqual(pair["outside"], 1)

    def test_incomplete_cycles_and_stale_reports(self):
        raw = input_gap(self.text, self.gap)
        for i in (1, 2, 5):
            with self.subTest(i=i), self.assertRaises(ValueError):
                packet_pair(self.text, raw, self.ticks[:i]+self.ticks[i+1:], self.records)
        with self.assertRaises(ValueError):
            packet_pair(self.text, raw, self.ticks[:2]+self.ticks[1:], self.records)
        with self.assertRaises(ValueError):
            packet_pair(self.text.replace("starts 44800", "starts 44802"), raw, self.ticks, self.records)
        with self.assertRaises(ValueError):
            input_gap(self.text.replace("widest 1440", "widest 1441"), self.gap)


class Scheduling(unittest.TestCase):
    def setUp(self):
        self.points = [(i, i, (i*2, i, i)) for i in (0, 3, 5, 8)]
        self.graph = {"Dummy-Driver": (4, 0), "ruststudio-system": (8, 3), "ruststudio-mic": (9, 4)}
        self.records = []
        for i in range(9):
            self.records.extend([dict(type="clock", nsec=i, rate="1/48000", id=4, duration=512),
                                 dict(type="driver", id=4),
                                 dict(type="follower", name="ruststudio-system", id=8, xrun_count=2)])
            if i != 4:
                self.records.append(dict(type="follower", name="ruststudio-mic", id=9,
                                         xrun_count=i//2))

    def test_recording_expands_driver_counters_without_expanding_worker_samples(self):
        from pipewire_retry_recording import recording_window

        for r in self.records:
            if r["type"] == "clock":
                r["nsec"] *= 10_000_000
        control = ContinuousRecording()
        control.setUp()
        points = [(i*10_000_000, i*10_000_000, (i, i, i)) for i in (0, 1, 2, 3)]
        result = schedule(self.records, self.graph, points, False, continuous=(control.text, control.take))
        shared = set(range(960, 992))
        def expand(start=0):
            return recording_window(control.text, result, self.records, self.graph, points, start, 80_000_000, shared)
        outer = expand()
        self.assertEqual(outer["profiles"]["microphone"]["xruns"], 4)
        self.assertEqual(result["microphone"]["xruns"], [0, 1, 0])
        self.assertEqual(outer["shared_scheduling"]["unmatched"], 32)
        self.assertNotIn("worker", outer)
        with self.assertRaisesRegex(ValueError, "does not contain"):
            expand(1)
        result["microphone"]["xruns"] = [0, 1, 4]
        with self.assertRaisesRegex(ValueError, "xrun increments"):
            expand()
        result["microphone"]["xruns"] = [0, 1, 0]
        result["continuous"]["shared_scheduling"]["paired"] = 1
        with self.assertRaisesRegex(ValueError, "previously paired"):
            expand()

    def test_keep_counter_edges_across_absence(self):
        result = schedule(self.records, self.graph, self.points, True)
        self.assertEqual(result["worker"][1], [2, 4, 2, 2])
        self.assertEqual(result["microphone"]["xruns"], [1, 1, 2])
        self.assertEqual(result["microphone"]["absent_frames"], 512)
        self.assertEqual(result["system"]["xruns"], [0, 0, 0])
        with self.assertRaises(ValueError):
            schedule(self.records, self.graph, self.points, False)

    def test_separate_worker_phases_and_unobservable_counters(self):
        points = [(0, 2, (0, 0, 0)), (10, 11, (2, 1, 1)), (70, 72, (20, 8, 10)), (80, 81, (25, 9, 11))]
        split = [(23, 24, (10, 4, 6)), (55, 57, (12, 4, 7))]
        for r in self.records:
            if r["type"] == "clock":
                r["nsec"] = r["nsec"] * 10
        details = schedule(self.records, self.graph, points, True, split=split)["phases"]
        self.assertEqual(details["worker"], dict(disconnect=[12, 8, 3, 5], hold=[31, 2, 0, 1],
                                                 restore=[13, 8, 4, 3]))
        self.assertEqual(details["read_ns"], [1, 2])
        self.assertEqual(details["microphone"]["hold"], dict(visible=2, absent=1, xruns=1))
        self.assertEqual(details["system"]["hold"]["xruns"], 0)
        self.assertIsNone(details["microphone"]["disconnect"]["xruns"])
        self.assertEqual(details["microphone"]["unassigned_xruns"], 2)
        for bad in (split[::-1], split[:1], [(23, 24, (10, 0, 6)), split[1]]):
            with self.assertRaises(ValueError):
                schedule(self.records, self.graph, points, True, split=bad)

    def test_resets_and_changed_node(self):
        with self.assertRaises(ValueError):
            schedule(self.records, self.graph, self.points[::-1], True)
        for key, value in [("xrun_count", 0), ("id", 20)]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                schedule(self.records[:-1]+[dict(self.records[-1], **{key: value})],
                         self.graph, self.points, True)


class Both(unittest.TestCase):
    def setUp(self):
        self.row = dict(system=6000, microphone=5800, both=5600, remaining=2)
        self.gaps = dict(system=dict(start=42200, length=6000),
                         microphone=dict(start=42600, length=5800))
        self.text = """Longest gap on one or both inputs: 6200 stereo frames from 42200 at 48000 Hz
Longest shared gap: 5600 stereo frames from 42600 at 48000 Hz
Shared mix trace: 1 intervals, 0 omitted
Shared mix gap: 0 starts 42600 for 5600 frames"""

    def test_compare_intersection_and_union_by_position(self):
        gap = combined_gap(self.text, self.row, self.gaps, True)
        self.assertEqual(gap["length"], 5600)
        self.assertEqual(gap["union"], dict(start=42200, frames=6200))
        untraced = self.text.split("Shared mix trace")[0]
        self.assertEqual(combined_gap(untraced, self.row, self.gaps, False), gap)
        for old, new in [("from 42200", "from 42199"), ("from 42600", "from 42599"),
                         ("starts 42600", "starts 42601"), ("6200", "6199")]:
            with self.subTest(old=old), self.assertRaises(ValueError):
                combined_gap(self.text.replace(old, new), self.row, self.gaps, True)
        with self.assertRaises(ValueError):
            combined_gap(self.text, self.row, self.gaps, False)
        with self.assertRaises(ValueError):
            combined_gap(self.text, dict(self.row, both=5601), self.gaps, True)

    def test_both_tones_must_drop_on_both_sides(self):
        gap = combined_gap(self.text, self.row, self.gaps, True)
        audio = dict(windows=200)
        for mode in ("independent", "continuous"):
            audio[mode] = {name: dict(left=list(range(89, 100)), right=list(range(89, 100)))
                           for name in ("system", "microphone")}
        result = align(audio, gap, "both")
        self.assertEqual(result["continuous"]["system_weak"], [11, 11])
        self.assertEqual(result["independent"]["mic_weak"], [11, 11])
        self.assertTrue(result["crosses_cut"])
        audio["continuous"]["system"]["left"] = []
        with self.assertRaises(ValueError):
            align(audio, gap, "both")


class ChannelAdvice(unittest.TestCase):
    def test_before_and_after_one_gap_have_independent_evidence(self):
        from pipewire_retry_recording import check_channel_advice

        def check(log, prior):
            return check_channel_advice(log, "system", prior, before=True)

        report = ("System audio had all-zero channels in the last packet before a timestamp gap. "
                  "Retained traces show left only 0, right only 1, both channels 0. First match at gap 0. "
                  "Input clock decisions for these packets were 1 accepted, 0 rejected and 0 unknown. "
                  "If unexpected, check the input links for each channel.\n")
        detail = ("System audio longest retained one-sided run immediately before a timestamp gap measured "
                  "1024 accepted all-zero frames on the right channel (gap 0, packet count 2). "
                  "Pre-gain readings at those positions had 0 left-only zeros, 1022 right-only zeros, 0 both zero, "
                  "1 neither zero, 1 missing and 0 unchecked frames.\n")
        prior = dict(zero_channels=2, clock="accepted", run=dict(frames=1024, packets=2),
                     pre_gain=dict(left=0, right=1022, both=0, neither=1, missing=1, unchecked=0))
        self.assertEqual(check(report + detail, prior), 2)
        self.assertEqual(check(report.replace("last packet before", "first packet after"), dict(zero_channels=0)), 0)
        rejected = report.replace("1 accepted, 0 rejected", "0 accepted, 1 rejected")
        self.assertEqual(check(rejected, dict(zero_channels=2, clock="rejected")), 1)
        for bad in (rejected+detail, report, report+detail.replace("1022", "1023"),
                    report+detail.replace("right channel", "left channel")):
            with self.assertRaisesRegex(ValueError, "before gap"):
                check(bad, prior)

    def test_single_gap_requires_matching_source_mask_clock_and_pre_gain_reading(self):
        from pipewire_retry_recording import check_channel_advice
        report = ("Microphone had all-zero channels in the first packet after a timestamp gap. "
                  "Retained traces show left only 1, right only 0, both channels 0. First match at gap 0. "
                  "Input clock decisions for these packets were 1 accepted, 0 rejected and 0 unknown. "
                  "If unexpected, check the input links for each channel.\n"
                  "Microphone longest confirmed one-sided return after a traced gap measured 512 "
                  "all-zero frames on the left channel (gap 0, packet count 1). "
                  "The next raw packet had nonzero samples on both channels.\n")
        packet = dict(zero_channels=1, clock="accepted", run=dict(frames=512, packets=1))
        self.assertEqual(check_channel_advice(report, "microphone", packet), 2)
        packet["pre_gain"] = dict(left=500, right=0, both=2, neither=4, missing=5, unchecked=1)
        complete = report + ("Microphone pre-gain readings at the raw return positions after gap 0 had "
                             "500 left-only zeros, 0 right-only zeros, 2 both zero, 4 neither zero, "
                             "5 missing and 1 unchecked frames.\n")
        self.assertEqual(check_channel_advice(complete, "microphone", packet), 3)
        for bad in (report, complete*2, complete.replace("Microphone", "System audio"),
                    complete.replace("1 accepted", "0 accepted"), complete.replace("left channel", "right channel"),
                    complete.replace("1 unchecked", "0 unchecked")):
            with self.assertRaisesRegex(ValueError, "channel return"):
                check_channel_advice(bad, "microphone", packet)

    def test_no_advice_for_stereo_return(self):
        from pipewire_retry_recording import check_channel_advice
        packet = dict(zero_channels=0)
        self.assertEqual(check_channel_advice("System audio capture wait overlap", "system", packet), 0)
        with self.assertRaisesRegex(ValueError, "channel return"):
            check_channel_advice("System audio longest confirmed one-sided return", "system", packet)


class StaggeredCut(unittest.TestCase):
    def test_zero_on_both_channels_counts_only_with_full_coverage(self):
        from pipewire_retry_recording import check_staggered_cut

        read = dict(left=0, right=510, both=2, neither=0, missing=0, unchecked=0)
        packet = dict(zero_channels=2, clock="accepted", run=dict(frames=512), pre_gain=read)
        edge = dict(system=dict(left=dict(before_level=.13), right=dict(before_level=.005)))
        row = dict(cut="system", cut_first="FR", cut_delay_ns=32000001, cut_delay_ms=32,
                   input=dict(start=1234), gap=dict(start=1234), schedule=dict(pair=dict(prior=packet)),
                   standalone=dict(edges=dict(continuous=edge, independent=edge)))
        self.assertEqual(check_staggered_cut(row), dict(first="right", frames=512, both_zero=2))
        for category in ("missing", "unchecked", "neither", "left"):
            packet["pre_gain"] = dict(read, both=1, **{category: 1})
            with self.subTest(category=category), self.assertRaisesRegex(ValueError, "pre-gain"):
                check_staggered_cut(row)
        packet["pre_gain"] = read
        for delta in (dict(cut_first="FL"), dict(cut_delay_ns=12), dict(gap=dict(start=1235))):
            with self.assertRaisesRegex(ValueError, "unconfirmed"):
                check_staggered_cut(dict(row, **delta))
        edge["system"]["right"]["before_level"] = .02
        with self.assertRaisesRegex(ValueError, "decoding"):
            check_staggered_cut(row)


class StaggeredReturn(unittest.TestCase):
    def setUp(self):
        self.text = "system packet sizes: 96000 raw frames, 0 rejected frames, min 256, max 512, 3 changes"
        self.packet = dict(zero_channels=1, clock=None, frames=512, run=dict(frames=1536))
        edges = {mode: dict(system=dict(end=7600, left=dict(center_delta=1488, aligned_delay=1440),
                                      right=dict(center_delta=-48, aligned_delay=0)))
                 for mode in ("independent", "continuous")}
        self.row = dict(cut="system", right_first=True, schedule=dict(pair=dict(payload=self.packet)),
                        input=dict(start=1000, frames=6600), standalone=dict(edges=edges))

    def test_acceptance_requires_packet_status_or_zero_rejections(self):
        report = check_staggered_return(self.text, self.row)
        self.assertEqual(report["clock_evidence"], "no_rejections")
        self.assertEqual(report["center_minus_raw"], dict(independent=0, continuous=0))
        self.packet["run"]["frames"] += 32
        report = check_staggered_return(self.text, self.row)
        self.assertEqual(report["center_minus_raw"], dict(independent=-32, continuous=-32))
        text = self.text.replace(" 0 rejected", " 512 rejected")
        with self.assertRaisesRegex(ValueError, "acceptance"):
            check_staggered_return(text, self.row)
        self.packet["clock"] = "accepted"
        self.assertEqual(check_staggered_return(text, self.row)["clock_evidence"], "packet")
        self.packet["clock"] = "rejected"
        with self.assertRaisesRegex(ValueError, "acceptance"):
            check_staggered_return(text, self.row)

    def test_both_decoders_must_confirm_the_same_late_channel(self):
        self.row["right_first"] = False
        with self.assertRaisesRegex(ValueError, "isolate"):
            check_staggered_return(self.text, self.row)
        self.row["right_first"] = True
        edge = self.row["standalone"]["edges"]["continuous"]["system"]
        edge["end"] += 1
        with self.assertRaisesRegex(ValueError, "positions"):
            check_staggered_return(self.text, self.row)
        edge["end"] -= 1
        for key in ("aligned_delay", "center_delta"):
            old = edge["left"][key]
            edge["left"][key] = edge["right"][key]
            with self.assertRaisesRegex(ValueError, "continuous"):
                check_staggered_return(self.text, self.row)
            edge["left"][key] = old


class EditedRetry(unittest.TestCase):
    def test_validate_each_edited_take_against_its_own_publication(self):
        from retry_edits import verify_report
        edits = [dict(frames=n) for n in (48000, 48000, 1600)]
        line = ("Linux AAC edits: 97600 stereo frames at 48000 Hz including lead-in. "
                "Last file 00003.mp4 presents 1600 frames. Use a player that supports MP4 edit lists.")
        self.assertEqual(verify_report(line, edits), 97600)
        for wrong in ("", line+"\n"+line, line.replace("1600", "1344"), line.replace("97600", "96000"),
                      line.replace("00003", "00002"), line.replace("48000", "44100")):
            with self.assertRaises(ValueError):
                verify_report(wrong, edits)
        with self.assertRaises(ValueError):
            verify_report(line, edits[:2])

    def test_trim_only_decoder_padding(self):
        from retry_edits import trim
        data = [1.] * 3200
        self.assertEqual(trim(data+[.5]*1408, 1600, 704), data)
        self.assertEqual(trim(data, 1600, 704), data)
        for pcm in (data[:-2], data+[1.], data+[0.]*1410):
            with self.assertRaises(ValueError):
                trim(pcm, 1600, 704)

    def test_compare_both_speakers_at_video_cut(self):
        from retry_edits import compare_segments
        samples = [0.] * (2*97600)
        joined = samples + [0.5]*1408
        lengths = [48000, 48000, 1600]
        report = compare_segments(samples, joined, lengths)
        self.assertEqual([r["start"] for r in report], [0, 48000, 96000])
        for pos in (2*48000-1, 2*48000, 2*96000+1, len(samples)-1):
            samples[pos] = .1
            with self.assertRaises(ValueError):
                compare_segments(samples, joined, lengths)
            samples[pos] = 0.
        with self.assertRaises(ValueError):
            compare_segments(samples, joined, lengths[:-1])

    def test_each_edit_repeats_three_packets_and_accounts_for_prior_padding(self):
        from macos_segments import Part
        from retry_edits import check_edit
        first = Part("720p60", 60, 47, 0, 128, ("a",)*3, ("b",)*3)
        second = Part("720p60", 60, 50, 2944, 256, first.suffix, ("c",)*3)
        last = Part("720p60", 2, 5, 2816, 704, second.suffix, ("d",)*3)
        self.assertEqual([check_edit(p, prev, linux_edits=True)
                          for p, prev in [(first, None), (second, first), (last, second)]], [47, 47, 2])
        from dataclasses import replace
        for bad in (replace(last, prefix=first.suffix), replace(last, leading=3072)):
            with self.assertRaises(ValueError):
                check_edit(bad, second, linux_edits=True)


class RetryCoverage(unittest.TestCase):
    def test_playable_excludes_partial_and_rounding(self):
        for fps in (30, 60):
            row = dict(initial=dict(pictures=fps-fps//30), retry=dict(pictures=3*fps),
                       submitted=fps+1, remaining=3, saved=fps-fps//30)
            self.assertEqual(retry_budget(row, fps), dict(unpublished=1+fps//30,
                             rounding=fps-1, playable=4*fps-fps//30))
            for invalid in (dict(submitted=fps), dict(submitted=2*fps+1),
                            dict(saved=fps), dict(initial=dict(pictures=fps+2)), dict(retry=dict(pictures=3*fps-1))):
                with self.assertRaises(ValueError):
                    retry_budget(dict(row, **invalid), fps)

    def test_neither_attempt_traces_packets(self):
        for text in ("system gap trace: 1 intervals\n"+output(30), output(30)+"\nmicrophone gap trace: 0"):
            with self.assertRaises(ValueError):
                retry_report(text, 30)

    def test_both_decoders_require_simultaneous_stereo_around_cut(self):
        gaps = {name: dict(start=480*80, length=480*14) for name in ("system", "microphone")}
        audio = dict(windows=200)
        for mode in ("independent", "continuous"):
            audio[mode] = {n: dict(left=[0, 1], right=[199]) for n in gaps}
        self.assertEqual(stereo_bookends(audio, gaps)["continuous"], dict(first_ms=20, tail_ms=10))
        for mode in ("independent", "continuous"):
            for name, side, weak in (("system", "right", range(4, 55, 5)),
                                     ("microphone", "left", range(185, 200, 5))):
                orig = audio[mode][name][side]
                audio[mode][name][side] = list(weak)
                with self.assertRaises(ValueError):
                    stereo_bookends(audio, gaps)
                audio[mode][name][side] = orig

    def test_weak_tail_windows_relative_to_aac_restart(self):
        segments = [dict(audio_packets=n) for n in (47, 47, 2)]
        audio = dict(windows=200)
        for mode in ("independent", "continuous"):
            audio[mode] = {n: dict(left=[], right=[]) for n in ("system", "microphone")}
        self.assertEqual(retry_tail(audio, segments),
                         dict(last_packets=2, last_frames=1344, padding=704, weak=[]))
        audio["independent"]["microphone"]["left"] = [189, 196, 197, 198, 199]
        audio["continuous"]["system"]["right"] = [198]
        weak = retry_tail(audio, segments)["weak"]
        self.assertEqual([w["before_end_ms"] for w in weak], [40, 30, 20, 10])
        self.assertEqual([w["restart"] for w in weak], [False, True, True, True])
        self.assertEqual(weak[2]["independent"], ["microphone_left"])
        self.assertEqual(weak[2]["continuous"], ["system_right"])
        with self.assertRaises(ValueError):
            retry_tail(audio, segments[:-1])

    def test_history_offsets_validate_complete_adts(self):
        from io import BytesIO
        from aac_adts import check_packets, packet_offsets
        unit = b"\xff\xf1\x4c\x80\x01\x1f\xfc\x01"
        longer = unit[:5]+b"\x3f\xfc\x01\x02"
        self.assertEqual(list(packet_offsets(BytesIO(unit+longer+unit), 3)), [0, 8, 17])
        check_packets(BytesIO(unit), 1)
        for invalid in (unit+b"x", unit[:-1], b"x"+unit[1:]):
            with self.assertRaises(ValueError):
                check_packets(BytesIO(invalid), 1)

    def test_suffix_pcm_ignores_padding_but_keeps_both_channels(self):
        ref = [0.] * 4096
        pcm = ref.copy()
        pcm[1], pcm[2048], pcm[-1] = -0.5, 0.25, 0.75
        result = tail_error(ref, pcm, 704)
        self.assertEqual((result["first_peak"], result["rest_peak"]), (0.5, 0.25))
        self.assertAlmostEqual(result["rms"], math.sqrt(.3125 / 2688))
        for invalid in (pcm[:-2], [float("nan")]+pcm[1:]):
            with self.assertRaises(ValueError):
                tail_error(ref, invalid, 704)

    def test_command_offsets_follow_actual_order(self):
        routes = ("system", "microphone")
        row = dict(mic_first=True, parallel_channels=True)
        clients = dict(microphone=dict(FL=(12, 19), FR=(11, 20)), system=dict(FL=(21, 25), FR=(24, 26)))
        report = retry_commands(clients, routes, row)
        self.assertEqual(report["system"]["offsets_ns"]["FR"], [13, 15])
        self.assertEqual(report["microphone"]["first_started"], "FR")
        self.assertNotIn("follower", report["microphone"])
        for spans in (dict(FL=(21, 25)), dict(FL=(19, 25), FR=(24, 26)),
                      dict(FL=(21, 24), FR=(24, 26)), dict(FL=(22, 21), FR=(22, 26))):
            with self.assertRaises(ValueError):
                retry_commands(dict(clients, system=spans), routes, row)


class RouteWindow(unittest.TestCase):
    def setUp(self):
        self.graph = {"pw-play": (1, 51), "test-output": (2, 52), "ruststudio-system": (3, 53)}
        self.ticks = []
        self.records = []
        for i in range(4):
            stamp = (i+1)*10_000_000
            self.ticks.append(dict(stamp=stamp, clock=4, duration=480,
                                   inputs={"ruststudio-system": 7} if i == 3 else {}))
            self.records.append(dict(type="clock", nsec=stamp, id=4))
            for name, (node, _) in self.graph.items():
                if (node == 3 and i != 3) or (node == 2 and i == 2):
                    continue
                self.records.append(dict(type="follower", name=name, id=node, xrun_count=7 if node == 3 else i,
                                         status="finished", signal=stamp+5, awake=stamp+9, finish=stamp+12))

    def read(self, late=-10_000_000):
        active = {k: dict(from_cycles_ns=dict(first=n)) for k, n in (("FR", -21_000_000), ("FL", late))}
        return route_window(self.records, self.graph, self.ticks, "system", 40_000_000, active)

    def test_later_notification_includes_equal_clock_and_previous_cycle(self):
        self.records[-1]["awake"] -= 10
        result = self.read()
        self.assertEqual(result["relative_ns"], [-10_000_000, 0, 10_000_000])
        self.assertEqual(result["capture"]["states"], ["absent", "absent", "wake_before_signal"])
        self.assertEqual(result["capture"]["wait_ns"], [None]*3)
        self.assertEqual(result["monitor"]["xrun_steps"], [None, None])
        self.assertEqual(result["player"]["xrun_steps"], [1, 1])
        self.assertEqual(result["player"]["wait_ns"], [4, 4, 4])

    def test_report_clock_period_on_each_side_of_a_change(self):
        self.ticks[1]["duration"] = 960
        self.ticks[1]["stamp"] -= 10_000_000
        self.ticks[0]["stamp"] -= 10_000_000
        for row in self.records:
            if row["type"] == "clock" and row["nsec"] <= 20_000_000:
                row["nsec"] -= 10_000_000
        report = self.read()
        self.assertEqual(report["period_frames"], [960, 480, 480])
        self.assertEqual(report["relative_ns"], [-20_000_000, 0, 10_000_000])

    def test_late_notification_does_not_imply_a_post_receipt_cycle(self):
        report = self.read(1)
        self.assertEqual(report["relative_ns"], [-1])
        self.assertEqual(report["capture"]["xrun_steps"], [])
        self.assertEqual(report["capture"]["wait_ns"], [4])

    def test_reject_reused_node_and_missing_or_ambiguous_cycle(self):
        for key, value in (("id", 22), ("xrun_count", 8)):
            with self.subTest(field=key), self.assertRaises(ValueError):
                route_window(self.records[:-1]+[dict(self.records[-1], **{key: value})],
                             self.graph, self.ticks, "system", 40_000_000,
                             dict.fromkeys(("FL", "FR"), dict(from_cycles_ns=dict(first=-1))))
        self.records.extend(self.records[-4:])
        with self.assertRaises(ValueError):
            self.read()
        self.records = self.records[:-8]
        with self.assertRaises(ValueError):
            self.read()


class ActiveLinks(unittest.TestCase):
    def test_match_both_ends_of_each_active_link(self):
        graph = {"test-output": (1, 1), "ruststudio-system": (2, 2),
                 "tone-mic": (3, 3), "ruststudio-mic": (4, 4)}
        objects = []
        for node, port in ((1, "monitor"), (3, "capture")):
            for i, side in enumerate(("FL", "FR")):
                a = node*10+i
                for index, prefix in ((a, port), (a+10, "input")):
                    objects.append(dict(id=index, type="PipeWire:Interface:Port",
                                        info={"props": {"port.name": prefix+"_"+side}}))
                objects.append(dict(type="PipeWire:Interface:Link", info={
                    "input-node-id": node+1, "output-node-id": node, "input-port-id": a+10,
                    "output-port-id": a, "state": "active", "props": {"object.serial": a+100}}))
        self.assertEqual(capture_links(objects, graph)["microphone"], dict(FL=130, FR=131))
        for key, value in (("state", "paused"), ("output-port-id", 30), ("output-node-id", 1),
                           ("props", {"object.serial": 111})):
            bad = dict(objects[-1], info={**objects[-1]["info"], key: value})
            with self.assertRaises(ValueError):
                capture_links(objects[:-1]+[bad], graph)

    def test_first_active_may_arrive_after_command_exit(self):
        initial = {"system": dict(FL=1, FR=2)}
        final = {"system": dict(FL=3, FR=4)}
        clients = {"system": dict(FL=(30, 40), FR=(60, 70))}
        edges = {k: dict(offsets_ns=dict(FL=[30-t, 40-t], FR=[60-t, 70-t]))
                 for k, t in (("first", 39), ("last", 52), ("stereo", 80))}
        pairs = {"system": dict(ports=edges["first"], boundaries=edges)}
        log = "1 10\n2 12\n3 36\n4 76\n"
        def read(text):
            return active_offsets(text, initial, final, clients, pairs, 20)["system"]

        self.assertEqual(read(log)["FL"]["from_finish_ns"], -4)
        self.assertEqual(read(log)["FR"], dict(from_start_ns=16, from_finish_ns=6,
                                               from_cycles_ns=dict(first=37, last=24, stereo=-4)))
        for bad in (log+"4 78", log.replace("4 76", ""), log.replace("3 36", "3 28"),
                    log.replace("1 10", "1 21")):
            with self.assertRaises(ValueError):
                read(bad)
        final["system"]["FR"] = 2
        with self.assertRaises(ValueError):
            read(log)


class ClientTiming(unittest.TestCase):
    def test_commands_relative_to_first_last_and_two_sided_cycles(self):
        # Small differences in the raw driver stamps disappear after rounding to frames.
        clients = dict(FL=(8_000_000, 11_000_000), FR=(21_000_000, 26_000_000))
        cycles = [dict(stamp=10_000_000, inputs={}), dict(stamp=20_000_002, inputs={"ruststudio-mic": 2}),
                  dict(stamp=30_000_001, inputs={"ruststudio-mic": 2})]
        records = [dict(type="clock", nsec=20_000_002), dict(type="follower", name="ruststudio-mic",
                   xrun_count=2, status="not-triggered"), dict(type="clock", nsec=30_000_001),
                   dict(type="follower", name="ruststudio-mic", xrun_count=2, status="finished",
                        signal=30_000_011, awake=30_000_031, finish=30_000_061)]
        run = dict(packets=2, last_cycle_frames=480, cycle_frames=960)
        def read():
            return channel_boundaries(clients, cycles, records, 480, run, "microphone")

        edges = read()
        self.assertEqual(edges["first"]["offsets_ns"]["FL"], [-2_000_000, 1_000_000])
        self.assertEqual(edges["last"]["offsets_ns"]["FR"], [999_998, 5_999_998])
        self.assertEqual(edges["stereo"]["offsets_ns"]["FR"], [-9_000_001, -4_000_001])
        self.assertEqual(edges["first"]["state"], "absent")
        self.assertEqual(edges["last"]["state"], "not_triggered")
        self.assertIsNone(edges["last"]["timing_ns"])
        self.assertEqual(edges["stereo"]["timing_ns"], [10, 20, 30])
        for offset in (0, 481, 960):
            run["last_cycle_frames"] = offset
            with self.assertRaises(ValueError):
                read()
        run.update(packets=1, last_cycle_frames=0)
        self.assertEqual(read()["first"], read()["last"])
        records.pop()
        with self.assertRaises(ValueError):
            read()

    def test_anchor_and_overlap_are_independent_of_follower(self):
        cycles = [dict(stamp=10_000_000, inputs={}), dict(stamp=20_000_000, inputs={"ruststudio-mic": 0})]
        clients = dict(FL=(9_000_000, 12_000_000), FR=(8_000_000, 11_000_000))
        edge = return_timing(clients, cycles, 480, "microphone")
        self.assertEqual(edge["offsets_ns"]["FR"], [-2_000_000, 1_000_000])
        self.assertEqual(edge["overlap_ns"], 2_000_000)
        self.assertEqual(edge["start_skew_ns"], -1_000_000)
        self.assertFalse(edge["follower"])
        clients["FR"] = (12_000_000, 15_000_000)
        self.assertEqual(return_timing(clients, cycles, 960, "microphone")["overlap_ns"], 0)
        with self.assertRaises(ValueError):
            return_timing(clients, cycles, 481, "microphone")
        with self.assertRaises(ValueError):
            return_timing(clients, cycles + cycles, 480, "microphone")

    def test_observed_order_can_reverse_or_tie(self):
        cycles = [dict(stamp=10_000_000, inputs={})]
        for left, right, sequence in [
                ((2, 6), (3, 5), ("FL", "FR")),
                ((3, 6), (1, 8), ("FR", "FL")),
                ((3, 6), (3, 6), ("tie", "tie"))]:
            timing = return_timing(dict(FR=right, FL=left), cycles, 480, "system")
            self.assertEqual((timing["first_started"], timing["first_finished"]), sequence)

    def test_wait_for_both_on_failure(self):
        from threading import Barrier
        gate = Barrier(2, timeout=3)
        finished = []
        def connect(side):
            gate.wait()
            if side == "FR":
                raise RuntimeError("link failure")
            finished.append(side)

        with self.assertRaisesRegex(RuntimeError, "link failure"):
            connect_channels(("FL", "FR"), connect, True, 0)
        self.assertEqual(finished, ["FL"])

    def test_parallel_and_ordered_requests(self):
        from threading import Barrier
        gate = Barrier(2, timeout=3)
        spans = connect_channels(("FL", "FR"), lambda _: gate.wait(), True, 0)
        self.assertLess(max(x for x, _ in spans.values()), min(y for _, y in spans.values()))
        calls = []
        connect_channels(("FR", "FL"), calls.append, False, 0)
        self.assertEqual(calls, ["FR", "FL"])
        with self.assertRaises(ValueError):
            connect_channels(("FL", "FR"), calls.append, True, 32)


class ReturnOrder(unittest.TestCase):
    def test_port_and_source_order_are_independent(self):
        from probe_relink import ROUTES
        for mic_first in (False, True):
            for right_first in (False, True):
                calls = []
                def connect(source, target, *, ports, delay):
                    calls.append(((source, target), ports, delay))

                row = dict(mic_first=mic_first, right_first=right_first, channel_delay_ms=32)
                restore_links(("system", "microphone"), row, connect)
                a, b = ("microphone", "system") if mic_first else ("system", "microphone")
                sides = ("FR", "FL") if right_first else ("FL", "FR")
                self.assertEqual(calls, [(ROUTES[a], sides, 0), (ROUTES[b], sides, 32)])


class RecoveryEdges(unittest.TestCase):
    def samples(self, left, right, mic):
        pcm = [0.0] * (LEAD_IN * 2)
        for i in range(12000):
            for start in (left, right):
                pcm.append((.2 * math.sin(math.tau * 660 * i / 48000) if i >= start else 0) +
                           (.3 * math.sin(math.tau * 440 * i / 48000) if i >= mic else 0))
        return pcm

    def test_unrounded_boundaries_and_stereo_confirmation(self):
        pcm = self.samples(4111, 5071, 4623)
        edges = recovery_edges(pcm, 12000, dict(system=4111, microphone=4623))
        self.assertEqual(edges["system"]["aligned_delay"], 960)
        self.assertEqual(edges["system"]["left"]["aligned_delay"], 0)
        self.assertEqual(edges["system"]["right"]["aligned_delay"], 960)
        self.assertEqual(edges["microphone"]["aligned_delay"], 0)
        self.assertTrue(720 <= edges["system"]["center_delta"] <= 960)
        self.assertTrue(-240 <= edges["microphone"]["center_delta"] <= 0)

    def test_last_window_ends_at_exact_mix_interruption(self):
        from recording_content import HANN, SHORT, tone_level

        pcm = self.samples(4111, 4111, 10000)
        start = 1317
        for i in range(start-SHORT, start):
            pcm[2*(LEAD_IN+i)+1] = .15 * math.sin(math.tau*660*i/48000)
        def read(starts):
            return recovery_edges(pcm, 12000, dict(system=4111), starts=starts)["system"]

        edge = read(dict(system=start))
        samples = [pcm[2*(LEAD_IN+start-SHORT+i)+1]*HANN[i] for i in range(SHORT)]
        self.assertEqual(edge["right"]["before_level"], tone_level(samples, 660))
        self.assertEqual(edge["left"]["before_level"], 0.)
        for starts in ({}, dict(system=479), dict(system=4111), dict(microphone=start)):
            with self.subTest(starts=starts), self.assertRaises(ValueError):
                read(starts)

    def test_first_window_starts_at_the_exact_mix_return(self):
        from recording_content import SHORT, HANN, tone_level

        pcm = self.samples(4111, 5071, 4623)
        result = recovery_edges(pcm, 12000, dict(system=4111, microphone=4623))
        for name, start, hz in (("system", 4111, 660), ("microphone", 4623, 440)):
            for index, side in enumerate(("left", "right")):
                edge = result[name][side]
                samples = [pcm[(LEAD_IN + start + i)*2 + index]*HANN[i] for i in range(SHORT)]
                self.assertAlmostEqual(edge["first_level"], tone_level(samples, hz))
                self.assertEqual(edge["first_level"] >= .02, edge["first_five"][0] == "1")
        self.assertEqual(result["system"]["left"]["first_five"], "11111")
        self.assertEqual(result["system"]["right"]["first_five"], "00111")
        self.assertEqual(result["system"]["first_five"], "00111")

    def test_first_strong_window_can_precede_sustained_confirmation(self):
        pcm = self.samples(4111, 4111, 10000)
        for i in range(4111+480, 4111+960):
            pcm[2*(LEAD_IN+i)] = 0.
        edge = recovery_edges(pcm, 12000, dict(system=4111))["system"]
        self.assertEqual(edge["left"]["first_five"], "10111")
        self.assertEqual(edge["right"]["first_five"], "11111")
        self.assertGreater(edge["left"]["first_level"], .02)
        self.assertEqual(edge["aligned_delay"], 960)

    def test_restart_keeps_original_observations_and_requires_clean_control(self):
        end, cut = 7000, 5500
        pcm = self.samples(end, end, 10000)
        for i in range(cut, cut+512):
            pcm[(LEAD_IN+i)*2] = .15 * math.sin(math.tau*660*i/48000)
        with self.assertRaisesRegex(ValueError, "expected quiet system left"):
            recovery_edges(pcm, 12000, dict(system=end))
        edge = recovery_edges(pcm, 12000, dict(system=end), restarts=[cut])["system"]
        control = edge["restart_control"]
        self.assertEqual((control["cut"], control["start"]), (cut, cut-960))
        self.assertTrue(control["crossings"])
        for hit in control["crossings"]:
            self.assertEqual(hit["side"], "left")
            self.assertTrue(end-1440 <= hit["start"] < end-960)
            self.assertGreaterEqual(hit["level"], .02)
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            recovery_edges(pcm, 12000, dict(system=end), restarts=[cut, cut+600])
        for i in range(cut-960, cut):
            pcm[(LEAD_IN+i)*2] = .15 * math.sin(math.tau*660*i/48000)
        with self.assertRaisesRegex(ValueError, "control"):
            recovery_edges(pcm, 12000, dict(system=end), restarts=[cut])

    def test_left_channel_recovers_after_right(self):
        pcm = self.samples(5647, 4111, 4111)
        edge = recovery_edges(pcm, 12000, dict(system=4111))["system"]
        self.assertEqual(edge["right"]["aligned_delay"], 0)
        self.assertEqual(edge["left"]["aligned_delay"], 1440)
        self.assertEqual(edge["center_delta"], edge["left"]["center_delta"])

    def test_reject_missing_speaker_and_uninterrupted_tone(self):
        for left, right in ((4100, 12000), (0, 4100)):
            with self.subTest(left=left), self.assertRaises(ValueError):
                recovery_edges(self.samples(left, right, 4500), 12000, dict(system=4100))

    def test_exclude_padding_and_require_fifty_ms(self):
        pcm = self.samples(6001, 6001, 4612)
        with self.assertRaises(ValueError):
            recovery_edges(pcm, 8400, dict(system=6001, microphone=4612))
        self.assertEqual(recovery_edges(pcm, 8401, dict(system=6001, microphone=4612))["system"]["aligned_delay"], 0)


class Relink(unittest.TestCase):
    def setUp(self):
        self.gap = dict(start=44800, length=5760)
        self.audio = dict(windows=200)
        for mode in ("independent", "continuous"):
            self.audio[mode] = dict(system=dict(left=[], right=[]),
                                    microphone=dict(left=list(range(93,106)), right=list(range(93,106))))

    def test_exclude_partial_edges_and_find_first_five_strong_windows(self):
        self.audio["independent"]["system"]["left"] = [109]
        result = align(self.audio, self.gap)
        self.assertTrue(result["crosses_cut"])
        self.assertEqual(result["inside"], 11)
        self.assertEqual(result["continuous"]["recovered_after"], 320)
        self.assertEqual(result["independent"]["recovered_after"], 2240)

    def test_disconnect_only_the_monitor(self):
        for mode in ("independent", "continuous"):
            signals = self.audio[mode]
            signals["system"], signals["microphone"] = signals["microphone"], signals["system"]
        stats = align(self.audio, self.gap, "system")
        self.assertEqual(stats["continuous"]["system_weak"], [11, 11])
        self.assertEqual(stats["independent"]["mic_strong"], [11, 11])
        with self.assertRaises(ValueError):
            align(self.audio, self.gap)

    def test_wrong_speaker_and_stale_counts_are_detected(self):
        self.audio["continuous"]["microphone"]["right"] = []
        with self.assertRaises(ValueError):
            align(self.audio, self.gap)
        text = """Retry after 60 submitted frames
microphone: 90240/96000 aligned frames, missing 5760, longest 5760 frames
microphone gap offsets: widest input 44800, longest missing 44800 frames from mix start
microphone missing frames: expired 0, holes 3360, underrun 2400
microphone late after underrun: 60 frames, behind cursor"""
        report = dict(microphone=5760, remaining=2)
        self.assertEqual(dropout(text, report)["late"], 60)
        with self.assertRaises(ValueError):
            dropout(text.replace("60 frames, behind", "2401 frames, behind"), report)


if __name__ == "__main__":
    unittest.main()
