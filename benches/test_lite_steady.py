import unittest

from lite_steady import accounting, reports
from worker_trace_pair import NODES


def tick(stamp, sequence, system, microphone):
    return dict(stamp=stamp, sequence=sequence, inputs=dict(zip(NODES, (system, microphone))))


POINTS = [(0, 1, (0, 0, 1)), (20, 22, (1, 0, 4)), (40, 42, (3, 8, 5))]


class SteadyFailure(unittest.TestCase):
    def report(self, raw, error, *, timeout=False):
        import io
        import subprocess
        from unittest.mock import Mock
        from lite_steady import capture_failure

        log = io.StringIO()
        proc = Mock()
        proc.poll.return_value = 101
        if timeout:
            proc.wait.side_effect = subprocess.TimeoutExpired("fixture", 2)
        else:
            proc.wait.side_effect = lambda timeout: log.write(raw)
        if isinstance(error, ValueError):
            log.write(raw)
        result = capture_failure(proc, log, error)
        if isinstance(error, ValueError):
            proc.wait.assert_not_called()
        else:
            proc.wait.assert_called_once_with(timeout=2)
        return result

    def test_server_hold_resumes_only_the_child_even_on_interrupted_sleep(self):
        import signal
        from unittest.mock import Mock, patch
        from lite_steady import server_window, run

        daemon = Mock(pid=123)
        daemon.poll.return_value = None
        with patch("lite_steady_encoder.stopped", return_value=True), \
                patch("lite_steady.time.sleep", side_effect=RuntimeError("abort")):
            with self.assertRaisesRegex(RuntimeError, "abort"):
                server_window(daemon, False)
            daemon.send_signal.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, "abort"):
                server_window(daemon, True)
        self.assertEqual([call.args[0] for call in daemon.send_signal.call_args_list],
                         [signal.SIGSTOP, signal.SIGCONT])
        for value in (True, False, 1):
            with self.assertRaisesRegex(ValueError, "server control"):
                run(None, None, 512, server_hold=value)

    def test_worker_exit_precedes_failure_report(self):
        line = "Lite steady failure encoder-queue frames=77 files=2"
        for error in [ProcessLookupError(), FileNotFoundError(), ValueError()]:
            self.assertEqual(self.report(f"private\n{line}\nsecret", error), line)
        self.assertIsNone(self.report(line, ProcessLookupError(), timeout=True))

    def test_no_untrusted_failure_text(self):
        line = "Lite steady failure unclassified frames=0 files=0"
        for raw in [line+" /private", line+"\n"+line, line.replace("unclassified", "private"),
                    "panicked at /private/something.rs:6:8:"]:
            self.assertIsNone(self.report(raw, ValueError()))
        self.assertEqual(self.report("panicked at apps/desktop/src/main.rs:6:8: private", ValueError()),
                         "steady capture failed in main.rs at 6:8")


