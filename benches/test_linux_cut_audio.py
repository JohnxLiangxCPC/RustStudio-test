import unittest

from audio_gaps import file_ranges
from linux_cut_audio import counter_groups, recovery_windows, window_map


def cut(*starts, system=0, mic=0, both=0):
    return dict(profile="720p30", captured_frames=42, windows=140, audio_packets_by_file=[47, 21],
                reported_missing_frames=dict(system=system, microphone=mic, both=both),
                weak_bins=[dict(start=i, files=file_ranges([48128, 21504], 1600 + i, 480)) for i in starts])


class WindowMap(unittest.TestCase):
    def test_restart_even_when_strong(self):
        data = window_map(cut(), dict(ranges=[]))
        self.assertEqual(data["restart"], 46528)
        window, = data["windows"]
        self.assertEqual((window["start"], window["from_restart"], window["weak_indices"]),
                         (46080, -448, []))

    def test_distinct_decoders_and_partial_joint_loss(self):
        spans = [dict(start=46000, frames=160, system=dict(gaps=[0])),
                 dict(start=46160, frames=400, system=dict(gaps=[0]), microphone=dict(gaps=[])),
                 dict(start=46560, frames=110, microphone=dict(gaps=[1, 2]))]
        row = cut(46560, 46080, 46080, system=560, mic=510, both=400)
        data = window_map(row, dict(ranges=spans))
        a, b = data["windows"]
        self.assertEqual(a["weak_indices"], [1, 2])
        self.assertEqual(a["missing"], dict(system=480, microphone=400, both=400))
        self.assertEqual(a["parts"], [dict(range_index=0, frames=80), dict(range_index=1, frames=400)])
        self.assertEqual((b["from_restart"], b["weak_indices"]), (32, [0]))
        self.assertEqual(b["missing"], dict(system=0, microphone=110, both=0))
        self.assertEqual(data["ranges"][2]["microphone"]["gaps"], [1, 2])

    def test_weak_without_mix_loss_and_loss_without_weak(self):
        row = cut(0, system=200)
        data = window_map(row, dict(ranges=[dict(start=480, frames=200, system=dict(gaps=[]))]))
        self.assertEqual(data["windows"][0]["parts"], [])
        self.assertEqual(data["ranges"][0]["frames"], 200)

    def test_reject_incomplete_loss_history(self):
        span = dict(start=0, frames=1, system=dict(gaps=[]))
        for spans in (None, [], [span, span], [dict(span, start=67200)], [dict(span, frames=0)]):
            with self.assertRaises(ValueError):
                window_map(cut(system=1), dict(ranges=spans))

    def test_bad_aac_positions(self):
        row = cut(46080)
        row["weak_bins"][0]["files"].pop()
        for bad in (row, cut(1), cut(67200), dict(cut(), windows=141)):
            with self.assertRaises(ValueError):
                window_map(bad, dict(ranges=[]))

    def test_rise_ownership_and_multiple_counts(self):
        events = [dict(end=i, delta=d, gaps=g) for i, d, g in
                  [(1, 1, []), (2, 2, [0]), (3, 1, [0, 1]), (4, 1, [1]), (5, 4, []), (7, 3, None)]]
        trace = dict(xruns=12, counter_timeline=dict(spans=[[1, 3], [2, 4]], changes=events))
        self.assertEqual(counter_groups(trace), dict(inside=4, following=4, elsewhere=1, unresolved=3))
        trace["counter_timeline"]["spans"].append(None)
        self.assertEqual(counter_groups(trace), dict(inside=4, following=0, elsewhere=0, unresolved=8))
        trace["xruns"] = 11
        with self.assertRaises(ValueError):
            counter_groups(trace)

    def test_recovery_stops_at_next_loss_and_restarts_on_local_aac_clock(self):
        import math
        from recording_content import LEAD_IN
        # The first recovery lasts only 479 frames, then an adjacent
        # source change extends the next outage to the AAC restart.
        data = dict(restart=46528, ranges=[dict(start=45500, frames=21),
                    dict(start=46000, frames=28), dict(start=46028, frames=500)])
        samples = [0.0] * (2 * (LEAD_IN + 46528))
        for n in range(67200 - 46528):
            sample = sum(0.1 * math.sin(2 * math.pi * f * n / 48000) for f in (440, 660))
            samples.extend([sample, sample])
        separate = samples.copy()
        separate[(LEAD_IN + 46528) * 2 + 1] = 0.25
        a, b = recovery_windows(cut(), data, dict(independent=separate, continuous=samples))
        self.assertEqual(a["available"], 479)
        self.assertIsNone(a["continuous"]["delay"]["both"])
        self.assertNotIn("peak_difference", a)
        self.assertEqual(b["from_restart"], 0)
        self.assertEqual(b["peak_difference"], [0, 0.25])
        for mode in ("independent", "continuous"):
            self.assertEqual(b[mode]["delay"], dict(system=0, microphone=0, both=0))
            self.assertEqual(b[mode]["files"], [dict(file="00002.mp4", start=0, frames=2400)])


