from unittest import TestCase

from fixture_gap_audit import audit, wait_band
from numbered_route import ROLES
from test_fixture_native import sample


def example():
    t = sample()
    windows = {}
    t["rejoin"] = dict(workers=dict(status="observed", gap_windows=windows))
    for name in ("system", "microphone"):
        rows = windows[name] = []
        for edge in t["fixture_steps"][name]["edges"]:
            edge["cycle"] = 256
            rows.append(dict(packet=edge["packet"], step=256, paired="short_long",
                             wait_bounds_ns=dict(server=[0, 12], capture=[3000000, 5000000]),
                             xruns={n: dict(minimum=1, maximum=1, observations=[1, 1]) for n in ROLES}))
    return t


class Audit(TestCase):
    def test_qualified_source_and_unknown_counter_changes(self):
        t = example()
        w = t["rejoin"]["workers"]["gap_windows"]
        for row in w["system"][0]["xruns"].values():
            row.update(minimum=0, observations=[2, 1])
        w["microphone"][1].update(xruns=dict.fromkeys(ROLES), paired=None)
        del w["microphone"][1]["wait_bounds_ns"]
        result = audit(t)
        self.assertEqual(result["stage"], "profile")
        self.assertEqual(result["system"]["groups"], [["short_long", "ambiguous", True, 128],
                                                      ["short_long", "rise", True, 128]])
        self.assertEqual(result["microphone"]["groups"][1], ["unobserved", "unobserved", False, 128])
        self.assertEqual(result["system"]["unmatched_frames"], 0)

    def test_clipped_mixer_loss_stays_unmatched(self):
        t = example()
        t["packets"]["microphone"]["mix_returns"][0]["start"] += 3
        t["capture"].update(microphone=253, both=253)
        result = audit(t)
        self.assertEqual(result["microphone"]["unmatched_frames"], 125)
        self.assertEqual(result["microphone"]["groups"], [["short_long", "rise", False, 128]])

    def test_adjacent_rejection_is_not_counted_as_the_loss(self):
        t = example()
        t["fixture_steps"]["microphone"]["edges"].insert(1, dict(packet=22, cycle=0, offset=-128))
        trace = t["rejections"]["microphone"]
        trace["rows"] = [dict(packet=22, frames=128, start=1128, start_step=0, cycle_step=0,
                              mix_overlap=0, neighbors=[dict(gap=0, role="following")])]
        trace["gap_packets"][0]["following"].update(accepted=False, late_frames=None, rejection="matched")
        t["input_sizes"]["microphone"]["rejected_frames"] = 128
        data = audit(t)["microphone"]
        row, = data["neighbors"]
        self.assertEqual(row["refusals"], [[22, "following", 0]])
        self.assertEqual(data["groups"], [["short_long", "rise", False, 256]])

    def test_conflicts_or_forced_events_do_not_pass(self):
        for field in ("step", "packet", "paired", "counter", "identity", "forced", "truncated"):
            t = example()
            rows = t["rejoin"]["workers"]["gap_windows"]["system"]
            if field == "counter":
                rows[0]["xruns"]["system"].update(minimum=0, maximum=0)
            elif field == "identity":
                rows[0]["xruns"]["source"]["observations"] = [1, 2]
            elif field == "forced":
                t["audio_server_pause"] = {}
            elif field == "truncated":
                rows.pop()
            else:
                rows[0][field] = 1
            with self.subTest(field), self.assertRaises(ValueError):
                audit(t)

    def test_fractional_period_and_sparse_samples(self):
        self.assertEqual(wait_band([None, 2666666]), "short")
        self.assertEqual(wait_band([2666667, None]), "long")
        self.assertEqual(wait_band([2666666, 2666667]), "unknown")
        for bad in ([0, -1], [10, 0], [False, 10]):
            with self.assertRaises(ValueError):
                wait_band(bad)
