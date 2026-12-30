import unittest

from lite_driver_steps import summarize
from worker_trace_pair import NODES


def trial(scopes, times, skipped=None, route="microphone", counter=None):
    node = NODES[0 if route == "system" else 1]
    ticks = []
    lookup = {}
    for i, stamp in enumerate(times):
        inputs = {node: i, "tone-mic": i if counter is None else counter[i], "pw-play": 2*i, "test-output": 0}
        ticks.append(dict(sequence=i+int(skipped is not None and i > skipped), stamp=stamp*10**6,
                          duration=48, inputs=inputs))
        lookup.setdefault(stamp*48, []).append(i)
    rows = [dict(scope=scope, frames=128) for scope, a, b in scopes]
    clocks = [(a*48, b*48, 128) for scope, a, b in scopes]
    return summarize(ticks, node, dict(rows=rows), clocks, lookup, (0, 10**6, 80*10**6, 81*10**6, 82*10**6, 90*10**6))


class DriverSteps(unittest.TestCase):
    def test_occurrences_do_not_double_count_shared_edges(self):
        report = trial([("irregular", 1, 2), ("irregular", 2, 5)], [0, 1, 2, 4, 5, 6])
        self.assertEqual(report["counts"], dict(shared=1, late=1))
        self.assertEqual(report["raw_frames"], dict(irregular=256))
        self.assertEqual(report["examples"], [
            dict(phase="sample", at="shared", skip=0, expected=48, actual=96, error=48, xruns=[1, 1])])

    def test_no_inference_for_duplicate_or_skipped_observations(self):
        report = trial([("ambiguous", 1, 3), ("skipped", 3, 5)], [0, 1, 1, 3, 5, 6], 3, "system")
        self.assertEqual(report["counts"], dict(other=2, repeated=1, late=1, during=1, skipped=1))
        self.assertEqual(report["examples"][0]["error"], None)
        self.assertEqual(report["examples"][1]["error"], -48)
        self.assertEqual(report["xruns"]["pw-play"], 6)
        self.assertEqual(report["gaps"], dict(ambiguous=1, skipped=1))

    def test_following_cycle_and_bounded_examples(self):
        report = trial([("irregular", 18, 20), ("outside", 30, 32)], list(range(0, 24, 2)))
        self.assertEqual(report["counts"], dict(other=9, late=11, during=1, following=1))
        self.assertEqual([e["at"] for e in report["examples"][:2]], ["during", "following"])
        self.assertEqual(report["omitted"], 3)
        self.assertEqual(report["xruns"]["tone-mic"], 11)
        with self.assertRaises(ValueError):
            trial([], [0, 2, 1])
        with self.assertRaises(ValueError):
            trial([], [0, 2], counter=[1, 0])
