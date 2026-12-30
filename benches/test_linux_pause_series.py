"""Reject missing returns and unsupported ownership beyond the gap history."""
import unittest

from linux_pause_series import COUNT, bursts, check_trace, decoded
from recording_content import SHORT


class PauseSeries(unittest.TestCase):
    def setUp(self):
        self.spans = [[50+48*i, 69+48*i] for i in range(COUNT)]
        weak = {j for a, b in self.spans for j in range(a, b)}
        self.weak = dict(microphone=dict(left=weak.copy(), right=weak.copy()),
                         system=dict(left=set(), right=set()))
        self.track = dict(gaps=[dict(start=a*SHORT, frames=(b-a)*SHORT) for a, b in self.spans[:64]],
                          omitted_gaps=3, raw_gap_waits=dict(stream_pauses=dict(total=67, retained=64, omitted=3)))
        lines = [f"microphone gap native: {i} packet {i+1} driver 999, available 1 to 2, "
                 "discontinuity false to true, reasons none to empty_sized+pause, empty untraced"
                 for i in range(64)]
        lines.extend(["Microphone capture wait overlap unavailable (incomplete trace).",
                      "Microphone stream paused before the returning packet at 67 of 67 raw timestamp gaps. "
                      "Check input routing and source availability."])
        self.text = "\n".join(lines)

    def test_require_both_channels_and_recovery_after_the_last_return(self):
        def verify():
            return bursts(self.weak, "microphone", 3300)

        self.assertEqual(verify(), self.spans)
        self.weak["system"]["left"].add(sum(self.spans[-1])//2)
        with self.assertRaisesRegex(ValueError, "other input"):
            verify()
        self.weak["system"]["left"] = set(range(self.spans[-1][1], 3300))
        with self.assertRaisesRegex(ValueError, "stable"):
            verify()
        self.weak["system"]["left"].clear()
        self.weak["microphone"]["right"].difference_update(range(*self.spans[-1]))
        with self.assertRaisesRegex(ValueError, "sustained"):
            verify()

    def test_independent_and_continuous_bins_agree_beyond_the_limit(self):
        bins = [dict(decode=mode, source="microphone", side=side, start=i*SHORT)
                for mode in ("continuous", "independent") for side in ("left", "right")
                for a, b in self.spans for i in range(a, b)]
        row = dict(weak_bins=bins, windows=3300, pause_series="microphone")
        self.assertEqual(decoded(row), self.spans)
        bins.pop()
        with self.assertRaisesRegex(ValueError, "different decoded"):
            decoded(row)

    def test_check_retained_markers_and_forbid_estimated_mixer_loss(self):
        def check(text):
            return check_trace(text, self.track, "microphone", self.spans)

        self.assertEqual(check(self.text), list(range(64)))
        for bad in (self.text.replace("67 of 67", "64 of 67"),
                    self.text+"\nMicrophone PipeWire stream pauses marked gaps covering 3 frames",
                    self.text.replace("empty_sized+pause", "empty_sized", 1)):
            with self.assertRaises(ValueError):
                check(bad)
        self.track["gaps"][-1]["start"] += 48000
        with self.assertRaisesRegex(ValueError, "outside retained"):
            check(self.text)

    def test_playback_hint_checks_time_index_and_both_decoded_edges(self):
        from linux_pause_series import last_pause

        text = ("Microphone last pause-marked raw gap 66 starts 48000 frames (1000 ms) "
                "from mix start, width 9600 frames. Verify in playback.")

        def check(s):
            return last_pause(s, "Microphone", self.track, (101, 119), 58000)

        result = check(text)
        self.assertEqual((result["start_error"], result["end_error"]), (-480, 480))
        for bad in ("", text+"\n"+text, text.replace("66", "65"), text.replace("66", "67"),
                    text.replace("1000 ms", "999 ms"), text.replace("9600", "10240"),
                    text.replace("9600", "7200"), text.replace("Microphone", "System audio")):
            with self.assertRaises(ValueError):
                check(bad)

    def test_shared_pause_requires_both_inputs_and_independent_recovery(self):
        def verify():
            return bursts(self.weak, "microphone", 3400, process_pause=True)

        for channel in self.weak.values():
            for samples in channel.values():
                samples.update(range(3260, 3269))
        self.assertEqual(verify(), self.spans + [[3260, 3269]])
        self.weak["system"]["right"].remove(3264)
        with self.assertRaisesRegex(ValueError, "final shared"):
            verify()
        self.weak["system"]["right"].update(range(3260, 3400))
        with self.assertRaisesRegex(ValueError, "stable tones"):
            verify()

    def test_later_gap_uses_raw_index_and_keeps_unknown_wait(self):
        from linux_pause_series import following_gap

        def check(text):
            return following_gap(text, "Microphone", self.track, dict(index=66))

        self.assertIsNone(check(""))
        self.track["omitted_gaps"] = 4
        self.track["raw_gap_waits"]["omitted"] = dict(below=dict(gaps=3, frames=32000),
                                                      reached=dict(gaps=0, frames=0),
                                                      unavailable=dict(gaps=1, frames=4096))
        line = ("Microphone had 1 more raw timestamp gap after the last stream pause marker. "
                "Latest gap 67 spans 4096 frames, dispatch timing unavailable.")
        self.assertEqual(check(line), dict(count=1, index=67, width=4096, elapsed_ns=None, wait_ns=None))
        measured = line.replace("timing unavailable", "95000000 ns, runnable wait 0 ns")
        self.assertEqual(check(measured)["wait_ns"], 0)
        for bad in ("", line+"\n"+line, line.replace("4096", "4097"), line.replace("67", "66"),
                    measured.replace("1 more", "2 more"), line.replace("Microphone", "System audio")):
            with self.assertRaises(ValueError):
                check(bad)

    def test_process_reference_preserves_unknown_counter_delta(self):
        from linux_pause_series import check_process_pause

        text = ("Longest shared gap: 4096 stereo frames from 48000 at 48000 Hz\n"
                "Shared mix trace: 1 intervals, 0 omitted\n"
                "Shared mix gap: 0 starts 48000 for 4096 frames")
        row = dict(pause_series="microphone", captured_frames=60, reported_missing_frames=dict(both=4096),
                   last_pause=dict(start=12800, width=9216), following_gap=dict(width=4096))
        gap = dict(start=48000, frames=4096, xrun_delta=None)
        measured = dict(system=dict(gaps=[gap], omitted_gaps=0))

        def check():
            return check_process_pause(text, row, measured, [100, 108])

        self.assertIsNone(check()["peer_gap"]["xrun_delta"])
        row["following_gap"]["width"] = 9500
        with self.assertRaisesRegex(ValueError, "differs"):
            check()
        measured["system"]["gaps"].append(gap)
        with self.assertRaisesRegex(ValueError, "unique"):
            check()
