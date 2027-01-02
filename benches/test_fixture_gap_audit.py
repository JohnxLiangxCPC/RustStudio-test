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


def wide():
    t = example()
    w = t.pop("rejoin")["workers"]
    t.pop("labelled_switch")
    t.update(locks=[], quantum=None, temporary_player=None, player_frames=256, numbered_period=256,
             period_workers=w, player_request="256/48000")
    w.update(period=256, span_ns=56_000_000_000)
    t["capture"].update(system=512, microphone=512, both=512, missing=512)
    t["source_blocks"]["runs"] = [[256, 42, 0], [256, 150, 22*256], [256, 208, 98*256]]
    for mix, first in zip(t["source_blocks"]["mix"], (21, 97), strict=True):
        mix.update(before=first*256-1, after=(first+1)*256, end=mix["start"]+256, source_skip=256)
    for name in ("system", "microphone"):
        t["input_sizes"][name].update(raw=51200, min_frames=256, max_frames=256)
        track = t["packets"][name]
        for loss in track["mix_returns"]:
            loss["end"] = loss["start"]+256
        for gap in track["gaps"]:
            gap.update(frames=256, prior_frames=256, driver_step=512)
        track["gaps"][0]["empty_span"].update(frames=256, overlap=256)
        for edge in t["fixture_steps"][name]["edges"]:
            edge.update(prior=256, width=256, offset=256, driver=512, cycle=512, source_skip=256)
        for row in w["gap_windows"][name]:
            row.update(step=512, paired="short_short")
    return t


class Audit(TestCase):
    def test_separate_graph_step_and_delay_in_repeats(self):
        from fixture_gap_audit import repeat_timing
        for n in (128, 256):
            edge = dict(prior=n, width=n, cycle=n, driver=n, cycle_extra=0, queue=0, buffer=0)
            left = dict(edge, packet=20, offset=n, delay=n, gap=0, xrun_delta=0)
            right = dict(edge, packet=21, offset=-n, delay=-n)
            pair = dict(packet=21, gap=0)
            snapshot = dict(packet=21, frames=n, intact=True)
            span = dict(packet=20, step=n, paired="short_unknown",
                        wait_bounds_ns=dict(server=[0, 10], capture=[0, None]),
                        xruns={k: dict(minimum=0, maximum=0, observations=[1, 1]) for k in ROLES})

            def report():
                row, = repeat_timing([left, right], [pair], dict(rows=[snapshot], omitted=0),
                                     [span], "system", n)
                return row

            self.assertEqual(report(), dict(packet=21, driver=[n, n], terms=dict(delay=[n, -n]),
                                            gap_wait="short_unknown", gap_xrun="flat", intact=True))
            left.update(cycle=2*n, cycle_extra=n, delay=0, driver=2*n)
            right.update(cycle=0, cycle_extra=-n, delay=0, driver=0)
            span["step"] = 2*n
            self.assertEqual(report()["terms"], dict(cycle_extra=[n, -n]))
            right.update(queue=-64, delay=64)
            self.assertEqual(report()["terms"], dict(cycle_extra=[n, -n], queue=[0, -64], delay=[0, 64]))
            for target, key in ((right, "queue"), (left, "offset"), (snapshot, "packet"), (span, "packet")):
                target[key] += 1
                with self.assertRaises(ValueError):
                    report()
                target[key] -= 1

    def test_wider_period_uses_two_blocks_and_one_wait_threshold(self):
        t = wide()
        report = audit(t)
        self.assertEqual(report["system"]["groups"], [["short_short", "rise", True, 512]])
        self.assertEqual(report["mix"]["labelled_shared"], 512)
        self.assertEqual(wait_band([5333333, 5333334], 256), "unknown")
        self.assertEqual(wait_band([5333334, None], 256), "long")
        self.assertEqual(wait_band([None, 5333333], 256), "short")
        t["period_workers"]["gap_windows"]["system"][0]["paired"] = "short_long"
        with self.assertRaisesRegex(ValueError, "worker interval"):
            audit(t)

    def test_half_zero_return_is_not_a_verified_jump(self):
        from fixture_native import inspect
        t = wide()
        t["source_blocks"]["runs"][1:2] = [[256, 1, "zero"], [256, 149, 22*256+128]]
        t["source_blocks"]["mix"][0].update(after=None, after_delta=None, source_skip=None)
        t["fixture_steps"]["system"]["edges"][0]["source_skip"] = None
        self.assertEqual(audit(t)["mix"]["labelled_shared"], 256)
        block = inspect(t)["tracks"]["system"]["rows"][0]["block"]
        self.assertEqual(block, dict(first="zero", zero=1, unknown=0, first_label_after_blocks=1))

    def test_refused_packet_between_full_width_labels(self):
        from fixture_admission import review
        t = wide()
        trace = t["rejections"]["system"]
        trace["rows"] = [dict(packet=22, frames=256, start=1100, start_step=256, cycle_step=256,
                              mix_overlap=156, neighbors=[dict(gap=0, role="following")])]
        trace["gap_packets"][0]["following"].update(accepted=False, late_frames=None, rejection="matched")
        t["input_sizes"]["system"]["rejected_frames"] = 256
        row, = review(t)["system"]["rows"]
        self.assertEqual((row["skip_before"], row["skip_after"]), (0, 0))
        self.assertEqual(audit(t)["system"]["neighbors"][0]["refusals"], [[22, "following", 156]])
        trace["rows"][0]["mix_overlap"] = 128
        with self.assertRaisesRegex(ValueError, "overlap"):
            audit(t)

    def test_single_player_evidence_rejects_lock_or_different_period(self):
        for bad in (dict(quantum=256), dict(temporary_player=128), dict(locks=["system"]),
                    dict(player_request="128/48000"), dict(player_frames=128), dict(rejoin={})):
            with self.subTest(bad), self.assertRaises(ValueError):
                audit(wide() | bad)
        for bad in (dict(period=128), dict(span_ns=1)):
            t = wide()
            t["period_workers"].update(bad)
            with self.assertRaisesRegex(ValueError, "worker period"):
                audit(t)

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
