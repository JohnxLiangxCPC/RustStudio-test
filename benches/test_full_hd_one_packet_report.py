"""Compare recorder wait thresholds, exact cycle counters and external scheduler evidence."""
from copy import deepcopy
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
    tracks = {n: dict(gaps=[dict(deepcopy(gap), wait_ns=2_666_666+i, dispatch=dict(waited_period=bool(i)))])
              for i, n in enumerate(names)}
    return dict(stage="complete", player_frames=128, cycles=tracks, aac_losses=[loss],
                capture=dict(both=128), one_packet=[row])


def split_edges():
    t = trial()
    entry = t["one_packet"][0]
    entry["following"]["microphone"] = 0
    entry["xruns"] = dict(system=1, microphone=2)
    entry["returning"] = entry["xruns"].copy()
    for name, track in t["cycles"].items():
        gap = track["gaps"][0]
        gap.update(aligned=True, before=40, returning=42, xrun_delta=entry["xruns"][name])
        track["losses"] = [dict(start=500, frames=128, cycle=41, gap=0, status="visible")]
        track["rises"] = []
        for cycle, key in enumerate(("returning", "following"), 42):
            delta = entry[key][name]
            gap["return_window"][key] = dict(delta=delta, in_worker=cycle == 42)
            if delta:
                track["rises"].append(dict(first=cycle-1, last=cycle, delta=delta,
                                           gaps=[0] if cycle == 42 else []))
    return t


class PacketSummary(TestCase):
    def test_same_skipped_packet_with_different_counter_edges(self):
        t = split_edges()
        expected = dict(start=500, frames=128, cycle=41, system=[0, 1, 1], microphone=[0, 2, 0],
                        returning="inside", following="outside")
        result = summarize(t)
        self.assertEqual(result["packet_edges"], [expected])
        self.assertEqual(result["unverified_frames"], 0)
        t["one_packet"][0]["matched"] = False
        self.assertEqual(summarize(t)["packet_edges"], [expected])
        t["cycles"]["system"]["gaps"][0]["return_window"]["following"] = None
        result = summarize(t)
        self.assertEqual((result["packet_edges"], result["unverified_frames"]), ([], 128))

    def test_prior_counter_is_part_of_the_whole_gap(self):
        t = split_edges()
        track = t["cycles"]["microphone"]
        track["gaps"][0]["xrun_delta"] = 3
        track["rises"].insert(0, dict(first=40, last=41, delta=1, gaps=[0]))
        t["one_packet"][0]["xruns"] = dict(system=1, microphone=3)
        self.assertEqual(summarize(t)["packet_edges"][0]["microphone"], [1, 2, 0])

    def test_reject_wrong_packet_owner_or_ambiguous_increment(self):
        for change in (dict(first=40), dict(last=43), dict(delta=1), dict(gaps=[])):
            t = split_edges()
            t["cycles"]["microphone"]["rises"][0].update(change)
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "timeline"):
                summarize(t)
        for change in (dict(cycle=42), dict(start=501), dict(frames=127), dict(gap=1)):
            t = split_edges()
            t["cycles"]["system"]["losses"][0].update(change)
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "identity"):
                summarize(t)
        t = split_edges()
        t["aac_losses"] *= 2
        t["one_packet"] *= 2
        with self.assertRaisesRegex(ValueError, "duplicate"):
            summarize(t)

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

    def test_driver_groups_use_two_control_bounds_and_preserve_unknowns(self):
        t = trial()
        row = t["one_packet"][0]
        t["preceding"] = dict(system=[dict(wait_ns=2_666_666, offset=0, frames=128, cycle=128, driver=128)])
        gap = t["cycles"]["system"]["gaps"][0]
        gap["dispatch"]["spacing"] = dict(gap=dict(input_ns=1_333_333))
        self.assertNotIn("driver_groups", summarize(t))

        def signal(offset, lo, hi):
            return dict(offset_ns=offset, through_signal=dict(wait_ns=[lo, hi]),
                        until_next_tick=dict(wait_ns=[None, 5]))

        row["driver"] = dict(gap=signal(30, 6, 8), before=signal(2, 0, 5), after=signal(3, 2, 4))
        self.assertEqual(summarize(t)["driver_groups"], [
            dict(waits="neither", spacing="short", signal="later", through_signal="higher",
                 until_next_tick="unknown", events=1)])
        gap["dispatch"]["spacing"]["gap"]["input_ns"] += 1
        t["preceding"]["system"][0]["wait_ns"] += 1
        row["driver"]["after"] = signal(30, 0, 6)
        self.assertEqual(summarize(t)["driver_groups"], [
            dict(waits="prior", spacing="ordinary", signal="not_later", through_signal="not_proven",
                 until_next_tick="unknown", events=1)])
        t["preceding"]["system"][0]["offset"] = 1
        self.assertEqual(summarize(t)["driver_groups"][0]["waits"], "unknown")
        t["preceding"]["system"][0] = None
        row["driver"]["before"] = None
        del gap["dispatch"]["spacing"]
        self.assertEqual(summarize(t)["driver_groups"], [
            dict(waits="unknown", spacing="unknown", signal="unknown", through_signal="unknown",
                 until_next_tick="unknown", events=1)])
        for lo, hi in ((-1, 2), (2, 1), (None, -1)):
            row["driver"]["gap"] = signal(5, lo, hi)
            with self.subTest(lo=lo, hi=hi), self.assertRaisesRegex(ValueError, "server wait"):
                summarize(t)

    def test_unmatched_return_windows_stay_separate_from_paired_counts(self):
        t = trial()
        self.assertNotIn("unmatched_windows", summarize(t))
        t["one_packet"][0]["matched"] = False
        left, right = [track["gaps"][0] for track in t["cycles"].values()]
        for gap in (left, right):
            gap["returning"] = 557
            gap["return_window"]["returning"]["in_worker"] = True
            gap["return_window"]["following"]["in_worker"] = False
        row = summarize(t)
        self.assertEqual(row["unmatched_windows"], [
            dict(start=500, frames=128, returning="inside", following="outside")])
        self.assertEqual((row["matched"], row["unmatched"], row["groups"]), (0, 128, []))
        for gap in (left, right):
            gap["return_window"]["returning"]["in_worker"] = False
        self.assertEqual(summarize(t)["unmatched_windows"][0]["returning"], "outside")
        right["return_window"]["following"] = None
        self.assertEqual(summarize(t)["unmatched_windows"][0]["following"], "unknown")
        right["returning"] += 1
        self.assertEqual(summarize(t)["unmatched_windows"][0]["returning"], "unknown")
        right["returning"] -= 1
        for bad in (True, 0):
            right["return_window"]["returning"]["in_worker"] = bad
            with self.assertRaisesRegex(ValueError, "worker coverage"):
                summarize(t)
        t["stage"] = "profile"
        t["discontinuity"] = {}
        t["packets"] = t.pop("cycles")
        self.assertEqual(summarize(t)["unmatched_windows"][0]["returning"], "unknown")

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
