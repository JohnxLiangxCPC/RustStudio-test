"""The control sample must permit a counter charge even with perfectly continuous audio."""
from unittest import TestCase

from full_hd_one_packet import one_packet
from lite_paired_schedule import Timeline
from pipewire_cycles import cycle_reference_ns
from test_worker_trace_pair import cycle


def trial(n=128, fault=None):
    records = []
    for i in range(1, 18):
        amount = int(i >= 9)+int(i >= 10)+int(i >= 13)
        block = cycle(i, (amount, int(i >= 9)))
        block[1].update(duration=n, nsec=cycle_reference_ns(i*n), cycle=i,
                        position=i*n+int(i == 12 and fault == "clock"))
        records.extend(block)
    timeline = Timeline([(t*10**6, t*10**6+1, (t, 0, t), (t, 0, t)) for t in range(121)])
    start = 8*n
    data = dict(numbered_period=n, period_workers=dict(status="observed"), fixture_steps={}, cycles={},
                rejections={}, input_sizes={}, aac_losses=[dict(start=start, frames=n,
                    inputs=dict(system=[0], microphone=[0]))])
    data["source_blocks"] = dict(runs=[[n, 8*n//128, 0], [n, 9*n//128, 9*n]],
                                 mix=[dict(start=start, end=start+n, before=start-1, after=start+n)])
    log = (f"system pre-gain labels: 3 runs, 0 frames omitted\nsystem pre-gain run: {start} 0\n"
           f"system pre-gain run: {n} missing\nsystem pre-gain run: {2880000-9*n} {9*n}\n")
    for name in ("system", "microphone"):
        log += (f"{name} gap trace: 1 intervals, 0 omitted\n"
                f"{name} gap cycles: {7*n} to {9*n}, missing {n} input frames\n")
        data["cycles"][name] = dict(gaps=[dict(start=start, frames=n, prior_frames=n,
                                             driver_step=2*n, shared_frames=n)],
                                    mix_returns=[dict(start=start, end=start+n, gap=0)])
        data["input_sizes"][name] = dict(packets=17)
        data["fixture_steps"][name] = dict(packets=17, edges=[dict(packet=8, driver=2*n, cycle=2*n, offset=n)])
        decision = dict(accepted=True, late_frames=0)
        data["rejections"][name] = dict(omitted=0, omitted_frames=0, rows=[],
            gap_packets=[dict(packet=8, prior=decision, returning=decision.copy())])
    mic = data["rejections"]["microphone"]
    if fault == "missing":
        data["cycles"]["microphone"]["mix_returns"].append(dict(start=12*n-1, end=12*n))
    if fault == "rejected":
        mic["rows"].append(dict(packet=9))
    if fault == "timing":
        data["fixture_steps"]["microphone"]["edges"].append(dict(packet=9, driver=n, cycle=n, offset=1))
    if fault == "late":
        mic["gap_packets"][0]["prior"]["late_frames"] = 1
    if fault == "omitted":
        mic["omitted"] = 1
    if fault == "label":
        data["source_blocks"]["runs"][-1][2] += 1
    row, = one_packet(data, records, timeline, 0, 120_000_000, log)
    return row


class Intact(TestCase):
    def test_charge_after_return_is_kept_in_intact_controls(self):
        for period in (128, 256):
            row = trial(period)
            self.assertEqual(row["xruns"], dict(system=1, microphone=1))
            self.assertEqual(row["following"], dict(system=1, microphone=0))
            checks = row["intact"]
            self.assertEqual({item["state"] for item in checks.values()}, {"continuous"})
            self.assertEqual(checks["before"]["second"], dict(system=0, microphone=0))
            self.assertEqual(checks["after"]["first"], row["following"])
            self.assertEqual(checks["after"]["second"], dict(system=0, microphone=0))
            self.assertEqual(checks["later"]["second"], dict(system=1, microphone=0))
            self.assertEqual(checks["after"]["wait_ns"]["server"], [0, 0])

    def test_coverage_does_not_require_continuous_numbering(self):
        row = trial(256, "label")
        self.assertEqual(row["intact"]["after"]["state"], "covered")
        self.assertEqual(row["intact"]["after"]["first"]["system"], 1)

    def test_decline_unmatched_intervals_without_screening_other_side(self):
        for fault, side, expected in (("missing", "after", "missing"), ("rejected", "after", "admission"),
                                      ("timing", "after", "timing"), ("clock", "later", "clock")):
            checks = trial(fault=fault)["intact"]
            self.assertEqual(checks[side], dict(state=expected))
            self.assertEqual(checks["before"]["state"], "continuous")
        with self.assertRaisesRegex(ValueError, "incomplete"):
            trial(fault="omitted")
        self.assertEqual(trial(fault="late")["intact"]["before"], dict(state="admission"))
