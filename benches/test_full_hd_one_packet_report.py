"""Compare recorder wait thresholds, exact cycle counters and external scheduler evidence."""
from unittest import TestCase

from full_hd_one_packet_report import summarize


def trial():
    names = ("system", "microphone")
    values = dict.fromkeys(names, 1)
    indices = dict.fromkeys(names, 0)
    loss = dict(start=500, frames=128, inputs={n: [0] for n in names})
    row = dict(start=500, frames=128, indices=indices, matched=True, xruns=values, returning=values,
               following=values.copy(), before=None, after=None, whole=None,
               change={w: dict.fromkeys(("wait_ns", "cpu_ns", "slices"), "unknown") for w in ("server", "capture")})
    gap = dict(start=500, frames=128, shared_frames=128, prior_frames=128, xrun_delta=1,
               return_window=dict(returning=dict(delta=1), following=dict(delta=1)))
    tracks = {n: dict(gaps=[dict(gap, wait_ns=2_666_666+i, dispatch=dict(waited_period=bool(i)))])
              for i, n in enumerate(names)}
    return dict(stage="complete", player_frames=128, cycles=tracks, aac_losses=[loss],
                capture=dict(both=128), one_packet=[row])


class PacketSummary(TestCase):
    def test_fractional_wait_partial_and_unmatched(self):
        t = trial()
        result = summarize(t)
        self.assertEqual(result["groups"], [dict(recorder="one", xruns="two_rises", frames=128,
                                                  server="unknown", capture="unknown")])
        t["one_packet"][0]["matched"] = False
        self.assertEqual(summarize(t)["unmatched"], 128)
        self.assertEqual(summarize(t)["groups"], [])
        del t["aac_losses"][0]["inputs"]["system"]
        with self.assertRaises(ValueError):
            summarize(t)

    def test_local_clock_checks_preserve_failure_and_unknowns(self):
        t = trial()
        t["stage"] = "profile"
        t["packets"] = t.pop("cycles")
        t["one_packet"][0]["following"] = None
        windows = {n: [dict(gap_delta=1, returning=1, following=1)] for n in t["packets"]}
        t["discontinuity"] = dict(unaligned=dict(local=dict(windows=windows)))
        self.assertFalse(summarize(t)["continuous_clock"])
        self.assertEqual(summarize(t)["groups"][0]["xruns"], "unknown")
        windows["system"][0]["returning"] = 0
        with self.assertRaisesRegex(ValueError, "counter"):
            summarize(t)

    def test_reject_inconsistent_reports(self):
        for case in ("edge", "order", "threshold", "scheduler", "mix", "summary"):
            t = trial()
            entry = t["one_packet"][0]
            if case == "edge":
                entry["following"]["microphone"] = 0
            elif case == "order":
                entry["start"] += 1
            elif case == "threshold":
                t["cycles"]["system"]["gaps"][0]["wait_ns"] += 1
            elif case == "scheduler":
                entry["change"]["server"]["wait_ns"] = "higher"
            elif case == "mix":
                t["capture"]["both"] -= 1
            else:
                t["shared_packet_lines"] = []
            with self.subTest(case=case), self.assertRaises(ValueError):
                summarize(t)
