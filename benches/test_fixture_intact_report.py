from copy import deepcopy
from unittest import TestCase

from fixture_intact import OFFSETS
from fixture_intact_report import check, summarize
from test_fixture_gap_audit import wide


def sample():
    take = wide()
    take.update(stage="complete", cycles=take.pop("packets"), one_packet=[])
    del take["discontinuity"]
    take["aac_losses"] = []
    for i, start in enumerate((2048, 2048+6*256)):
        take["source_blocks"]["mix"][i].update(start=start, end=start+256)
        for track in take["cycles"].values():
            track["gaps"][i]["start"] = start
            track["mix_returns"][i].update(start=start, end=start+256)
        take["aac_losses"].append(dict(start=start, frames=256, inputs=dict(system=[i], microphone=[i])))
    take["period_workers"].update(xruns=dict(system=3, microphone=3))
    for name, track in take["cycles"].items():
        track["rises"] = []
        for i, gap in enumerate(track["gaps"]):
            # Six cycles between gaps. The two control sets overlap.
            right = 42+i*6
            gap.update(before=right-2, returning=right, shared_frames=256)
            track["rises"].append(dict(first=right-1, last=right, delta=1, gaps=[i]))
            if i == 0:
                track["rises"].append(dict(first=42, last=43, delta=1, gaps=[]))
    for i, gap in enumerate(take["cycles"]["system"]["gaps"]):
        def pair(n):
            return dict(system=n, microphone=n)
        controls = {}
        for key, shift in OFFSETS.items():
            controls[key] = dict(state="continuous", first=pair(int(40+i*6+shift == 42)), second=pair(0),
                                 wait_ns=dict(server=[0, 1], capture=[5, 10]))
        whole = dict(server=dict(wait_ns=[3, 4]), capture=dict(wait_ns=[0, 1]))
        take["one_packet"].append(dict(start=gap["start"], frames=256, matched=True, indices=pair(i),
                                       xruns=pair(1), returning=pair(1), following=pair(1-i),
                                       intact=controls, whole=whole))
    return take


class IntactReport(TestCase):
    def test_one_charge_in_two_windows_counted_once(self):
        data = summarize(sample())
        self.assertEqual(data["unique_xruns"], dict(system=1, microphone=1))
        self.assertEqual(data["matched_frames"], 512)
        self.assertEqual(data["waits"], dict(server=dict(higher=2), capture=dict(lower=2)))
        for key in ("after", "earlier"):
            self.assertEqual(data["controls"][key], dict(continuous=2, first_both=1))

    def test_partial_or_unqualified_controls_keep_denominator(self):
        t = sample()
        row = t["one_packet"][0]["intact"]
        row["before"] = dict(state="timing")
        row["after"]["state"] = "covered"
        result = summarize(t)
        self.assertEqual(result["controls"]["before"], dict(continuous=1, timing=1))
        self.assertEqual(result["waits"]["server"], dict(unknown=1, higher=1))
        self.assertEqual(result["controls"]["after"]["covered"], 1)
        self.assertEqual(summarize(wide()), dict(stage="profile", verified=False))

    def test_reject_inconsistent_ownership_counts_and_missing_intervals(self):
        t = sample()
        for fault in ("delta", "gaps", "first", "lost", "timing", "unknown", "following", "duplicate", "truncated"):
            data = deepcopy(t)
            mic = data["cycles"]["microphone"]
            entry = data["one_packet"][0]
            if fault in ("delta", "gaps", "first"):
                mic["rises"][1][fault] = dict(delta=2, gaps=[0], first=41)[fault]
            elif fault == "lost":
                entry["intact"].pop("after")
            elif fault == "timing":
                entry["intact"]["later"]["wait_ns"]["server"] = [2, 1]
            elif fault == "unknown":
                entry["intact"]["after"]["state"] = "clock"
            elif fault == "following":
                entry["following"]["system"] = 0
            elif fault == "truncated":
                data["one_packet"].pop()
            else:
                data["one_packet"].append(entry)
            with self.subTest(fault), self.assertRaises(ValueError):
                summarize(data)

    def test_detect_clipped_loss_even_at_last_control_frame(self):
        t = sample()
        item = t["one_packet"][0]
        end = item["start"]+4*item["frames"]
        t["cycles"]["microphone"]["mix_returns"].append(dict(start=end-1, end=end))
        with self.assertRaisesRegex(ValueError, "overlaps"):
            check(t, item, dict(system={}, microphone={}))