class History(unittest.TestCase):
    def setUp(self):
        from array import array
        self.reference = array("f", [0]) * (68 * 2048)
        self.separate = self.reference[:]
        self.separate[47 * 2048 + 1] = .25
        self.pcm = dict(continuous=self.reference, independent=self.separate)
        self.row = cut()
        audio = dict(restart=46528, ranges=[dict(start=46000, frames=528)])
        audio["recovery"] = recovery_windows(self.row, audio, self.pcm)
        self.row["audio_trace"] = audio
        self.calls = []

    def decode(self, start, end):
        self.calls.append((start, end))
        source = self.separate if start == 47 else self.reference
        pcm = source[start * 2048:end * 2048]
        if 0 < start < 47:
            pcm[0] = .9  # History must not shift the measured window.
            pcm[-1] = .9  # Nor may final padding enter it.
        return pcm

    def test_history_covers_the_identical_recovery_window(self):
        from linux_cut_audio import compare_history
        results = compare_history(self.row, self.pcm, self.decode)
        self.assertEqual(self.calls, [(i, 68) for i in (0, 47, 46, 45, 44)])
        for i, result in enumerate(results):
            self.assertEqual(result["history"], i)
            self.assertEqual(result["cut"]["rest_peak"], 0)
            check, = result["recovery"]
            self.assertEqual(check["end"], 46528)
            self.assertEqual(check["peak"], [0, 0 if i else .25])
            self.assertIsNone(check["delay"]["both"])

    def test_changed_packet_reference_or_independent_decode(self):
        from linux_cut_audio import compare_history
        for key in ("continuous", "independent"):
            changed = self.pcm[key][:]
            changed[102400] = .5
            with self.assertRaisesRegex(ValueError, "disagrees"):
                compare_history(self.row, {**self.pcm, key: changed}, self.decode)

    def test_misaligned_or_wrong_history(self):
        from linux_cut_audio import compare_history

        def wrong(start, end):
            samples = self.decode(start, end)
            if start == 44:
                samples[3 * 2048 + 4000] = .01
            return samples

        with self.assertRaisesRegex(ValueError, "tolerance"):
            compare_history(self.row, self.pcm, wrong)
        self.row["audio_trace"]["restart"] += 1
        with self.assertRaisesRegex(ValueError, "restart"):
            compare_history(self.row, self.pcm, self.decode)


