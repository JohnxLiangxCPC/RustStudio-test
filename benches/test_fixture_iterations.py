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

    def test_complete_only_and_missing_timing(self):
        self.assertEqual(report(wide()), dict(stage="profile", verified=False))
        t = example()
        self.assertEqual(report(t)["states"], dict(unknown=2))
        for track in t["cycles"].values():
            for i, g in enumerate(track["gaps"]):
                g["dispatch"].update(iteration=dict(prior=i+1, returning=i+2, request_ms=10),
                                     poll_ns=dict(before=20, wait=1, after=10))
        self.assertEqual(report(t)["states"], dict(same=2))
        t["cycles"]["system"]["gaps"][1]["dispatch"]["iteration"]["request_ms"] = 2
        with self.assertRaises(ValueError):
            report(t)
