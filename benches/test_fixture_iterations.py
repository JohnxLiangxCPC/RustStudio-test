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