class Steady(unittest.TestCase):
    def test_copied_retrieval_needs_two_consistent_groups_even_without_tracing(self):
        from functools import partial
        from lite_steady import late_intervals

        late_retrieval = partial(late_intervals, stage="dequeue")

        raw = "system dequeue: 12 late intervals, 4 with timestamp gaps, max excess 9012 us\n"
        copy = ("Lite copied Late packet retrieval  ·  System audio  ·  4 of 5 intervals with a timestamp gap, "
                "8 of 24 without (over 2 ms late)\n")
        self.assertEqual(late_retrieval(raw+copy, "system", 30, 5), dict(gap=[4, 5], other=[8, 24]))
        delivery = raw.replace("dequeue", "delivery").replace("12 late", "7 late")
        delivered = copy.replace("packet retrieval", "mixer delivery").replace("8 of", "3 of")
        self.assertEqual(late_intervals(raw+copy+delivery+delivered, "system", 30, 5, "delivery"),
                         dict(gap=[4, 5], other=[3, 24]))
        for bad in ("", delivered+delivered, delivered.replace("3 of", "8 of")):
            with self.assertRaises(ValueError):
                late_intervals(raw+copy+delivery+bad, "system", 30, 5, "delivery")
        for bad in ("", copy+copy, copy.replace("System audio", "Microphone"),
                    copy.replace("8 of 24", "8 of 25"), copy.replace("4 of 5", "4 of 4")):
            with self.assertRaises(ValueError):
                late_retrieval(raw+bad, "system", 30, 5)
        for packets, gaps in [(30, 3), (13, 5), (0, 0)]:
            with self.assertRaises(ValueError):
                late_retrieval(raw, "system", packets, gaps)
        self.assertEqual(late_retrieval(raw.replace("4 with", "0 with"), "system", 30, 0)["other"], [12, 29])
        self.assertEqual(late_retrieval(raw.replace("4 with", "12 with"), "system", 30, 29)["other"], [0, 0])


    def test_wait_comparison_excludes_unknown_pairs_and_unaffected_inputs(self):
        from lite_steady import verify_runnable_comparison

        def group(short, long, unknown):
            return dict(runnable=dict(below=short, reached=long, unavailable=unknown))

        pairs = dict(gap=group(1, 2, 64), contiguous=group(99, 1, 1), other=group(0, 1, 0))
        returns = {key: dict(ready_pairs=pairs) for key in ("system", "microphone")}
        inputs = dict(system=dict(missing=0), microphone=dict(missing=128))
        line = ("Microphone runnable wait reached the prior packet duration at 2 of 3 measured raw gaps and "
                "1 of 100 measured contiguous pairs. Unmeasured gaps 64, contiguous pairs 1.")
        verify_runnable_comparison(line, inputs, returns)
        for bad in ("", line.replace("of 3", "of 67"), line.replace("Microphone", "System audio"),
                    line.replace("of 100", "of 101"), line + "\n" + line):
            with self.assertRaises(ValueError):
                verify_runnable_comparison(bad, inputs, returns)
        for kind in ("contiguous", "gap"):
            original = pairs[kind]
            pairs[kind] = group(0, 0, 1)
            verify_runnable_comparison("", inputs, returns)
            pairs[kind] = original


    def test_only_shared_encoder_trials_in_mirrored_order(self):
        from lite_steady import pressure_case, run
        from worker_trace_pair import placement
        cases = [pressure_case(i) for i in range(3, 7)]
        self.assertEqual([r["worker_nice"] for r in cases], [0, 19, 19, 0])
        self.assertEqual([placement({5, 6}, r["mode"], r["attempt"]) for r in cases],
                         [(5, 5), (5, 5), (6, 6), (6, 6)])
        for attempt in (1, 2, 3.0, 7, 8):
            with self.assertRaises(ValueError):
                pressure_case(attempt)
        for period, trace, replay in [(128, True, False), (512, False, False), (512, True, True)]:
            with self.assertRaises(ValueError):
                run(None, None, period, pressure=4, trace=trace, restart=replay)

    def test_keep_repeated_clock_and_partition_crossing_and_skipped_edges(self):
        rows = [tick(1, 1, 0, 1), tick(1, 2, 1, 2), tick(20, 3, 1, 3),
                tick(22, 4, 2, 3), tick(32, 6, 5, 4)]
        info = accounting(rows, POINTS)
        self.assertEqual(info["xruns"], dict(within=[1, 1], across=[1, 1], skipped=[3, 1]))
        self.assertEqual((info["repeated"], info["breaks"]), (1, 1))
        self.assertEqual(info["worker"]["both_windows"], 1)
        self.assertEqual(info["worker"]["peak_rise_wait_ns"], 0)
        self.assertEqual(info["worker"]["peak_wait_ns"], 8)

    def test_missing_wait_and_reversed_observations(self):
        first = tick(3, 5, 1, 1)
        row = accounting([first, tick(7, 6, 1, 1)], POINTS)
        self.assertIsNone(row["worker"]["peak_rise_wait_ns"])
        for last in (tick(4, 5, 1, 1), tick(2, 6, 1, 1), tick(5, 6, 0, 1)):
            with self.assertRaises(ValueError):
                accounting([first, last], POINTS)

    def test_saved_report_validates_clock_gaps_and_missing_classes_independently(self):
        text = ""
        for key, label in [("system", "System audio"), ("microphone", "Microphone")]:
            text += f"""Lite copied Input timestamp gaps  ·  {label}  ·  1 before mixing, widest 128 frames  ·  0 matched
Lite {key} missing 64 frames
Lite {key} longest 64 frames from 1024
{key} input: 25 packets, forward gaps 1, widest 128 frames, overlaps 0, repeated timestamps 0, backwards 0
{key} missing frames: expired 0, holes 32, underrun 32
Lite saved clock Clock estimate  ·  {label}  ·  +0.00 ppm  ·  2900 of 3200 accepted input frames measured (200 interrupted, 100 pending)
{key} clock coverage: 3200 accepted frames, 2900 measured, 200 interrupted, 100 pending
"""
        row = reports(text, traced=False)
        self.assertEqual(row["system"]["missing"], 64)
        for bad in ("holes 32", "2900 measured", "widest 128", "forward gaps 1"):
            with self.assertRaises(ValueError):
                reports(text.replace(bad, bad.replace(" ", " 1", 1), 1), traced=False)

    def test_copied_gap_runs_cover_outside_packets_and_allow_only_bounded_omissions(self):
        from lite_steady import gap_runs
        text = "Lite copied Input timestamp gaps  ·  Microphone  ·  5 before mixing  ·  Gap runs 2, longest 3 in a row"
        trace = dict(omitted=0, rows=[dict(packet_index=i) for i in (1, 2, 4, 5, 6)])
        self.assertEqual(gap_runs(text, "microphone", 5, trace), [2, 3])
        self.assertEqual(gap_runs(text, "microphone", 5, None), [2, 3])
        trace["omitted"] = 1
        trace["rows"].pop()
        self.assertEqual(gap_runs(text, "microphone", 5, trace), [2, 3])
        for bad in ("Gap runs 2, longest 4", "Gap runs 4, longest 2", "Gap runs 1, longest 5", "unknown"):
            with self.assertRaises(ValueError):
                gap_runs(text.replace("Gap runs 2, longest 3", bad), "microphone", 5, trace)
        with self.assertRaises(ValueError):
            gap_runs(text, "microphone", 1, None)

    def test_distinct_driver_sequences_share_only_worker_windows(self):
        a = [dict(stamp=t, sequence=i, inputs={NODES[0]: x})
             for t, i, x in ((2, 8, 0), (10, 9, 2), (24, 10, 4), (29, 12, 5))]
        b = [dict(stamp=t, sequence=i, inputs={NODES[1]: x})
             for t, i, x in ((4, 2, 1), (4, 3, 2), (19, 4, 4), (23, 5, 4), (25, 6, 5))]
        data = accounting(dict(system=a, microphone=b), POINTS)
        self.assertEqual(data["observations"], [4, 5])
        self.assertEqual(data["repeated"], [0, 1])
        self.assertEqual(data["breaks"], [1, 0])
        self.assertEqual(data["xruns"], dict(within=[2, 4], across=[2, 0], skipped=[1, 0]))
        self.assertEqual(data["worker"]["both_windows"], 1)
        self.assertEqual(data["worker"]["rise_windows"], 2)
        self.assertEqual(data["worker"]["wait_ns"], 8)
        with self.assertRaises(ValueError):
            accounting(dict(system=a, microphone=b[:1]), POINTS)
