import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from audio_device_review import HOUR, RATE, review
from pulse_pairs import pulse_report


def fixture(seconds=3600):
    total = RATE*seconds
    line = (f"Input pulses: {seconds} pairs at 48000 Hz, system 24000..{total-24000}, "
            "mic minus system first -4, last 2, min -100, max 6, change 6 frames")
    row = dict(requested_seconds=seconds, mixed_frames=total, both_missing=0,
               pulses=pulse_report(line, seconds, total))
    for name in ("system", "microphone"):
        row[name] = dict(missing=0, expired=0, holes=0, underrun=0, resyncs=0,
                         clock=dict(mean_ppm=0.0, windows=seconds, elapsed_ticks=total,
                                    input_frames=total, outside_limit=0),
                         coverage=dict(accepted=total+480, measured=total, pending=480, interrupted=0))
    return row


class EmptyReturns(unittest.TestCase):
    def test_save_probe_and_review_first_read_separately_from_mix_loss(self):
        from audio_probe_report import device_row

        text = f"""system: {HOUR-8}/{HOUR} aligned frames, missing 8, peak 0.50, discontinuities 1, resyncs 1, rejected 0, latest rate unavailable, missing runs 1, longest 8 frames
system input: 1350004 packets, forward gaps 2, widest 256 frames, overlaps 0, repeated timestamps 0, backwards 0
system missing frames: expired 0, holes 8, underrun 0
system gap markers: 0 of 2 forward gaps without a discontinuity flag
system empty markers: 2 of 2 forward gaps with an EMPTY chunk
system all-zero returns: 1 of 2 EMPTY-marked gaps, 128 raw frames before clock acceptance
system first zero return positions: before gain 80 zero, 16 with signal, 8 missing, 24 unchecked"""
        timing = device_row(text, "system", HOUR, recovery=False)[-1]
        row = fixture()
        row["system"].update(timing, holes=8, missing=8, resyncs=1)
        row["system"]["empty_returns"]["first_read"]["path"] = "discard"
        saved = review(json.loads(json.dumps(row)), "synthetic")["baseline"]["tracks"]
        self.assertEqual(saved["system"]["empty_returns"], dict(marked=2, packets=1, frames=128,
                         first_read=dict(zero=80, signal=16, missing=8, unchecked=24)))
        self.assertEqual(saved["system"]["missing"], 8)
        self.assertNotIn("empty_returns", saved["microphone"])
        old = device_row(text.rsplit("\n", 1)[0], "system", HOUR, recovery=False)[-1]
        self.assertNotIn("first_read", old["empty_returns"])
        for verdict in ("accepted", "rejected"):
            raw = text+"\nsystem zero return clock: "+verdict
            if verdict == "rejected":
                with self.assertRaisesRegex(ValueError, "clock"):
                    device_row(raw, "system", HOUR, recovery=False)
                raw = raw.replace("rejected 0", "rejected 1")
            row["system"].update(device_row(raw, "system", HOUR, recovery=False)[-1])
            tracks = review(json.loads(json.dumps(row)), "synthetic")["baseline"]["tracks"]
            self.assertEqual(tracks["system"]["empty_returns"]["first_clock"], verdict)
        with self.assertRaisesRegex(ValueError, "offline replay"):
            review(dict(row, report_type="offline_clock_replay"), "synthetic")

    def test_remaining_packets_must_still_fit(self):
        from audio_device_review import track_summary

        track = fixture()["system"]
        track.update(timestamp_gaps=2, packet_counts=dict(raw=360002, rejected=1),
                     packet_sizes=dict(raw_frames=HOUR+608, rejected_frames=128,
                                       minimum=128, maximum=480, changes=1))
        valid = dict(marked=2, packets=1, frames=128)
        self.assertEqual(track_summary(dict(track, empty_returns=valid), HOUR)["empty_returns"], valid)
        # Only one 128-frame packet fits when every other packet must be at most 480.
        first = dict(zero=0, signal=0, missing=0, unchecked=128)
        rejected = dict(valid, first_clock="rejected", first_read=first)
        self.assertEqual(track_summary(dict(track, empty_returns=rejected), HOUR)["empty_returns"], rejected)
        for bad in (dict(rejected, first_clock="accepted"), dict(rejected, first_clock=True),
                    dict(valid, first_clock="accepted")):
            with self.assertRaisesRegex(ValueError, "clock"):
                track_summary(dict(track, empty_returns=bad), HOUR)
        with self.assertRaisesRegex(ValueError, "outside EMPTY"):
            track_summary(dict(track, empty_returns=dict(valid, packets=2, frames=256)), HOUR)

    def test_reject_impossible_saved_positions_and_packet_bounds(self):
        from audio_device_review import track_summary

        track = fixture()["system"]
        track.update(timestamp_gaps=2, packet_sizes=dict(raw_frames=HOUR+480, rejected_frames=0,
                     minimum=480, maximum=480, changes=0))
        first = dict(zero=480, signal=0, missing=0, unchecked=0)
        valid = dict(marked=2, packets=2, frames=960, first_read=first)
        accepted = dict(valid, first_clock="accepted")
        self.assertEqual(track_summary(dict(track, empty_returns=accepted), HOUR)["empty_returns"], accepted)
        with self.assertRaisesRegex(ValueError, "clock"):
            track_summary(dict(track, empty_returns=dict(valid, first_clock="rejected")), HOUR)
        self.assertEqual(track_summary(dict(track, empty_returns=valid), HOUR)["empty_returns"], valid)
        for bad in (dict(valid, marked=3), dict(valid, packets=0, frames=0), dict(valid, frames=961),
                    dict(valid, first_read=dict(first, zero=479)), dict(valid, first_read=dict(first, signal=False)),
                    dict(valid, first_read=dict(first, missing=1, zero=479))):
            with self.assertRaises(ValueError):
                track_summary(dict(track, empty_returns=bad), HOUR)


