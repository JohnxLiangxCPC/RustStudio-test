import unittest

from native_priority import driver_cases
from native_priority_report import compare_drivers
from pipewire_retry_recording import trial
from probe_pressure import joint_loss
from test_native_references import reference


def samples(fps):
    rows = []
    for plan in driver_cases(fps):
        row = reference(dict(plan, reference_ms=0))
        del row["reference_ms"], row["pause"]
        roles = [int(plan["driver_mode"] == k) for k in ("system", "microphone")]
        row.update(driver_roles=roles, irregular=[0, 0], driver_steps=[128, 128],
                   dispatch=dict(system=[], microphone=[]))
        row["capture_wait_ns"] += 11 if sum(roles) else 0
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
