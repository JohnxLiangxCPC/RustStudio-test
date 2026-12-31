import unittest

from lite_driver_steps import candidate_bounds, summarize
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
    rows = [dict(index=i, scope=scope, frames=128) for i, (scope, a, b) in enumerate(scopes)]
    clocks = [(a*48, b*48, 128) for scope, a, b in scopes]
    return summarize(ticks, node, dict(rows=rows), clocks, lookup, (0, 10**6, 80*10**6, 81*10**6, 82*10**6, 90*10**6))


class DriverSteps(unittest.TestCase):
    def test_discontinuity_does_not_include_the_following_rise(self):
        from lite_driver_steps import discontinuity

        ticks = [dict(sequence=i, stamp=x*10**6, duration=48, inputs={"mic": n})
                 for i, (x, n) in enumerate([(0, 0), (1, 0), (2, 1), (4, 5), (5, 5)])]
        result = discontinuity(ticks, "mic", [0], [2])
        self.assertEqual(result["location"], "following")
        self.assertEqual(result["xruns"], [1, 1])
        self.assertEqual(result["following"], ("late", 4))
        self.assertEqual(discontinuity(ticks, "mic", [0], [3])["location"], "between")
        ticks[0]["duration"] = 96
        self.assertEqual(discontinuity(ticks, "mic", [0], [2])["location"], "both")
        ticks[1]["inputs"]["mic"] = 3
        with self.assertRaises(ValueError):
            discontinuity(ticks, "mic", [0], [2])

    def test_repeated_endpoints_bound_a_core_with_skipped_and_duplicate_steps(self):
        from lite_driver_steps import discontinuity

        ticks = [dict(sequence=i+int(i > 1), stamp=x*10**6, duration=48, inputs={"mic": n})
                 for i, (x, n) in enumerate([(0, 0), (0, 1), (2, 2), (2, 4), (3, 4), (3, 8)])]
        result = discontinuity(ticks, "mic", [0, 1], [4, 5])
        self.assertEqual(result["xruns"], [3, 8])
        self.assertEqual(result["changes"], dict(skipped=1, repeat=2, regular=0))
        self.assertIsNone(result["following"])
        self.assertEqual(result["location"], "ambiguous")

    def test_both_repeated_endpoints_include_the_last_tick_and_skip_bounds(self):
        report = trial([("ambiguous", 1, 2)], [0, 1, 1, 2, 2], skipped=1, counter=[0, 0, 1, 1, 4])
        self.assertEqual(report["ambiguous"], dict(capture={"all": 1}, omitted=0, examples=[
            dict(index=0, endpoints=[2, 2], skipped=[0, 1],
                 xruns={NODES[1]: [1, 3], "tone-mic": [0, 4]})]))
        self.assertEqual(report["counts"], dict(skipped=1, repeated=1, other=2))

    def test_extrema_match_every_combination_of_repeated_endpoints(self):
        for mask in range(32):
            counts = [sum((mask >> i) & 1 for i in range(end)) for end in range(6)]
            ticks = [dict(sequence=i, inputs={"a": n}) for i, n in enumerate(counts)]
            for a, b in [([0], [2, 3, 4]), ([0, 1, 2], [5]), ([0, 1], [3, 4, 5])]:
                changes = [counts[j]-counts[i] for i in a for j in b]
                self.assertEqual(candidate_bounds(ticks, ["a"], a, b)["xruns"]["a"],
                                 [min(changes), max(changes)])
        for a, b in [([], [1, 2]), ([1], [2]), ([2, 3], [3]), ([1, 2], [6])]:
            with self.assertRaises(ValueError):
                candidate_bounds(ticks, ["a"], a, b)

    def test_duplicate_examples_are_bounded_and_regular_edge_resets_are_rejected(self):
        report = trial([("ambiguous", 1, 2)]*6, [0, 1, 1, 2, 3])
        self.assertEqual(report["ambiguous"]["omitted"], 2)
        self.assertEqual(report["ambiguous"]["capture"], {"all": 6})
        with self.assertRaises(ValueError):
            trial([], [0, 1, 2], counter=[1, 0, 1])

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