class DevicePulseWindows(unittest.TestCase):
    @staticmethod
    def traced(seconds):
        from pulse_pairs import pulse_trace

        row = fixture(seconds)
        last = seconds-1
        row["pulses"] = pulse_report(
            f"Input pulses: {seconds} pairs at 48000 Hz, system 24000..{RATE*seconds-24000}, "
            f"mic minus system first 0, last 0, min 0, max {6*(last//2)}, change 0 frames", seconds, RATE*seconds)
        lines = []
        for i in range(seconds):
            t = i*RATE+24000
            lines.append(f"Pulse pair {i}: system {t}, microphone {t+6*min(i,last-i)}")
            lines.append(f"Pulse second {i}: system missing 0, microphone missing 0, both missing 0")
        row["pulse_trace"] = pulse_trace("\n".join(lines), row)
        return row

    def test_recompute_reversal_even_with_identical_endpoints(self):
        row = self.traced(3600)
        row["pulse_windows"] = [{"private": "discard"}]
        row["pulse_trace"]["pairs"][100]["device"] = "discard"
        result = review(row, "synthetic")
        self.assertFalse(result["physical_hour_for_review"])
        self.assertNotIn("discard", json.dumps(result))
        self.assertEqual(result["baseline"]["pulses"]["relative_ppm"], 0)
        windows = result["baseline"]["pulse_windows"]
        self.assertEqual([w["offset_trend"]["slope_ppm"] for w in windows], [125]*6+[-125]*6)
        self.assertEqual(windows[5]["offset_frames"]["peak_change"], 10794)

    def test_legacy_summary_and_last_partial_window(self):
        self.assertNotIn("pulse_windows", review(fixture(), "physical")["baseline"])
        row = self.traced(302)
        for second in row["pulse_trace"]["missing_by_second"]:
            del second["both"]
        first, tail = review(row, "synthetic")["baseline"]["pulse_windows"]
        self.assertNotIn("any_missing", first)
        self.assertEqual(tail["pairs"], 2)
        self.assertIsNone(tail["offset_trend"])

    def test_saved_marker_must_avoid_missing_frames_and_guards(self):
        row = self.traced(6)
        row["system"].update(missing=1, holes=1, mix_losses=dict(complete=True, spans=[dict(start=23760, frames=1)]))
        row["microphone"]["mix_losses"] = dict(complete=True, spans=[])
        row["pulse_trace"]["missing_by_second"][0]["system"] = 1
        with self.assertRaisesRegex(ValueError, "pulse overlaps"):
            review(row, "synthetic")
        span = row["system"]["mix_losses"]["spans"][0]
        span["start"] = 23759
        self.assertEqual(review(row, "synthetic")["baseline"]["pulse_windows"][0]["any_missing"], 1)
        span["start"] = row["mixed_frames"]
        with self.assertRaisesRegex(ValueError, "saved mixer range"):
            review(row, "synthetic")

    def test_inconsistent_saved_trace_cannot_qualify(self):
        for problem in ("missing", "length", "boolean", "cadence", "peak", "totals", "shared"):
            row = self.traced(6)
            trace = row["pulse_trace"]
            if problem == "missing":
                del row["pulses"]
            elif problem == "length":
                trace["pairs"].pop()
            elif problem == "boolean":
                trace["missing_by_second"][0]["system"] = False
            elif problem == "cadence":
                for name in ("system", "microphone"):
                    trace["pairs"][2][name] += 4801
            elif problem == "peak":
                trace["pairs"][2]["microphone"] += 1
            elif problem == "totals":
                trace["missing_by_second"][0]["system"] = 1
            else:
                del trace["missing_by_second"][0]["both"]
            with self.subTest(problem=problem), self.assertRaises((KeyError, ValueError)):
                review(row, "physical")


