import unittest

from native_priority import driver_cases
from native_priority_report import compare_drivers
from pipewire_retry_recording import trial
from probe_pressure import joint_loss
from test_native_references import reference


def samples(fps, *, periods=False):
    rows = []
    for plan in driver_cases(fps, periods=periods):
        row = reference(dict(plan, reference_ms=0))
        del row["reference_ms"], row["pause"]
        roles = [int(plan["driver_mode"] == k) for k in ("system", "microphone")]
        row.update(driver_roles=roles, irregular=[0, 0], driver_steps=[128, 128],
                   dispatch=dict(system=[], microphone=[]))
        row["capture_wait_ns"] += 11 if sum(roles) else 0
        if periods:
            row["driver_steps"][roles.index(1)] = plan["secondary_period"]
            row["capture_wait_ns"] += plan["secondary_period"]
        rows.append(row)
    return rows


class DriverRecording(unittest.TestCase):
    def test_counterbalanced_order_and_signed_differences(self):
        for fps, first in ((30, "microphone"), (60, "system")):
            rows = samples(fps)
            pairs = compare_drivers(rows, fps)
            self.assertEqual([p["shared"] for p in pairs], [1, 4, 5, 8])
            self.assertEqual([p["split"] for p in pairs], [2, 3, 6, 7])
            self.assertEqual(pairs[0]["separate"], first)
            self.assertNotEqual(first, pairs[-1]["separate"])
            self.assertEqual([p["split_minus_shared"]["capture_wait_ns"] for p in pairs], [11]*4)
            rows[1] = dict(driver_cases(fps)[1], stage="profile", error="DriverClockError", reason="duplicate")
            retry = compare_drivers(rows, fps)
            self.assertEqual(retry[0]["failed"], [2])
            self.assertNotIn("split_minus_shared", retry[0])
            self.assertEqual(retry[1:], pairs[1:])

    def test_reject_unverified_or_wrong_driver_trials(self):
        for change in (dict(driver_roles=[0, 0]), dict(driver_mode="system"), dict(reference_ms=0),
                       dict(driver_steps=[128, 512]), dict(irregular=[5, 0]), dict(driver_roles=[False, True]),
                       dict(period=512), dict(nice=5)):
            rows = samples(30)
            rows[1].update(change)
            with self.assertRaises(ValueError):
                compare_drivers(rows, 30)
        with self.assertRaises(ValueError):
            compare_drivers(samples(60)[:-1], 60)

    def test_no_driver_changes_during_pause_or_priority_trials(self):
        for mode, priority, kwargs in [("invalid", (0, 128), {}), ("microphone", (5, 128), {}),
                                       ("system", (0, 512), {}), ("shared", (0, 128), dict(reference_ms=55))]:
            with self.assertRaisesRegex(ValueError, "driver comparison"):
                trial(None, None, 30, dict(worker_nice=0, driver_mode=mode, **kwargs),
                      native_priority=priority, profile=True, standalone=True)

    def test_equal_packet_timestamps_on_distinct_clocks_do_not_make_a_shared_cycle(self):
        edge = dict(aligned=True, prior_frames=128, xrun_delta=1, wait_ns=100)
        links = {key: ({0: 0}, [(100, 356)], [edge]) for key in ("system", "microphone")}
        self.assertEqual(joint_loss({0}, links)["paired"], 1)
        result = joint_loss({0}, links, same_driver=False)
        self.assertEqual((result["paired"], result["different_cycles"], result["groups"]), (0, 1, []))

    def test_each_driver_keeps_its_own_period(self):
        for fps in (30, 60):
            rows = samples(fps, periods=True)
            pairs = compare_drivers(rows, fps, periods=True)
            self.assertEqual([p["equal"] for p in pairs], [1, 4, 5, 8])
            self.assertEqual([p["mixed"] for p in pairs], [2, 3, 6, 7])
            self.assertEqual([p["mixed_minus_equal"]["capture_wait_ns"] for p in pairs], [384]*4)
            with self.assertRaises(ValueError):
                compare_drivers(rows, fps)
            rows[1]["driver_steps"].reverse()
            with self.assertRaisesRegex(ValueError, "assignment or period"):
                compare_drivers(rows, fps, periods=True)

    def test_disallow_invalid_secondary_period_before_starting(self):
        for mode, q in (("shared", 512), ("system", 512.0), ("microphone", 256)):
            with self.assertRaisesRegex(ValueError, "secondary driver period"):
                trial(None, None, 30, dict(driver_mode=mode, secondary_period=q, worker_nice=0),
                      native_priority=(0, 128), profile=True, standalone=True)

    def test_packet_alignment_uses_secondary_period(self):
        from native_capture import reconcile
        from test_native_capture import example
        row = dict(example(), driver_mode="microphone", secondary_period=512)
        gap = row["capture"]["microphone"][0]
        gap.update(aligned=True, prior_frames=512)
        reconcile(row)
        gap["prior_frames"] = 128
        with self.assertRaisesRegex(ValueError, "packet evidence"):
            reconcile(row)

    def test_signal_interval_uses_the_returning_tracks_clock(self):
        from native_signals import signal_summary
        row = dict(period=128, secondary_period=512, driver_mode="system",
                   dispatch=dict(system=[dict(poll=None)]),
                   capture=dict(system=[dict(index=0, status="unique", aligned=True)]))
        signal = dict(observed=1, start_ns=0, end_ns=10666667, signal_ns=100, wake_ns=None)
        pair = dict(gap=0, returned=1, preceding=None, returning=signal)
        row["cycles"] = dict(system=dict(signals=[pair], cycles=3, events=[]))
        entry, = signal_summary(row, "system")
        self.assertEqual(entry["returning"]["cycle"], 1)
        row["driver_mode"] = "microphone"
        with self.assertRaisesRegex(ValueError, "signal interval"):
            signal_summary(row, "system")