class EditedPresentation(unittest.TestCase):
    def setUp(self):
        self.row = cut()
        self.row["video_frames_by_file"] = [30, 13]
        self.row["edits"] = [dict(frames=48000, leading=0, padding=128),
                             dict(frames=20800, leading=2944, padding=832)]

    def test_weak_bin_moves_to_presented_clock(self):
        self.row["weak_bins"] = [dict(start=46080, files=file_ranges([48000, 20800], 47680, 480))]
        data = window_map(self.row, dict(ranges=[]))
        self.assertEqual(data["restart"], 46400)
        self.assertEqual(data["windows"][0]["from_restart"], -320)
        self.row["weak_bins"][0]["files"] = file_ranges([48128, 21504], 47680, 480)
        with self.assertRaisesRegex(ValueError, "weak window"):
            window_map(self.row, dict(ranges=[]))

    def test_presented_history_includes_the_prior_packet_tail(self):
        from array import array
        from linux_cut_audio import verify_presentation
        actual = array("f", [0.0]) * (68800 * 2)
        actual[48000 * 2] = .25
        actual[-1] = -.5
        raw = array("f", [1.0]) * (2944 * 2) + actual[96000:] + array("f", [1.0]) * 1664

        def decode(first, end):
            self.assertEqual((first, end), (44, 68))
            return raw

        result = verify_presentation(self.row, dict(independent=actual), decode)
        self.assertEqual((result["carried"], result["frames"], result["peak"]), (128, 20800, 0))
        raw[2944 * 2] = 0.0
        with self.assertRaisesRegex(ValueError, "edited AAC differs"):
            verify_presentation(self.row, dict(independent=actual), decode)
        self.row["edits"][1]["leading"] = 3072
        with self.assertRaisesRegex(ValueError, "physical AAC"):
            verify_presentation(self.row, dict(independent=actual), decode)

    def test_recovery_files_use_the_presentation_boundary(self):
        from recording_content import LEAD_IN
        import math
        samples = [0.0] * ((LEAD_IN + 46400) * 2)
        for i in range(20800):
            samples.extend([sum(0.1 * math.sin(math.tau * hz * i / 48000) for hz in (440, 660))] * 2)
        data = dict(restart=46400, ranges=[dict(start=44000, frames=2400)])
        check, = recovery_windows(self.row, data, dict(continuous=samples, independent=samples))
        self.assertEqual(check["independent"]["files"], [dict(file="00002.mp4", start=0, frames=2400)])


class SecondRotation(unittest.TestCase):
    def setUp(self):
        self.row = dict(profile="720p30", captured_frames=63, windows=210, weak_bins=[],
                        video_frames_by_file=[30, 30, 4], audio_packets_by_file=[47, 47, 6],
                        reported_missing_frames=dict(system=600, microphone=600, both=600),
                        edits=[dict(frames=48000, leading=0, padding=128),
                               dict(frames=48000, leading=2944, padding=256),
                               dict(frames=6400, leading=2816, padding=0)])
        self.loss = dict(ranges=[dict(start=94200, frames=600, system={}, microphone={})])

    def test_gap_files_and_both_restart_windows(self):
        for edited, cuts, split in ((True, [46400, 94400], 200), (False, [46528, 94656], 456)):
            if not edited:
                del self.row["edits"]
            result = window_map(self.row, self.loss)
            self.assertEqual(result["restarts"], cuts)
            self.assertEqual(result["restart"], cuts[-1])
            self.assertEqual([w["start"] for w in result["windows"]], [t // 480 * 480 for t in cuts])
            files = result["ranges"][0]["files"]
            self.assertEqual([s["frames"] for s in files], [split, 600 - split])
            self.assertEqual(files[-1], dict(file="00003.mp4", start=0, frames=600 - split))
        self.assertNotIn("files", self.loss["ranges"][0])

    def test_replay_does_not_include_packets_from_the_next_file(self):
        from array import array
        from linux_cut_audio import compare_history, verify_presentation

        source = array("f", [0.]) * 204800
        source[192000] = .25
        calls = []

        def decode(start, end):
            calls.append((start, end))
            return source[2048 * start:2048 * end]

        pcm = dict(independent=source[:], continuous=source)
        for index, carry in ((1, 128), (2, 256)):
            self.assertEqual(verify_presentation(self.row, pcm, decode, index=index)["carried"], carry)
        self.assertEqual(calls, [(44, 94), (91, 100)])
        audio = self.row["audio_trace"] = window_map(self.row, self.loss)
        audio["recovery"] = recovery_windows(self.row, audio, pcm)
        trials = compare_history(self.row, pcm, decode)
        for result in trials:
            self.assertEqual([c["start"] for c in result["cuts"]], [46528, 94656])
            self.assertEqual(result["cut"], result["cuts"][-1])
        pcm["independent"][192000] = 0.
        with self.assertRaisesRegex(ValueError, "edited AAC differs"):
            verify_presentation(self.row, pcm, decode, index=2)
