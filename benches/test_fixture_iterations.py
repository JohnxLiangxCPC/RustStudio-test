from unittest import TestCase

from fixture_iterations import attach, pair, report, validate
from test_fixture_callback_report import example
from test_fixture_delivery import sample
from test_fixture_gap_audit import wide


def gap(a=4, b=5):
    g = sample()
    d = g["dispatch"]
    d["poll_ns"]["before"] = 20
    d.update(intervening=b-a-1, iteration=dict(prior=a, returning=b, request_ms=10))
    return g


class PollIdentity(TestCase):
    def test_exact_iteration_and_two_independent_notifications(self):
        x, y = gap(), gap(3)
        row = pair(x, y)
        self.assertFalse(row["same_prior"])
        self.assertEqual(row["state"], "same")
        self.assertEqual(row["limit"], "within")
        self.assertEqual(row["wakes"], ["ordered", "ordered"])
        self.assertEqual(row["inside"], [True, True])
        self.assertEqual(row["wake_to_delivery_ns"], [[345, 355]]*2)
        y["dispatch"]["signals"]["returning"]["wake_ns"] = None
        self.assertEqual(pair(x, y)["wakes"], ["ordered", "no_wake"])
        for wait, expected in ((10000000, "within"), (10000001, "above")):
            for g in (x, y):
                g["dispatch"]["poll_ns"]["wait"] = wait
            self.assertEqual(pair(x, y)["limit"], expected)

    def test_four_signals_use_one_wait_and_the_joint_exit_bracket(self):
        x, y = gap(), gap()
        d = y["dispatch"]
        d["order"]["prior_input_ns"] = -1190
        d["signals"]["preceding"]["exit_minus_signal_ns"] = [1290, 1300]
        row = pair(x, y)["window"]
        self.assertEqual(row, dict(span_ns=1250, runnable_ns=1250, reaches_span=True, short=True,
                                  inside=True, exit_minus_last_ns=[40, 50]))
        x["wait_ns"] -= 1
        with self.assertRaisesRegex(ValueError, "different runnable"):
            pair(x, y)
        y["wait_ns"] -= 1
        self.assertFalse(pair(x, y)["window"]["reaches_span"])
        for g in (x, y):
            g["dispatch"]["poll_ns"]["wait"] = 1295
        self.assertIsNone(pair(x, y)["window"]["inside"])
        d["order"].pop("prior_input_ns")
        d["signals"]["preceding"] = None
        self.assertIsNone(pair(x, y)["window"])
        d["iteration"]["prior"] = 3
        d["intervening"] = 1
        self.assertNotIn("window", pair(x, y))

    def test_overlapping_times_do_not_prove_a_shared_poll(self):
        self.assertEqual(pair(gap(), gap(4, 6)), dict(state="system_first", same_prior=True))
        self.assertEqual(pair(gap(4, 6), gap())["state"], "mic_first")
        x = gap()
        del x["dispatch"]["iteration"]
        self.assertEqual(pair(x, gap()), dict(state="unknown"))
        x = gap()
        x["dispatch"]["poll_ns"] = None
        self.assertEqual(pair(x, gap())["limit"], "unknown")

    def test_measured_spacing_needs_flat_controls_on_both_routes(self):
        x, y = gap(), gap()
        for i, g in enumerate((x, y)):
            g["dispatch"]["spacing"] = dict(before=dict(driver_ns=1400, input_ns=1500),
                                            gap=dict(driver_ns=1250, input_ns=1215),
                                            after=dict(driver_ns=1300, input_ns=1216-i))
        self.assertEqual(pair(x, y)["spacing"], dict(driver_ns=1250, input_ns=[1215, 1215],
                                                    driver_margin_ns=50, input_margin_ns=[1, 0]))
        x["dispatch"]["spacing"]["before"]["input_ns"] = 1100
        self.assertEqual(pair(y, x)["spacing"]["input_margin_ns"], [0, -115])
        y["dispatch"]["spacing"]["before"]["driver_ns"] = 1401
        with self.assertRaisesRegex(ValueError, "different driver spacing"):
            pair(x, y)
        y["dispatch"]["spacing"]["before"]["driver_ns"] = 1400
        y["dispatch"]["spacing"]["gap"]["input_ns"] = 1214
        with self.assertRaisesRegex(ValueError, "adjacent signals"):
            pair(x, y)
        y["dispatch"]["spacing"]["gap"]["input_ns"] = 1215
        y["dispatch"]["spacing"]["after"] = None
        self.assertIsNone(pair(x, y)["spacing"])

    def test_inconsistent_wait_or_clock(self):
        for kind in ("wait", "exit_ns", "scheduled_ns"):
            x = gap()
            d = x["dispatch"]
            if kind == "wait":
                d["poll_ns"]["wait"] += 1
            else:
                d["order"][kind] = [111, 121] if kind == "exit_ns" else 2
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                pair(x, gap())

    def test_legacy_absence_and_indexed_trace(self):
        tracks = dict(system=dict(gaps=[gap(), gap(5, 7)]), microphone=dict(gaps=[]))
        first = tracks["system"]["gaps"][0]["dispatch"]
        del first["iteration"]
        attach("", tracks)
        self.assertNotIn("iteration", first)
        text = ("system gap poll: 0 measured, poll request 10 ms\n"
                "system worker iteration: 0 4 to 5, request 10 ms\n"
                "system gap poll: 1 measured, poll request 10 ms\n"
                "system worker iteration: 1 5 to 7, request 10 ms\n")
        attach(text, tracks)
        self.assertEqual(validate(tracks), 10)
        self.assertEqual(first["iteration"], dict(prior=4, returning=5, request_ms=10))
        for old, new in (("1 5 to 7", "1 4 to 6"), ("4 to 5", "4 to 6"), ("4 to 5", "0 to 1"),
                         ("1 5 to 7", "0 5 to 7"), ("poll request 10", "poll request 20"),
                         ("5 to 7", f"{2**64-3} to {2**64-1}")):
            with self.subTest(new=new), self.assertRaises(ValueError):
                attach(text.replace(old, new), tracks)
        with self.assertRaises(ValueError):
            attach(text+text, tracks)
        attach(text.replace("4 to 5, request 10 ms", "unavailable"), tracks)
        self.assertIsNone(first["iteration"])

    def test_later_prior_callback_excludes_timeouts_and_the_shared_suffix(self):
        x, y = gap(1, 7), gap(4, 7)
        a, b = x["dispatch"], y["dispatch"]
        a.update(counts=dict(with_callback=3, timeouts=2),
                 earlier=dict(callback=dict(count=3, routes=["peer_empty", "peer_pcm", "no_buffer"])))
        b.update(counts=dict(with_callback=1, timeouts=1))
        for left, right, earlier in ((x, y, "system"), (y, x, "microphone")):
            row = pair(left, right)
            self.assertEqual(row["earlier_input"], earlier)
            self.assertEqual(row["prior_callback"], "peer")
        routes = a["earlier"]["callback"]["routes"]
        for label, state in (("peer", "unknown"), ("no_buffer+peer_pcm", "local_skip")):
            routes[1] = label
            self.assertEqual(pair(x, y)["prior_callback"], state)
        routes[1] = "no_buffer"
        with self.assertRaisesRegex(ValueError, "missing from peer"):
            pair(x, y)
        b["counts"] = None
        self.assertEqual(pair(x, y)["prior_callback"], "unknown")
        b["counts"] = dict(with_callback=1)
        for invalid in (0, 1, 5):
            a["counts"]["with_callback"] = invalid
            with self.assertRaisesRegex(ValueError, "impossible callback"):
                pair(x, y)

    def test_exactly_one_intervening_poll_and_summary_reconciliation(self):
        from fixture_iterations import verify_summary

        x, y = gap(2, 4), gap(3, 4)
        x["dispatch"].update(counts=dict(with_callback=1),
                             earlier=dict(callback=dict(count=1, routes=["peer_pcm"])))
        self.assertEqual(pair(y, x)["prior_callback"], "sole_peer")
        counts = dict(both=128, returning_only=256, system_first=256, mic_first=128, unknown=128)
        callbacks = dict(sole_peer=128, unknown=128)
        main = ("Worker polls for shared losses with matching graph timestamps. "
                "Both inputs shared the prior and returning polls for 128 frames. "
                "Only returns shared a poll for 256 frames. Separate returns for 384 frames. "
                "Unknown for 128 frames.\n")
        extra = ("Of the 256 frames with separate prior polls and a shared return, "
                 "128 had a single intervening poll with PCM only on the other input.\n")
        verify_summary(main+extra, counts, callbacks)
        for line in (main, extra, extra+main, main+extra*2, main+extra.replace("128", "256")):
            with self.assertRaisesRegex(ValueError, "worker poll summary"):
                verify_summary(line, counts, callbacks)
        with self.assertRaisesRegex(ValueError, "worker poll summary"):
            verify_summary(main+extra, counts, dict(callbacks, peer=128))

    def test_recorder_counts_distinct_frames_without_profiler_evidence(self):
        from fixture_iterations import recorded_spans

        text = ""
        tracks = {}
        for name in ("system", "microphone"):
            text += f"{name} gap trace: 6 intervals, 0 omitted\n"
            gaps = []
            for i, (a, b) in enumerate(((1, 3), (4, 6), (7, 8), (10, 12), (13, 14), (15, 16))):
                start = i*512 + int(name == "microphone" and i == 5)
                text += f"{name} gap cycles: {start} to {start+256}, missing 128 input frames\n"
                if name == "microphone":
                    a += int(i == 1)
                    b += int(i == 2)-int(i == 3)
                d = dict(intervening=b-a-1, poll_ns=dict(before=1, wait=10**7+i, after=1))
                gaps.append(dict(start=i*512, frames=128, prior_frames=128, shared_frames=128,
                                 driver_step=256, wait_ns=0, dispatch=d))
                entry = f"{a} to {b}, request 10 ms" if i != 4 else "unavailable"
                text += f"{name} gap poll: {i} measured, poll request 10 ms\n"
                text += f"{name} worker iteration: {i} {entry}\n"
            tracks[name] = dict(gaps=gaps)
        row = recorded_spans(text, tracks)
        self.assertEqual(row["frames"], dict(both=128, returning_only=128, system_first=128,
                                              mic_first=128, unknown=128))
        self.assertEqual(row["shared_wait"], dict(within=128, above=128, unknown=0))
        self.assertEqual(row["prior_callbacks"], dict(sole_peer=0, peer=0, local_skip=0, unknown=128))
        tracks["system"]["gaps"][0]["wait_ns"] = 1
        with self.assertRaisesRegex(ValueError, "different runnable"):
            recorded_spans(text, tracks)

    def test_complete_only_and_missing_timing(self):
        self.assertEqual(report(wide()), dict(stage="profile", verified=False))
        t = example()
        self.assertEqual(report(t)["states"], dict(unknown=2))
        for track in t["cycles"].values():
            for i, g in enumerate(track["gaps"]):
                g.setdefault("wait_ns", 0)
                g["dispatch"].update(iteration=dict(prior=i+1, returning=i+2, request_ms=10),
                                     poll_ns=dict(before=20, wait=1, after=10))
        self.assertEqual(report(t)["states"], dict(same=2))
        t["cycles"]["system"]["gaps"][1]["dispatch"]["iteration"]["request_ms"] = 2
        with self.assertRaises(ValueError):
            report(t)