class DevicePacketReview(unittest.TestCase):
    system = ("system packet sizes: 172800608 raw frames, 128 rejected frames, min 128, max 480, 2 changes\n"
              "system rejected positions: 1 consumed, 2 expired, 3 holes, 4 beyond, 8 equal, "
              "10 left differs, 20 right differs, 80 both differ\n")
    mic = ("microphone packet sizes: 172800480 raw frames, 0 rejected frames, min 480, max 480, 0 changes\n"
           "microphone rejected positions: 0 consumed, 0 expired, 0 holes, 0 beyond, 0 equal, "
           "0 left differs, 0 right differs, 0 both differ\n")

    def sample(self, text=None):
        from audio_probe_report import device_row
        from probe_packets import attach_packets
        row = fixture()
        text = self.system+self.mic if text is None else text
        for name, count in (("system", 1), ("microphone", 0)):
            detail = (f"{name}: {HOUR}/{HOUR} aligned frames, missing 0, peak 0.4, discontinuities 0, "
                      f"resyncs 0, rejected {count}, latest rate +0.0 ppm, missing runs 0, longest 0 frames\n"
                      f"{name} input: {360001+count} packets, forward gaps 0, widest 0 frames, "
                      f"overlaps 0, repeated timestamps {count}, backwards 0\n"
                      f"{name} missing frames: expired 0, holes 0, underrun 0\n")
            packets, rejected, *_ = device_row(detail+text, name, HOUR, recovery=False)
            attach_packets(row[name], detail+text, name, packets, rejected, False)
        return row

    edges = ("system size changes: 2 retained, 0 omitted\n"
             "system size change: packet 5 starts -2, 480 to 128 frames, offset -128, cycle 10246, wait unknown\n"
             "system size clock: packet 5 rejected, marked false, corrected offset -128\n"
             "system size change: packet 6 starts 126, 128 to 480 frames, offset 0, cycle 10374, wait 763 ns\n"
             "system size clock: packet 6 continuous, marked false, corrected offset 0\n"
             "microphone size changes: 0 retained, 0 omitted\n")

    def test_preserve_size_decisions_but_not_graph_timestamps(self):
        row = self.sample(self.system+self.mic+self.edges)
        tracks = review(row, "synthetic")["baseline"]["tracks"]
        events = tracks["system"]["packet_transitions"]["events"]
        self.assertEqual(events[0], dict(packet=5, before=480, after=128, wait_ns=None, offset=-128,
                                         clock="rejected", marked=False, corrected=-128))
        self.assertEqual(events[1]["wait_ns"], 763)
        self.assertEqual(tracks["microphone"]["packet_transitions"], dict(events=[], omitted=0))
        self.assertNotIn("packet_transitions", self.sample()["system"])
        del row["microphone"]["packet_transitions"]
        with self.assertRaisesRegex(ValueError, "dual-input"):
            review(row, "synthetic")

    def test_recheck_saved_transitions(self):
        text = self.system+self.mic+self.edges
        for a, b in (("clock: packet 6", "clock: packet 7"), ("2 retained", "1 retained"),
                     ("wait unknown", "wait -1 ns"), ("corrected offset 0", "corrected offset 97"),
                     ("480 to 128", "480 to 480"), ("continuous", "reset"), ("continuous", "rejected")):
            with self.subTest(a=a), self.assertRaises(ValueError):
                self.sample(text.replace(a, b))
        for key, value in (("packet", 5), ("packet", 7), ("before", 127), ("cycle", 42),
                           ("wait_ns", False), ("clock", "unknown"), ("corrected", True)):
            row = self.sample(text)
            row["system"]["packet_transitions"]["events"][1][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                review(row, "synthetic")

    def test_preserve_truncated_sequence_without_guessing_tail(self):
        from probe_packets import attach_packets, checked_transitions
        text = ("system packet sizes: 12672 raw frames, 0 rejected frames, min 128, max 256, 65 changes\n"
                "system size changes: 64 retained, 1 omitted\n")
        for i in range(1, 65):
            a, b = (128, 256) if i % 2 else (256, 128)
            text += (f"system size change: packet {i} starts 0, {a} to {b} frames, offset 0, cycle 0, wait 0 ns\n"
                     f"system size clock: packet {i} unavailable\n")
        track = dict(coverage=dict(accepted=12672), resyncs=0)
        attach_packets(track, text, "system", 66, 0, False)
        trace = track["packet_transitions"]
        self.assertEqual(trace["omitted"], 1)
        self.assertEqual(len(trace["events"]), 64)
        self.assertIsNone(trace["events"][-1]["clock"])
        trace["omitted"] = 0
        with self.assertRaises(ValueError):
            checked_transitions(track)

    def test_rejected_frames_are_never_added_to_mixed_loss(self):
        row = self.sample()
        result = review(row, "synthetic")["baseline"]
        self.assertEqual(result["any_missing"], 0)
        system, mic = (result["tracks"][k] for k in ("system", "microphone"))
        self.assertEqual(system["packet_counts"], dict(raw=360002, rejected=1))
        self.assertEqual(system["packet_sizes"]["rejected_frames"], 128)
        self.assertEqual(system["rejected_samples"], dict(comparable=118, different=110, unavailable=10))
        self.assertEqual(system["rejected_positions"]["holes"], 3)
        self.assertEqual(mic["rejected_samples"], dict(comparable=0, different=0, unavailable=0))
        for name in ("system", "microphone"):
            row[name].pop("rejected_positions")
            row[name].pop("packet_counts")
        legacy = review(row, "synthetic")["baseline"]["tracks"]["system"]
        self.assertEqual(legacy["packet_sizes"], system["packet_sizes"])
        self.assertNotIn("rejected_samples", legacy)
        self.assertNotIn("packet_counts", legacy)

    def test_repeat_summary_is_a_subset_of_rejections_and_not_added_to_mix_losses(self):
        from probe_packets import attach_packets
        row = self.sample()
        track = row["system"]
        track["timestamp_gaps"] = 1
        # Two previously accepted 128-frame packets instead of two 480-frame packets.
        track["coverage"]["accepted"] -= 704
        track["coverage"]["measured"] -= RATE
        track["coverage"]["pending"] += RATE-704
        track["clock"].update(windows=3599, input_frames=HOUR-RATE, elapsed_ticks=HOUR-RATE)
        text = self.system.replace("172800608", "172799904")
        count = "system rejected repeated starts immediately after one-packet gaps: 1\n"
        pos = "system rejected repeat positions: 8 equal, 110 different, 10 unavailable\n"
        win = "system rejected repeat windows: 128 open, 0 occupied, 0 unavailable, 0 intact pairs\n"
        attach_packets(track, text+count+pos+win, "system", 360002, 1, False)
        result = review(row, "synthetic")["baseline"]
        self.assertEqual(result["any_missing"], 0)
        repeat = result["tracks"]["system"]["repeated_returns"]
        self.assertEqual(repeat["windows"]["open"], 128)
        self.assertEqual(repeat["positions"]["different"], 110)
        self.assertEqual(repeat["reported"], 1)
        self.assertEqual(result["tracks"]["system"]["timestamp_gaps"], 1)
        self.assertNotIn("located", repeat)
        self.assertNotIn("repeated_returns", result["tracks"]["microphone"])
        for extra in (count*2, pos, count+win, count+pos+win.replace("0 intact", "1 intact"),
                      count+pos.replace("8 equal, 110", "9 equal, 109"), count.replace(": 1", ": 2")):
            with self.assertRaises(ValueError):
                attach_packets(dict(coverage=track["coverage"], timestamp_gaps=1), text+extra,
                               "system", 360002, 1, False)
        for change in (dict(timestamp_gaps=0), dict(timestamp_gaps=360001), dict(repeated_returns={"reported": True}),
                       dict(repeated_returns=dict(repeat, untrusted="ignored")),
                       dict(repeated_returns=dict(repeat, positions=dict(repeat["positions"], equal=7)))):
            with self.assertRaises(ValueError):
                review(dict(row, system=dict(track, **change)), "synthetic")

    def test_first_repeat_survives_review_without_a_trace(self):
        from probe_packets import attach_packets
        base = self.sample(self.system.splitlines()[0]+"\n"+self.mic.splitlines()[0]+"\n")
        track = base["system"]
        track["timestamp_gaps"] = 1
        track["coverage"]["accepted"] -= 704
        track["coverage"]["measured"] -= RATE
        track["coverage"]["pending"] += RATE-704
        track["clock"].update(windows=3599, input_frames=HOUR-RATE, elapsed_ticks=HOUR-RATE)
        original = self.system.splitlines()[0].replace("172800608", "172799904")+"\n"
        count = "system rejected repeated starts immediately after one-packet gaps: 1\n"
        line = "system first rejected repeat vs buffered audio: 8 identical, 110 different, 10 unavailable stereo frames\n"
        attach_packets(track, original+count+line, "system", 360002, 1, False)
        saved = review(json.loads(json.dumps(base)), "synthetic")["baseline"]["tracks"]["system"]["repeated_returns"]
        self.assertEqual(saved, dict(reported=1, first=dict(equal=8, different=110, unavailable=10)))
        interval = ("system return to first rejected repeat: dequeue 0 ns, mixer delivery 100 ns, "
                    "graph clock -128 frames, stream ticks unavailable\n")
        attach_packets(track, original+count+line+interval, "system", 360002, 1, False)
        summary = review(json.loads(json.dumps(base)), "synthetic")["baseline"]["tracks"]["system"]
        timing = summary["repeated_returns"]["first_timing"]
        self.assertEqual(timing, dict(dequeue_ns=0, delivery_ns=100, graph_step=-128, stream_step=None))
        dispatch = "system first repeat dispatch: same dispatch true, queue change -128 frames\n"
        attach_packets(track, original+count+line+interval+dispatch, "system", 360002, 1, False)
        restored = review(json.loads(json.dumps(base)), "synthetic")["baseline"]["tracks"]["system"]
        sample = restored["repeated_returns"]["first_dispatch"]
        self.assertEqual(sample, dict(same_dispatch=True, queue_change=-128))
        for bad in (None, dict(sample, same_dispatch=0), dict(sample, queue_change=True),
                    dict(sample, queue_change=2**65), dict(sample, extra=0)):
            track["repeated_returns"]["first_dispatch"] = bad
            with self.assertRaises(ValueError):
                review(base, "synthetic")
        del track["repeated_returns"]["first_dispatch"]
        for bad in (interval*2, interval.replace("100 ns", "100 ms"), interval.replace("0 ns,", "-2 ns,", 1),
                    interval.replace("-128", str(2**64)), interval.replace("unavailable", "-1 frames")):
            with self.assertRaises(ValueError):
                attach_packets(dict(coverage=track["coverage"], timestamp_gaps=1),
                               original+count+line+bad, "system", 360002, 1, False)
        for invalid in (None, {}, dict(timing, stream_step=True), dict(timing, delivery_ns=None),
                        dict(timing, graph_step=None, stream_step=128), dict(timing, absolute=0)):
            track["repeated_returns"]["first_timing"] = invalid
            with self.assertRaises(ValueError):
                review(base, "synthetic")
        del track["repeated_returns"]["first_timing"]
        traced = self.system.replace("172800608", "172799904")
        with self.assertRaisesRegex(ValueError, "exceeds all rejection"):
            attach_packets(dict(coverage=track["coverage"], timestamp_gaps=1),
                           traced+count+line.replace("8 identical, 110", "9 identical, 109"),
                           "system", 360002, 1, False)
        for bad in (line, count+line*2, count+line.replace("110", "109"), count+line.replace("8 identical", "8")):
            with self.assertRaises(ValueError):
                attach_packets(dict(coverage=track["coverage"], timestamp_gaps=1), original+bad,
                               "system", 360002, 1, False)
        for bad in (None, dict(equal=True, different=117, unavailable=10), dict(equal=128, different=0),
                    dict(equal=0, different=127, unavailable=0), dict(equal=129, different=0, unavailable=-1)):
            track["repeated_returns"]["first"] = bad
            with self.assertRaises(ValueError):
                review(base, "synthetic")

    def test_first_comparison_must_leave_room_for_remaining_repeats(self):
        from clock_rejections import check_first_repeat
        first = dict(equal=256, different=0, unavailable=0)
        summary = dict(reported=2, first=first)
        check_first_repeat(summary, 128, 256, 384, 384)
        with self.assertRaises(ValueError):
            check_first_repeat(summary, 128, 256, 256, 383)
        summary["positions"] = dict(equal=255, different=129, unavailable=0)
        with self.assertRaises(ValueError):
            check_first_repeat(summary, 128, 256, 256, 512)

    def test_review_preserves_snapshot_categories_without_raw_stamps(self):
        from copy import deepcopy
        from probe_packets import attach_packets
        base = self.sample()
        track = base["system"]
        track["timestamp_gaps"] = 1
        track["coverage"]["accepted"] -= 704
        track["coverage"]["measured"] -= RATE
        track["coverage"]["pending"] += RATE-704
        track["clock"].update(windows=3599, input_frames=HOUR-RATE, elapsed_ticks=HOUR-RATE)
        original = self.system.replace("172800608", "172799904")
        report = original + """system rejected repeated starts immediately after one-packet gaps: 1
system rejected repeat positions: 8 equal, 110 different, 10 unavailable
system rejected repeat windows: 0 open, 0 occupied, 128 unavailable, 0 intact pairs
system repeat snapshots: 1 retained, 0 omitted
system repeat snapshot: packet 41 for 128 frames, gap 0 open, 0 occupied, 128 passed, 0 expired, 0 pending, return 8 equal, 110 different, 1 passed, 2 expired, 3 holes, 4 pending
"""
        attach_packets(track, report, "system", 360002, 1, False)
        saved = review(base, "synthetic")["baseline"]["tracks"]["system"]["repeated_returns"]
        row, = saved["snapshots"]["rows"]
        self.assertEqual(row["packet"], 41)
        self.assertEqual(row["gap"]["passed"], 128)
        self.assertFalse(row["intact"])
        track["repeated_returns"]["first"] = dict(equal=8, different=110, unavailable=10)
        self.assertEqual(review(base, "synthetic")["baseline"]["tracks"]["system"]["repeated_returns"]["first"],
                         track["repeated_returns"]["first"])
        from clock_rejections import check_snapshots
        with self.assertRaisesRegex(ValueError, "first comparison"):
            check_snapshots(saved["snapshots"], dict(packets=360002, min_frames=128, max_frames=480),
                            dict(saved, first=dict(equal=9, different=109, unavailable=10)))
        self.assertNotIn("located", saved)
        self.assertNotIn("channels", saved)
        split = "system repeat channels: packet 41, 10 left only, 20 right only, 80 both differ\n"
        attach_packets(track, report+split, "system", 360002, 1, False)
        checked = review(json.loads(json.dumps(base)), "synthetic")
        categories = checked["baseline"]["tracks"]["system"]["repeated_returns"]["channels"]
        self.assertEqual(categories, [dict(packet=41, left_only=10, right_only=20, both=80)])
        for changes in (dict(packet=42), dict(left_only=11, right_only=19), dict(both=79),
                        dict(left_only=True), dict(stamp=1), dict(right_only=-1)):
            bad = deepcopy(base)
            bad["system"]["repeated_returns"]["channels"][0].update(changes)
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                review(bad, "synthetic")
        for key in ("rejected_positions", "snapshots"):
            bad = deepcopy(base)
            container = bad["system"] if key == "rejected_positions" else bad["system"]["repeated_returns"]
            del container[key]
            with self.assertRaises(ValueError):
                review(bad, "synthetic")
        for invalid in (original+split, report+split*2, report+split.replace("41", "42")):
            with self.assertRaises(ValueError):
                attach_packets(deepcopy(track), invalid, "system", 360002, 1, False)
        for changes in (dict(packet=1), dict(packet=360002), dict(intact=0), dict(stamp=0),
                        dict(gap=dict(row["gap"], expired=False)),
                        dict(returned=dict(row["returned"], expired=1, holes=4))):
            bad = deepcopy(base)
            bad["system"]["repeated_returns"]["snapshots"]["rows"][0].update(changes)
            with self.assertRaises(ValueError):
                review(bad, "synthetic")
        with self.assertRaisesRegex(ValueError, "without summary"):
            attach_packets(track, original+report[report.index("system repeat snapshots"):],
                           "system", 360002, 1, False)

    def test_repeated_return_requires_two_possible_accepted_lengths(self):
        from probe_packets import checked_repeats
        row = self.sample()["system"]
        row.update(timestamp_gaps=1, repeated_returns=dict(reported=1))
        with self.assertRaisesRegex(ValueError, "repeat lengths"):
            checked_repeats(row)
        row["packet_sizes"]["raw_frames"] -= 704
        checked_repeats(row)
        self.assertEqual(row["repeated_returns"], dict(reported=1))
        row["packet_counts"]["raw"] = 2
        with self.assertRaisesRegex(ValueError, "population"):
            checked_repeats(row)

    def test_variable_repeat_population_matches_possible_packet_lengths(self):
        from itertools import product
        from probe_packets import checked_repeats

        # Four accepted packets, two rejections. For each repeat, the two
        # preceding accepted lengths and the rejected length must coincide.
        # Enumerate possible totals independently of the range calculation.
        lengths = range(96, 100)
        for count in (1, 2):
            allowed = set()
            for repeats in product(range(97, 100), repeat=count):
                for accepted in product(lengths, repeat=4-2*count):
                    for refused in product(lengths, repeat=2-count):
                        allowed.add((2*sum(repeats)+sum(accepted), sum(repeats)+sum(refused)))
            for kept, dropped in product(range(384, 397), range(192, 199)):
                row = dict(timestamp_gaps=count, packet_counts=dict(raw=6, rejected=2),
                           packet_sizes=dict(minimum=96, maximum=99, raw_frames=kept+dropped,
                                             rejected_frames=dropped),
                           repeated_returns=dict(reported=count))
                if (kept, dropped) in allowed:
                    checked_repeats(row)
                else:
                    with self.assertRaises(ValueError):
                        checked_repeats(row)

    def test_packet_counts_use_the_same_raw_clock_as_wait_groups(self):
        row = self.sample()
        for name in ("system", "microphone"):
            track = row[name]
            n = track["packet_counts"]["raw"]
            track["timestamp_gaps"] = 0
            empty = dict(below=0, reached=0, unavailable=0)
            track["runnable_waits"] = dict(packets=n, contiguous=dict(empty, below=360000),
                                           gap=empty, other=dict(empty, unavailable=n-360001))
        review(row, "synthetic")
        trace = row["system"]["runnable_waits"]
        trace["packets"] -= 1
        trace["other"]["unavailable"] -= 1
        with self.assertRaisesRegex(ValueError, "packet totals"):
            review(row, "synthetic")

    def test_malformed_or_unpaired_evidence_is_not_a_measured_zero(self):
        from probe_packets import attach_packets
        text = self.system+self.mic
        for bad in (text+self.mic, text.replace("80 both", "81 both"), text.replace("172800608", "172800609"),
                    text.replace("system rejected positions", "missing"), text.replace("2 changes", "0 changes")):
            with self.assertRaises(ValueError):
                self.sample(bad)
        with self.assertRaises(ValueError):
            attach_packets(fixture()["system"], text, "system", 360002, 1, True)
        for field in ("packet_sizes", "packet_counts", "rejected_positions"):
            row = self.sample()
            row["system"].pop(field)
            with self.assertRaises(ValueError):
                review(row, "unknown")
        for field, key, value in (("packet_counts", "rejected", 2), ("rejected_positions", "consumed", True),
                                  ("rejected_positions", "beyond", 5), ("packet_sizes", "raw_frames", 0)):
            row = self.sample()
            row["system"][field][key] = value
            with self.assertRaises(ValueError):
                review(row, "unknown")


class WorkerClock(unittest.TestCase):
    line = "PipeWire probe worker: elapsed 4000000000 ns, CPU 80000000 ns, runnable wait 12000000 ns, timeslices 420"

    def test_probe_slice_is_explicit_and_never_inferred_from_wait_charges(self):
        from worker_clock import attach
        from audio_probe_report import interrupted_pulses
        from audio_device_review import stopped

        label = "PipeWire audio worker CPU time slice: 500 us\n"
        data = fixture()
        attach(data, self.line)
        self.assertNotIn("audio_worker_slice_us", review(data, "unknown")["baseline"])
        attach(data, label+self.line)
        self.assertEqual(review(data, "synthetic")["baseline"]["audio_worker_slice_us"], 500)
        prefix = ("Interrupted pulse probe: 48480 of 288000 frames at 48000 Hz\n"
                  "Interrupted pulse second 0: system missing 512, markers 1, microphone missing 0, markers 1\n"
                  "Interrupted pulse second 1: system missing 480, markers 0, microphone missing 0, markers 0\n")
        self.assertEqual(stopped(interrupted_pulses(label+prefix, 6))["audio_worker_slice_us"], 500)
        self.assertNotIn("audio_worker_slice_us", stopped(interrupted_pulses(prefix, 6)))
        for text in (label*2, "later\n"+label, label.replace("500", "100"), label.replace("us", "ms")):
            with self.assertRaisesRegex(ValueError, "worker slice"):
                attach({}, text)
        for options in (dict(host=True), dict(replay=True)):
            with self.assertRaisesRegex(ValueError, "worker slice"):
                attach({}, label, **options)
        for value in (500.0, True, 0, 2100):
            with self.assertRaises(ValueError):
                review(dict(data, audio_worker_slice_us=value), "unknown")
        with self.assertRaisesRegex(ValueError, "worker slice"):
            review(dict(data, report_type="offline_clock_replay"), "unknown")

    def test_one_shared_worker_with_its_own_duration(self):
        from worker_clock import attach

        data = fixture()
        self.assertNotIn("worker", review(data, "unknown")["baseline"])
        attach(data, "unrelated line\n"+self.line)
        result = review(data, "synthetic")
        worker = result["baseline"]["worker"]
        self.assertEqual((worker["cpu_ms_per_second"], worker["wait_ms_per_second"]), (20, 3))
        self.assertTrue(worker["wait_observed"])
        self.assertFalse(result["physical_hour_for_review"])
        self.assertNotIn("worker", result["baseline"]["tracks"]["system"])

    def test_wait_can_be_zero_or_charged_after_the_interval(self):
        from worker_clock import attach, rates

        data = {}
        attach(data, self.line.replace("12000000", "0"))
        self.assertFalse(rates(data["worker"])["wait_observed"])
        data["worker"]["runnable_wait_ns"] = 5_000_000_000
        self.assertEqual(rates(data["worker"])["wait_ms_per_second"], 1250)

    def test_reject_malformed_duplicate_and_misplaced_counters(self):
        from worker_clock import attach

        for text in (self.line+"\n"+self.line, self.line+" extra", self.line.replace("420", "-1"),
                     self.line.replace("420", str(2**64)), self.line.replace("4000000000", "0")):
            with self.assertRaisesRegex(ValueError, "worker"):
                attach({}, text)
        for options in (dict(host=True), dict(replay=True)):
            with self.assertRaisesRegex(ValueError, "worker"):
                attach({}, self.line, **options)
        data = fixture()
        attach(data, self.line)
        data["report_type"] = "offline_clock_replay"
        with self.assertRaisesRegex(ValueError, "worker"):
            review(data, "physical")
        del data["report_type"]
        data["worker"]["timeslices"] = True
        with self.assertRaisesRegex(ValueError, "worker"):
            review(data, "unknown")


class DeviceReview(unittest.TestCase):
    def test_completed_report_does_not_prove_hardware_origin(self):
        row = fixture()
        for origin in ("unknown", "synthetic"):
            self.assertFalse(review(row, origin)["physical_hour_for_review"])
        row["report_type"] = "offline_clock_replay"
        result = review(row, "physical")
        self.assertFalse(result["physical_hour_for_review"])
        self.assertIn("offline_replay", result["baseline"]["limitations"])

    def test_peak_change_can_exceed_signed_endpoint_change(self):
        result = review(fixture(), "physical")
        self.assertTrue(result["physical_hour_for_review"])
        pulses = result["baseline"]["pulses"]
        self.assertEqual((pulses["change_frames"], pulses["peak_change_frames"]), (6, 96))
        self.assertGreater(pulses["relative_ppm"], 0)

    def test_one_block_short_on_common_clock(self):
        row = fixture()
        row["mixed_frames"] = HOUR-480
        self.assertIn("short_mix", review(row, "physical")["baseline"]["limitations"])

    def test_incomplete_observations_are_not_clean_zeros(self):
        row = fixture()
        del row["pulses"], row["microphone"]["coverage"]
        row["microphone"]["clock"] = None
        result = review(row, "physical")
        self.assertFalse(result["physical_hour_for_review"])
        self.assertEqual(result["baseline"]["limitations"],
                         ["microphone_clock_unavailable", "microphone_coverage_unavailable", "no_pulse_comparison"])

    def test_count_shared_frames_once(self):
        row = fixture()
        row["system"].update(missing=100, holes=100)
        row["microphone"].update(missing=80, expired=80)
        row["both_missing"] = 60
        result = review(row, "physical")["baseline"]
        self.assertEqual(result["any_missing"], 120)
        self.assertEqual(result["only_missing"], dict(system=40, microphone=20))
        self.assertNotIn("late", result["tracks"]["system"])

    def test_arrivals_are_a_subset_of_underruns_on_each_input(self):
        row = fixture()
        zeros = dict(total=0, within_10ms=0, through_50ms=0, through_200ms=0)
        arrivals = dict(total=17, within_10ms=9, through_50ms=5, through_200ms=3)
        row["system"]["late"] = zeros
        row["microphone"].update(missing=30, expired=3, holes=5, underrun=22, late=arrivals)
        base = review(row, "synthetic")["baseline"]
        self.assertEqual(base["any_missing"], 30)
        self.assertEqual(base["tracks"]["microphone"]["loss"], dict(expired=3, holes=5, underrun=22))
        self.assertEqual(base["tracks"]["microphone"]["late"], arrivals)
        self.assertEqual(base["tracks"]["system"]["late"], zeros)
        for invalid in (None, {}, dict(arrivals, within_10ms=True), dict(arrivals, total=16),
                        dict(arrivals, through_200ms=10, total=24), dict(arrivals, other=0)):
            row["microphone"]["late"] = invalid
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                review(row, "synthetic")
        del row["microphone"]["late"]
        with self.assertRaisesRegex(ValueError, "one input"):
            review(row, "synthetic")

    def test_corrupt_clock_loss_or_pulse_is_rejected(self):
        for key in ("pending", "ppm", "pulses", "mix", "bool", "loss", "joint", "interrupted"):
            row = fixture()
            if key == "pending":
                row["system"]["coverage"]["pending"] = 42
            elif key == "ppm":
                row["microphone"]["clock"]["mean_ppm"] = 10.0
            elif key == "pulses":
                row["pulses"]["change_frames"] = 0
            elif key == "mix":
                row["mixed_frames"] -= 1
            elif key == "bool":
                row["system"]["missing"] = False
            elif key == "loss":
                row["microphone"]["holes"] = 1
            elif key == "joint":
                row["both_missing"] = 1
            else:
                row["interrupted"] = True
            with self.subTest(key=key), self.assertRaises(ValueError):
                review(row, "physical")

    def test_cli_withholds_private_fields_and_rejects_duplicate_keys(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"private.json"
            cmd = [sys.executable, "-B", str(Path(__file__).with_name("audio_device_review.py")), str(path)]
            row = fixture()
            row["system"]["device"] = "PRIVATE"
            row["pulses"]["raw_log"] = "PRIVATE"
            path.write_text(json.dumps(row), encoding="utf-8")
            result = subprocess.run(cmd, text=True, capture_output=True)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(json.loads(result.stdout)["declared_origin"], "unknown")
            self.assertNotIn("PRIVATE", result.stdout)
            path.write_text('{"both_missing":0,'+json.dumps(row)[1:], encoding="utf-8")
            result = subprocess.run(cmd, text=True, capture_output=True)
            self.assertEqual((result.returncode, result.stdout), (2, ""))
            self.assertNotIn(str(path), result.stderr)


def prefix():
    return dict(interrupted=True, requested_seconds=6, mixed_frames=RATE+480, both_missing=240,
                seconds=[dict(frames=RATE, missing=dict(system=0, microphone=120, both=0),
                              markers=dict(system=1, microphone=1)),
                         dict(frames=480, missing=dict(system=240, microphone=480, both=240),
                              markers=dict(system=0, microphone=0))],
                ending_frames=dict(system=240, microphone=600, both=240))


class RecoveryReview(unittest.TestCase):
    def recovery(self, seconds):
        from audio_probe_report import saved_mix_losses

        result = fixture(seconds)
        result["both_missing"] = 128
        result["system"].update(missing=256, holes=256, longest_gap=128)
        result["microphone"].update(missing=128, holes=128, longest_gap=128)
        end = result["mixed_frames"] - 480
        text = f"""Mix interruptions (10 ms return): 1 confirmed, 0 unconfirmed, wait 384 frames total, 384 frames longest
Mix brief returns in confirmed waits: 128 frames
Longest recovered wait in full mix at 48 kHz: start frame {end-384}, stable from frame {end}, 256 missing, 128 briefly complete
Recovered wait loss at 48 kHz: 128 system only, 0 microphone only, 128 both missing
Continuous coverage after last miss in this wait (48 kHz mix frame): system {end}, microphone {end-256}
Stable return leading zeros before gain (first 480 frames): system left 0, right 1, microphone left 0, right 480
system mix losses: 2 spans
system mix loss: {end-384} for 128 frames, observed
system mix loss: {end-128} for 128 frames, unseen
microphone mix losses: 1 spans
microphone mix loss: {end-384} for 128 frames, observed"""
        saved_mix_losses(text, result, host=False, gap=None)
        return json.loads(json.dumps(result))

    def test_independent_baseline_and_fresh_recovery_windows(self):
        baseline, fresh = self.recovery(3600), self.recovery(6)
        fresh["interruptions"]["input_returns"]["device"] = "PRIVATE"
        out = review(baseline, "synthetic", permission=(prefix(), fresh))
        self.assertNotIn("PRIVATE", json.dumps(out))
        self.assertEqual(out["baseline"]["interruptions"], baseline["interruptions"])
        retry = out["recovery"]["permission"]["restarted"]["interruptions"]
        self.assertEqual(retry["input_returns"], dict(system=6*RATE-480, microphone=6*RATE-736))
        self.assertTrue(retry["verified_ranges"])
        fresh["system"]["mix_losses"] = dict(complete=False)
        with self.assertRaisesRegex(ValueError, "verification status"):
            review(fresh, "synthetic")
        fresh["interruptions"]["verified_ranges"] = False
        self.assertFalse(review(fresh, "synthetic")["baseline"]["interruptions"]["verified_ranges"])
        fresh["interruptions"]["input_returns"]["microphone"] += 1
        with self.assertRaisesRegex(ValueError, "source intervals"):
            review(fresh, "synthetic")

    def test_saved_return_positions_and_counts_are_rechecked(self):
        for path, value in (
            (("interruptions", "input_returns", "microphone"), HOUR-735),
            (("interruptions", "wait_sources", "both"), 127),
            (("interruptions", "brief_frames"), True),
            (("interruptions", "confirmed"), 2),
            (("interruptions", "return_zeros", 1, 1), 481),
            (("interruptions", "verified_ranges"), 1),
            (("system", "mix_losses", "spans", 1, "start"), HOUR-609),
            (("microphone", "mix_losses", "spans", 0, "frames"), 127),
        ):
            sample = self.recovery(3600)
            target = sample
            for k in path[:-1]:
                target = target[k]
            target[path[-1]] = value
            with self.subTest(path=path), self.assertRaises(ValueError):
                review(sample, "synthetic")

    def test_interrupted_worker_and_restart_have_independent_clocks(self):
        from worker_clock import attach, take_interrupted

        partial, restart = prefix(), fixture(6)
        lines = ["header", "Interrupted " + WorkerClock.line]
        partial["interrupted_worker"] = take_interrupted(lines)
        self.assertEqual(lines, ["header"])
        self.assertIsNone(take_interrupted(lines))
        attach(restart, WorkerClock.line.replace("4000000000", "8000000000"))
        result = review(fixture(), "synthetic", permission=(partial, restart))
        pair = result["recovery"]["permission"]
        self.assertEqual(pair["interrupted"]["worker"]["wait_ms_per_second"], 3)
        self.assertEqual(pair["restarted"]["worker"]["wait_ms_per_second"], 1.5)
        self.assertEqual(pair["interrupted"]["mixed_frames"], RATE+480)
        self.assertEqual(pair["interrupted"]["only_missing"], dict(system=0, microphone=360))
        self.assertEqual(pair["interrupted"]["any_missing"], 600)
        self.assertEqual(pair["restarted"]["only_missing"], dict(system=0, microphone=0))
        self.assertNotIn("worker", result["baseline"])
        self.assertFalse(result["physical_recovery_for_review"])

    def test_interrupted_worker_requires_one_terminal_row_and_measured_tail(self):
        from worker_clock import attach, take_interrupted

        row = "Interrupted " + WorkerClock.line
        for lines in ([row, row], [row, "extra"], [WorkerClock.line], [row + " extra"]):
            with self.assertRaisesRegex(ValueError, "worker"):
                take_interrupted(lines)
        with self.assertRaisesRegex(ValueError, "worker"):
            attach({}, row)
        data = prefix()
        data["interrupted_worker"] = take_interrupted([row])
        for field in ("ending_frames", "both_missing"):
            broken = dict(data)
            del broken[field]
            if field == "both_missing":
                broken["seconds"] = [dict(r, missing={k: v for k, v in r["missing"].items() if k != "both"})
                                     for r in data["seconds"]]
            with self.assertRaisesRegex(ValueError, "worker"):
                review(fixture(), "unknown", hotplug=(broken, fixture(6)))
        with self.assertRaisesRegex(ValueError, "completed"):
            review(dict(fixture(), interrupted_worker=data["interrupted_worker"]), "unknown")

    def test_interrupted_pair_waits_never_include_the_unfinished_pair(self):
        from worker_clock import attach, take_waits

        rows = [f"Interrupted {name} waits: 6 raw packets, 2 timestamp gaps, "
                "contiguous 1/0/1, gap 0/1/1, other 1/0/0" for name in ("system", "microphone")]
        lines = ["prefix", *rows]
        raw = dict(prefix(), interrupted_waits=take_waits(lines))
        self.assertEqual(lines, ["prefix"])
        item = review(fixture(), "synthetic", hotplug=(raw, fixture(6)))["recovery"]["hotplug"]
        counts = item["interrupted"]["runnable_waits"]["system"]
        self.assertEqual(counts["packets"], 6)
        self.assertEqual(counts["gap"], dict(measured=1, reached=1, unavailable=1, reached_percent=100))
        self.assertNotIn("worker", item["interrupted"])
        self.assertNotIn("runnable_waits", item["restarted"]["tracks"]["system"])
        for bad in (rows[:1], rows[::-1], rows*2, rows + ["extra"],
                    [rows[0].replace("2 timestamp", "0 timestamp"), rows[1]],
                    [rows[0].replace("6 raw", "5 raw"), rows[1]]):
            with self.assertRaisesRegex(ValueError, "waits"):
                take_waits(bad)
        with self.assertRaisesRegex(ValueError, "waits"):
            attach({}, "\n".join(rows))
        excess = dict(raw, inputs={name: dict(accepted_packets=7) for name in ("system", "microphone")})
        with self.assertRaisesRegex(ValueError, "accepted packets"):
            review(fixture(), "synthetic", hotplug=(excess, fixture(6)))
        del raw["interrupted_waits"]["system"]
        with self.assertRaisesRegex(ValueError, "waits"):
            review(fixture(), "synthetic", hotplug=(raw, fixture(6)))

    def test_dispatch_exit_can_precede_a_queued_delivery(self):
        from worker_clock import attach, take_stop

        line = ("Interrupted dispatch stop: error to stop -5 ns, system dispatch to stop 3 ns, "
                "delivery to stop -2 ns, microphone dispatch to stop 99 ns, delivery to stop 90 ns")
        lines = ["prefix", line]
        raw = dict(prefix(), dispatch_stop=take_stop(lines, None))
        self.assertEqual(lines, ["prefix"])
        pair = review(fixture(), "synthetic", hotplug=(raw, fixture(6)))["recovery"]["hotplug"]
        times = pair["interrupted"]["dispatch_stop"]
        self.assertEqual(times["system"]["dispatch_to_delivery_ns"], 5)
        self.assertEqual(times["system"]["delivery_to_error_ns"], 3)
        self.assertEqual(times["microphone"]["delivery_to_error_ns"], 95)
        self.assertNotIn("dispatch_stop", pair["restarted"])
        self.assertNotIn("delivery_to_error_ns", raw["dispatch_stop"]["system"])
        self.assertIsNone(take_stop(lines, None))
        with self.assertRaisesRegex(ValueError, "dispatch stop"):
            attach({}, line)
        for bad in ([line, line], [line, "extra"], [line.replace("-5 ns", "1 ns")],
                    [line.replace("-2 ns", "4 ns")], [line.replace("99 ns", str(2**64)+" ns")]):
            with self.assertRaisesRegex(ValueError, "dispatch stop"):
                take_stop(bad, None)
        raw["dispatch_stop"]["system"]["delivery_to_stop_ns"] = True
        with self.assertRaisesRegex(ValueError, "dispatch stop"):
            review(fixture(), "unknown", permission=(raw, fixture(6)))

    def test_dispatch_stop_zero_and_optional_lifetime_bound(self):
        from worker_clock import attach, take_stop

        row = ("Interrupted dispatch stop: error to stop 0 ns, system dispatch to stop 0 ns, "
               "delivery to stop 0 ns, microphone dispatch to stop 100 ns, delivery to stop 0 ns")
        data = {}
        attach(data, WorkerClock.line)
        self.assertEqual(take_stop([row], data["worker"])["error_to_stop_ns"], 0)
        data["worker"]["elapsed_ns"] = 99
        with self.assertRaisesRegex(ValueError, "dispatch stop"):
            take_stop([row], data["worker"])

    def test_late_group_coverage_can_change_across_restarts(self):
        from copy import deepcopy

        row = fixture()
        for key in ("system", "microphone"):
            row[key].update(timestamp_gaps=2, runnable_waits=dict(
                packets=100, gap=dict(below=2, reached=0, unavailable=0),
                contiguous=dict(below=97, reached=0, unavailable=0),
                other=dict(below=0, reached=0, unavailable=0)),
                gap_lateness=dict(below=dict(dequeue_only=1, delivery_only=0, both=1, neither=0)),
                dequeue_phases=dict(gaps=2, measured=0, ns=[0, 0, 0], reached=[0, 0, 0]))
        row["system"]["gap_lateness"]["below"]["device"] = "PRIVATE"
        result = review(row, "synthetic", hotplug=(prefix(), fixture(6)))
        self.assertNotIn("PRIVATE", json.dumps(result))
        data = result["baseline"]["tracks"]["system"]["dequeue_phases"]
        self.assertIsNone(data["wait"]["mean_us"])
        self.assertEqual(data["unavailable"], 2)
        self.assertNotIn("dequeue_phases", result["recovery"]["hotplug"]["restarted"]["tracks"]["system"])
        for change in (dict(ns=[1, 0, 0]), dict(reached=[0, 0, True]), dict(measured=3),
                       dict(ns=[]), dict(gaps=1), dict(measured=1, ns=[0, 2**32, 0])):
            bad = deepcopy(row)
            bad["system"]["dequeue_phases"].update(change)
            with self.assertRaises(ValueError):
                review(bad, "synthetic")
        for key in ("gap_lateness", "runnable_waits"):
            bad = deepcopy(row)
            del bad["system"][key], bad["system"]["dequeue_phases"]
            with self.assertRaises(ValueError):
                review(bad, "synthetic")
        row["microphone"]["gap_lateness"]["below"]["both"] = 0
        with self.assertRaises(ValueError):
            review(row, "synthetic")

    def test_restart_change_uses_independent_mix_packet_and_worker_durations(self):
        baseline, restart = fixture(60), fixture(6)
        for row, missing, shared, elapsed, wait, rejected in (
                (baseline, (480, 960), 480, 61, 61_000_000, 1),
                (restart, (96, 48), 0, 8, 24_000_000, 2)):
            row.update(both_missing=shared, worker=dict(elapsed_ns=elapsed*10**9, runtime_ns=0,
                                                       runnable_wait_ns=wait, timeslices=12))
            for name, loss in zip(("system", "microphone"), missing):
                track = row[name]
                dropped = rejected if name == "system" else 0
                packets = track["coverage"]["accepted"]//480+dropped
                track.update(missing=loss, holes=loss, packet_counts=dict(raw=packets, rejected=dropped),
                             packet_sizes=dict(raw_frames=packets*480, minimum=480, maximum=480,
                                               rejected_frames=dropped*480, changes=0))
        restart["system"]["clock"].update(elapsed_ticks=6*RATE-1, mean_ppm=3.47)
        data = review(baseline, "synthetic", permission=(prefix(), restart), hotplug=(prefix(), fixture(7)))
        delta = data["recovery"]["permission"]["restart_change"]
        self.assertEqual(delta["system"]["missing_ms_per_minute"], 10)
        self.assertEqual(delta["microphone"]["missing_ms_per_minute"], -10)
        self.assertEqual(delta["both_missing_ms_per_minute"], -10)
        self.assertEqual(delta["any_missing_ms_per_minute"], 10)
        self.assertEqual(delta["worker_wait_ms_per_second"], 2)
        self.assertEqual(delta["system"]["clock_mean_ppm"], 3.47)
        self.assertAlmostEqual(delta["system"]["rejected_per_1000_packets"], 2000/603-1000/6002)
        self.assertEqual(delta["microphone"]["rejected_per_1000_packets"], 0)
        other = data["recovery"]["hotplug"]["restart_change"]
        self.assertIsNone(other["worker_wait_ms_per_second"])
        self.assertIsNone(other["system"]["rejected_per_1000_packets"])
        restart["worker"]["runnable_wait_ns"] = 0
        data = review(baseline, "unknown", hotplug=(prefix(), restart))
        self.assertIsNone(data["recovery"]["hotplug"]["restart_change"]["worker_wait_ms_per_second"])

    def test_restart_omits_unobserved_clock_and_gap_wait_comparisons(self):
        baseline, restart = fixture(60), fixture(6)
        for row, reached in ((baseline, 1), (restart, 0)):
            for name in ("system", "microphone"):
                packets = row[name]["coverage"]["accepted"]//480
                row[name].update(timestamp_gaps=3, runnable_waits=dict(
                    packets=packets, gap=dict(below=2-reached, reached=reached, unavailable=1),
                    contiguous=dict(below=packets-4, reached=0, unavailable=0),
                    other=dict(below=0, reached=0, unavailable=0)))
                if name == "microphone":
                    row[name]["runnable_waits"]["gap"] = dict(below=0, reached=0, unavailable=3)
        del restart["microphone"]["coverage"]
        restart["microphone"]["clock"] = None
        value = review(baseline, "synthetic", hotplug=(prefix(), restart))["recovery"]["hotplug"]["restart_change"]
        self.assertEqual(value["system"]["gap_wait_reached_percentage_points"], -50)
        self.assertIsNone(value["microphone"]["gap_wait_reached_percentage_points"])
        self.assertIsNone(value["microphone"]["clock_mean_ppm"])
        replay = dict(fixture(6), report_type="offline_clock_replay")
        data = review(baseline, "unknown", permission=(prefix(), replay))
        self.assertIsNone(data["recovery"]["permission"]["restart_change"])

    def test_scheduler_counts_belong_to_one_dual_input_take(self):
        def with_waits(seconds):
            row = fixture(seconds)
            for name, size in (("system", 128), ("microphone", 512)):
                packets = (row[name]["coverage"]["accepted"] + size - 1) // size
                row[name].update(timestamp_gaps=1, runnable_waits=dict(
                    packets=packets, gap=dict(below=0, reached=1, unavailable=0),
                    contiguous=dict(below=packets-3, reached=0, unavailable=1),
                    other=dict(below=0, reached=0, unavailable=0)))
            return row

        baseline, restart = with_waits(3600), with_waits(6)
        result = review(baseline, "synthetic", permission=(prefix(), restart), hotplug=(prefix(), fixture(7)))
        self.assertFalse(result["physical_hour_for_review"])
        self.assertFalse(result["physical_recovery_for_review"])
        for name in ("system", "microphone"):
            initial = result["baseline"]["tracks"][name]["runnable_waits"]
            resumed = result["recovery"]["permission"]["restarted"]["tracks"][name]["runnable_waits"]
            self.assertGreater(initial["packets"], resumed["packets"])
            self.assertEqual(resumed["gap"]["reached_percent"], 100)
            self.assertNotIn("runnable_waits", result["recovery"]["hotplug"]["restarted"]["tracks"][name])

        for name in ("system", "microphone"):
            broken = with_waits(6)
            del broken[name]["runnable_waits"]
            with self.assertRaises(ValueError):
                review(baseline, "synthetic", permission=(prefix(), broken))
        baseline["report_type"] = "offline_clock_replay"
        with self.assertRaises(ValueError):
            review(baseline, "synthetic")


    def test_prefix_ends_on_a_partial_second_and_never_extends_the_hour(self):
        result = review(fixture(3599), "physical", permission=(prefix(), fixture(6)),
                        hotplug=(prefix(), fixture(7)))
        self.assertFalse(result["physical_hour_for_review"])
        self.assertTrue(result["physical_recovery_for_review"])
        item = result["recovery"]["permission"]
        self.assertEqual(item["interrupted"]["mixed_frames"], 48480)
        self.assertEqual(item["interrupted"]["missing"], dict(system=240, microphone=600))
        self.assertEqual(item["restarted"]["any_missing"], 0)
        self.assertEqual(result["recovery"]["hotplug"]["restarted"]["pulses"]["pairs"], 7)

    def test_missing_event_or_offline_restart_keeps_recovery_open(self):
        args = dict(permission=(prefix(), fixture(6)))
        self.assertFalse(review(fixture(), "physical", **args)["physical_recovery_for_review"])
        for reason in ("offline", "no_markers"):
            restart = fixture(5)
            if reason == "offline":
                restart["report_type"] = "offline_clock_replay"
            else:
                del restart["pulses"]
            result = review(fixture(), "physical", hotplug=(prefix(), restart), **args)
            self.assertFalse(result["physical_recovery_for_review"])
            self.assertTrue(result["physical_hour_for_review"])

    def test_unknown_intersection_and_unknown_suffix_remain_unknown(self):
        old = prefix()
        del old["both_missing"], old["ending_frames"]
        for bucket in old["seconds"]:
            del bucket["missing"]["both"]
        result = review(fixture(), "unknown", permission=(old, fixture(6)))
        stopped = result["recovery"]["permission"]["interrupted"]
        self.assertIsNone(stopped["both_missing"])
        self.assertNotIn("only_missing", stopped)
        self.assertNotIn("any_missing", stopped)
        self.assertIsNone(stopped["ending_frames"])

    def test_invalid_partial_second_or_reused_completed_report(self):
        for error in ("complete", "short", "shared", "terminal", "markers", "length", "mixed", "full"):
            original = prefix()
            if error == "complete":
                original = fixture()
            elif error == "short":
                original["seconds"].pop()
            elif error == "shared":
                original["seconds"][1]["missing"]["both"] = 0
            elif error == "terminal":
                original["ending_frames"]["microphone"] += 1
            elif error == "markers":
                original["seconds"][1]["markers"]["system"] = 1
            elif error == "length":
                original["seconds"][0]["frames"] = 1
            elif error == "mixed":
                del original["seconds"][1]["missing"]["both"]
            else:
                original["mixed_frames"] = 6*RATE
            with self.subTest(error=error), self.assertRaises(ValueError):
                review(fixture(), "physical", permission=(original, fixture(6)))

    def test_cli_requires_distinct_files_and_hides_paths(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            for index, data in enumerate((fixture(), prefix(), fixture(6), prefix(), fixture(7))):
                (path/str(index)).write_text(json.dumps(data), encoding="utf-8")
            runner = str(Path(__file__).with_name("audio_device_review.py"))
            cmd = [sys.executable, "-B", runner, "0", "--origin", "physical", "--permission", "1", "2"]
            for args, code in [([], 1), (["--hotplug", "3", "4"], 0), (["--hotplug", "./1", "4"], 2)]:
                run = subprocess.run(cmd+args, cwd=path, text=True, capture_output=True)
                self.assertEqual(run.returncode, code, run.stderr)
                if code != 2:
                    self.assertEqual(json.loads(run.stdout)["physical_recovery_for_review"], code == 0)
                self.assertNotIn(folder, run.stdout+run.stderr)
