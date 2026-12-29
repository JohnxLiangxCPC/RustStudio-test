import unittest

from native_priority import cases, compact, overlap, positions
from pipewire_retry_recording import trial


class NativePriority(unittest.TestCase):
    def test_reverse_order_with_fixed_period_pairs(self):
        for fps in (30, 60):
            rows = cases(fps)
            self.assertEqual([r["number"] for r in rows], list(range(1, 13)))
            self.assertEqual({r["fps"] for r in rows}, {fps})
            pairs = [(r["period"], r["nice"]) for r in rows]
            self.assertEqual(pairs[:6], [(q, n) for q in (512, 256, 128) for n in (0, 5)])
            self.assertEqual(pairs[6:], pairs[:6][::-1])

    def test_failed_process_keeps_only_fixed_labels_and_status(self):
        from native_priority import recorder_error
        log = "secret file stopped delivering, Linux playout crossed the deadline /private/path"
        self.assertEqual(recorder_error(1, log), "recorder exit 1, diagnostics playout,delivery")
        self.assertEqual(recorder_error(-9, "secret"), "recorder exit -9, diagnostics unknown")

    def test_reject_other_modes_before_launch(self):
        args = dict(profile=True, standalone=True, native_priority=(5, 256))
        for change in (dict(relink=True), dict(standalone=False), dict(profile=False),
                       dict(native_priority=(True, 256)), dict(native_priority=(10, 256)),
                       dict(native_priority=(0, 512.0)), dict(native_priority=(0, 480))):
            with self.assertRaisesRegex(ValueError, "priority trial"):
                trial(None, None, 30, dict(worker_nice=0), **dict(args, **change))
        for extra in (dict(worker_nice=19), dict(attempt=1), dict(fixed_quantum=True), dict(aac_edits=True)):
            with self.assertRaisesRegex(ValueError, "priority trial"):
                trial(None, None, 30, dict(dict(worker_nice=0), **extra), **args)

    def test_both_rates_clip_without_lead_and_without_double_counting(self):
        for fps in (30, 60):
            step = 48000 // fps
            start, end = 2 * step, 14 * step
            timing = dict(frames=2*fps, windows=dict(first=2, last=13))
            traces = dict(system=dict(complete=True, spans=[dict(start=start-5, frames=12),
                                                           dict(start=end-1, frames=8)]),
                          microphone=dict(complete=True, spans=[dict(start=start+2, frames=8)]))
            shared = set(range(start+2, start+7))
            result = overlap(traces, shared, timing, fps)
            self.assertEqual(result, dict(first=2, last=13, start=start, end=end,
                                          system=8, microphone=8, both=5, any_missing=11,
                                          before=dict(system=5, microphone=0, both=0, any_missing=5),
                                          after=dict(system=7, microphone=0, both=0, any_missing=7)))
            with self.assertRaisesRegex(ValueError, "incorrect shared"):
                overlap(traces, {p + 1 for p in shared}, timing, fps)
            traces["system"]["complete"] = False
            with self.assertRaisesRegex(ValueError, "incomplete"):
                overlap(traces, shared, timing, fps)

    def test_missing_encoder_wait_is_not_a_zero(self):
        graph = dict(quanta=[128], xruns=1)
        stages = dict(video_ms=3, audio_ms=1, mux_ms=0)
        timing = dict(frames=60, over_budget=0, residence=dict(stages_ms=dict(video=3, audio=1, output=0)),
                      p95_upper_ms={}, windows=dict(peak_ms=40, video_ms=30, audio_ms=9, mux_ms=1),
                      slowest_index=1, slowest_ms=4, **stages,
                      runqueue_wait_ns=dict(peak_window=None))
        row = dict(number=1, fps=30, nice=5, worker_nice=0, period=128, stage="complete",
                   repeats=0, over=0, peak_ms=2, system=5, microphone=4, both=2,
                   standalone=dict(pictures=60, segments=3, windows=200, weak={}, history={0: dict(levels=[])}),
                   native=dict(nice=5, capture={}, cycles={}, dispatch={}, verified_pictures=61, timing=timing, peak_work={}),
                   schedule=dict(worker=[[10, 1, 3, 2]]*3, system=graph, microphone=graph,
                                 extended=dict(profiles=dict(system=graph, microphone=graph))))
        result = compact(row)
        self.assertIsNone(result["encoder_wait_ns"])
        self.assertEqual(result["window_stages_ms"], dict(video=30, audio=9, output=1))
        self.assertEqual(result["slowest"]["stages_ms"], timing["residence"]["stages_ms"])
        with self.assertRaisesRegex(ValueError, "missing residence stages"):
            compact(dict(row, native=dict(row["native"], timing=dict(timing, residence={}))))
        self.assertEqual((result["capture_wait_ns"], result["any_missing"]), (9, 7))
        with self.assertRaisesRegex(ValueError, "driver period"):
            compact(dict(row, period=512))
        row["native"]["verified_pictures"] = 60
        with self.assertRaisesRegex(ValueError, "recording"):
            compact(row)

    def test_position_only_trace_requires_both_complete_intersecting_masks(self):
        text = ("system mix losses: unavailable\nsystem mix ranges: 1 spans\n"
                "system mix range: 100 for 6 frames\n"
                "microphone mix losses: unavailable\nmicrophone mix ranges: 1 spans\n"
                "microphone mix range: 104 for 8 frames\n")
        row = dict(mix_frames=96000, system=6, microphone=8, both=2)
        traces = positions(text, row, {104, 105})
        self.assertEqual(traces["system"]["unknown"], 6)
        self.assertEqual(traces["microphone"]["spans"][0]["status"], "unknown")
        with self.assertRaisesRegex(ValueError, "shared loss positions"):
            positions(text, row, {105, 106})
        with self.assertRaisesRegex(ValueError, "incomplete mixer"):
            positions(text.split("microphone mix ranges")[0], row, {104, 105})

    def test_empty_and_classified_mix_histories_use_the_same_clock(self):
        text = ("system mix losses: unavailable\nsystem mix ranges: 0 spans\n"
                "microphone mix losses: 1 spans\nmicrophone mix loss: 41 for 1 frames, observed\n")
        row = dict(mix_frames=96000, system=0, microphone=1, both=0)
        traces = positions(text, row, set())
        self.assertEqual(traces["system"]["spans"], [])
        self.assertEqual(traces["microphone"]["observed"], 1)
