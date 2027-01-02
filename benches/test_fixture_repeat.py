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

    def test_private_pause_requires_independent_packet_offsets_on_both_routes(self):
        from fixture_repeat import pause_coverage
        t = recording()
        t.update(extra_encoder=False, extra_encoder_fps=None)
        t["audio_server_pause"] = dict(mix_interval=[1064, 1448], requested_ms=8,
                                       observed_ns=8000000, confirmed_ticks=384, packet_offsets={})
        for name in ("system", "microphone"):
            for g in t["packets"][name]["gaps"]:
                g.update(driver_minus_raw_start=0, driver_minus_raw_end=0)
            t["audio_server_pause"]["packet_offsets"][name] = [[-192, -320], [9408, 9280]]
        data = pause_coverage(t)
        self.assertEqual(data["during"]["labelled_shared"], 64)
        self.assertEqual(data["remaining"]["shared"], 192)
        self.assertEqual(data["anchors"], 4)
        row, = data["system_losses"]
        self.assertEqual(row.pop("return_blocks"), dict(first="labelled", zero=0, unknown=0,
                                                        first_label_after_packets=0))
        self.assertEqual(row, dict(offset=-64, overlap=64, frames=128, mix_skip=128, raw_frames=128,
                                   raw_offset=0, raw_skip=128, before_delta=0, after_delta=0,
                                   accepted=True, late_frames=0, matched=True))
        # A continuous source across a missing packet does not confirm a source skip.
        t["source_blocks"]["runs"][1][2] -= 128
        t["source_blocks"]["mix"][0].update(after=21*128, source_skip=0)
        t["fixture_steps"]["system"]["edges"][0]["source_skip"] = 0
        t["source_blocks"]["mix"][1].update(before=96*128-1, source_skip=256)
        t["fixture_steps"]["system"]["edges"][1]["source_skip"] = 256
        row, = pause_coverage(t)["system_losses"]
        self.assertEqual((row["matched"], row["raw_skip"], row["mix_skip"]), (False, 0, 0))
        t["source_blocks"]["mix"][0].update(before=None, before_delta=None, source_skip=None)
        row, = pause_coverage(t)["system_losses"]
        self.assertIsNone(row["mix_skip"])
        self.assertEqual(row["raw_skip"], 0)
        t["audio_server_pause"]["packet_offsets"]["microphone"][1][0] += 1
        with self.assertRaisesRegex(ValueError, "packet clock"):
            pause_coverage(t)
        t["audio_server_pause"]["observed_ns"] -= 1
        with self.assertRaisesRegex(ValueError, "stop interval"):
            pause_coverage(t)

    def test_distinguish_zero_from_unknown_before_next_raw_label(self):
        from fixture_repeat import returning_blocks, source_evidence
        for state, other in (("unknown", "zero"), ("zero", "unknown")):
            take = recording()
            take["source_blocks"]["runs"][1:2] = [[128, 1, state], [128, 2, other], [128, 72, 25*128]]
            take["source_blocks"]["mix"][0].update(after=None, after_delta=None, source_skip=None)
            take["fixture_steps"]["system"]["edges"][0]["source_skip"] = None
            row = source_evidence(take, take["packets"]["system"])[1000]
            self.assertFalse(row["matched"])
            self.assertIsNone(row["raw_skip"])
            self.assertEqual(row["return_blocks"], {"first": state, state: 1, other: 2, "first_label_after_packets": 3})
        self.assertIsNone(returning_blocks([128, "zero"], 1)["first_label_after_packets"])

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
