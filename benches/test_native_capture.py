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


class DecodedSharedLevels(unittest.TestCase):
    def test_exact_128_frame_hole_inside_one_10ms_window(self):
        from native_levels import measure, validate
        from recording_content import LEAD_IN
        # Stereo PCM includes the one-time encoder lead and final packet padding.
        pcm = [0.25, -0.5] * 3072
        shared = set(range(15, 143))
        start = 2*(LEAD_IN+15)
        restart = pcm.copy()
        restart[start:start+256] = [0.0]*256
        pcm[start:start+256] = [0.0, -0.125]*128
        rows = measure(shared, 480, pcm, restart)
        validate(rows, shared, 480)
        item, = rows
        self.assertEqual(item["bounds"], [0, 15, 143, 271])
        self.assertEqual(item["continuous"], [[0.25, 0.5], [0, 0.125], [0.25, 0.5]])
        self.assertEqual(item["restart"][1], [0, 0])
        item["restart"][1][1] = float("nan")
        with self.assertRaises(ValueError):
            validate(rows, shared, 480)

    def test_adjacent_holes_and_empty_flanks_exclude_lead_and_padding(self):
        from native_levels import measure, validate
        from recording_content import LEAD_IN
        pcm = [float("nan")] * 6144
        pcm[2*LEAD_IN:2*(LEAD_IN+480)] = [0.25]*960
        rows = measure({0, 1, 4, 479}, 480, pcm, pcm)
        self.assertEqual([r["bounds"] for r in rows], [[0, 0, 2, 4], [2, 4, 5, 133], [351, 479, 480, 480]])
        self.assertIsNone(rows[0]["continuous"][0])
        self.assertIsNone(rows[-1]["restart"][2])
        validate(rows, {0, 1, 4, 479}, 480)
        with self.assertRaises(ValueError):
            measure({480}, 480, pcm, pcm)
        with self.assertRaises(ValueError):
            measure(set(), 480, pcm, pcm[:-2])
        pcm[2*LEAD_IN] = float("inf")
        with self.assertRaises(ValueError):
            measure({0}, 480, pcm, pcm)

    def test_reconstruct_levels_only_from_the_intersection(self):
        from native_levels import measure
        row = example()
        pcm = [0.0] * (96 * 2048)
        row["levels"] = measure(set(range(100, 104)), 96000, pcm, pcm)
        reconcile(row)
        row["levels"][0]["bounds"][1] -= 1
        with self.assertRaisesRegex(ValueError, "interval"):
            reconcile(row)
