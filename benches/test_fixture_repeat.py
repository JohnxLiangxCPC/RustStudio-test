import unittest

from fixture_repeat import summarize
from test_fixture_cadence import workload
from test_full_hd_repeat_report import rejected_take


def recording():
    t = workload(30)
    broken = rejected_take()
    t.update(stage="profile", packets=t.pop("cycles"), discontinuity=broken["discontinuity"],
             paired_workers=broken["paired_workers"])
    data = t["discontinuity"]["unaligned"]
    data.update(mix_clock=dict(observed=[1016, 1784], windows=[[1064, 1448]], first_offset_ns=100))
    data["repeat_details"][0].update(offset_ns=1000100, exact=dict(system=None, microphone=None),
                                     partial=dict(system=[0], microphone=[0]))
    data["local"]["mix_frames"]["other"] = 0
    t["capture"]["missing"] = 256
    t["source_blocks"]["runs"] = [[128, 21, 0], [128, 75, 22*128], [128, 104, 98*128]]
    for mix, first in zip(t["source_blocks"]["mix"], [21, 97], strict=True):
        mix.update(before=first*128-1, after=(first+1)*128)
    return t


class RepeatedMix(unittest.TestCase):
    def test_split_at_both_worker_boundary_and_repeated_clock(self):
        result = summarize(recording())
        self.assertFalse(result["continuous_clock"])
        self.assertEqual(result["windows"][0]["waits_ns"], dict(server=[3000000]*2, capture=[2000]*2))
        self.assertEqual(result["xruns"]["outside"]["system"], 1)
        for key, size in (("inside", 64), ("outside", 48), ("unobserved", 144)):
            self.assertEqual(result["mix"][key]["shared"], size)
            self.assertEqual(result["mix"][key]["labelled_shared"], size)

    def test_only_shared_intersection_counts_and_unknown_labels_stay_unknown(self):
        t = recording()
        t["packets"]["microphone"]["mix_returns"][0].update(start=1100, end=1228)
        t["capture"].update(both=156, missing=356)
        t["discontinuity"]["unaligned"]["local"]["mix_frames"]["other"] = 100
        t["paired_workers"]["repeats"][0]["whole"] = None
        w, = summarize(t)["windows"]
        self.assertIsNone(w["waits_ns"])
        self.assertEqual(w["mix"], dict(frames=384, system_only=36, microphone_only=100,
                                         shared=28, labelled_shared=28, labelled_system_only=36))
        t["source_blocks"]["mix"][0].update(before=None, source_skip=None, before_delta=None)
        self.assertEqual(summarize(t)["mix"]["inside"]["labelled_shared"], 0)

    def test_changed_steps_labels_indices_and_late_returns(self):
        for bad in (dict(after=10), dict(before_delta=2), dict(gap=2), dict(packet=0), dict(start=999)):
            t = recording()
            t["source_blocks"]["mix"][0].update(bad)
            with self.assertRaises(ValueError):
                summarize(t)
        t = recording()
        t["fixture_steps"]["system"]["edges"][0]["late_frames"] = 1
        t["rejections"]["system"]["gap_packets"][0]["returning"]["late_frames"] = 1
        self.assertEqual(summarize(t)["mix"]["inside"]["labelled_shared"], 0)

    def test_no_implicit_zero_when_clock_or_mix_evidence_is_invalid(self):
        for change in ("clock", "period", "anchor", "total", "labels"):
            t = recording()
            data = t["discontinuity"]["unaligned"]
            if change == "clock":
                t["stage"] = "complete"
            elif change == "period":
                for s in data["repeat_details"][0]["steps"]:
                    s["duration"] = 256
            elif change == "anchor":
                data["mix_clock"] = None
            elif change == "labels":
                t["source_blocks"]["runs"][1][2] += 1
            else:
                t["capture"]["both"] -= 1
            with self.assertRaises(ValueError):
                summarize(t)
