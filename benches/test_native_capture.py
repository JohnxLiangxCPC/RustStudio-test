import unittest

from native_capture import describe, reconcile


def example():
    # One missing interval spans unmatched, unique, ambiguous, unique positions.
    traces = dict(system=dict(spans=[dict(start=94, frames=14)]),
                  microphone=dict(spans=[dict(start=100, frames=4)]))
    gap = dict(start=96, frames=12, wait_ns=2666667, prior_frames=128, xrun_delta=1, aligned=True)
    raw = dict(system=[gap, dict(gap, start=100, frames=4)],
               microphone=[dict(gap, wait_ns=None, xrun_delta=None, aligned=False)])
    return dict(capture=describe(traces, raw), period=128, xruns=[1, 0],
                peak_work=dict(start=100, end=104, system=4, microphone=4, both=4,
                               before=dict(system=6, microphone=0, both=0),
                               after=dict(system=4, microphone=0, both=0)))


class NativeCapture(unittest.TestCase):
    def test_split_at_both_edges_and_keep_unknown_waits(self):
        row = example()
        reconcile(row)
        runs = row["capture"]["system"]
        self.assertEqual([r["status"] for r in runs], ["unmatched", "unique", "ambiguous", "unique"])
        self.assertTrue(runs[1]["waited_period"])
        self.assertEqual(runs[-1]["offset"], 8)
        self.assertIsNone(row["capture"]["microphone"][0]["waited_period"])

    def test_zero_wait_and_xrun_are_observations(self):
        row = example()
        run = row["capture"]["microphone"][0]
        run.update(wait_ns=0, waited_period=False, xrun_delta=0)
        reconcile(row)
        run["waited_period"] = None
        with self.assertRaisesRegex(ValueError, "packet wait"):
            reconcile(row)

    def test_reject_changed_evidence_and_shifted_mixer_regions(self):
        for i, change in [(0, dict(wait_ns=0)), (1, dict(xrun_delta=2)), (1, dict(wait_ns=2666666)),
                          (2, dict(start=99)), (3, dict(xrun_delta=0)), (3, dict(end=107))]:
            row = example()
            row["capture"]["system"][i].update(change)
            with self.assertRaises(ValueError):
                reconcile(row)
