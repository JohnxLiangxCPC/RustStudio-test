import unittest

from lite_steady_order import compare


def run(rows, player=(), monitor=(), capture=(4,), broken=None, omitted=0):
    def value(edges, i):
        return sum(j < i for j in edges)

    cycles = [dict(sequence=i + int(broken is not None and i > broken),
                   stamp=i*1_000_000, duration=48,
                   inputs=dict(node=value(capture, i), player=value(player, i), monitor=value(monitor, i)))
              for i in range(14)]
    return compare(cycles, "node", dict(rows=rows, omitted=omitted), ("player", "monitor"))


def gap(a=3, b=6, rises=1, following=0):
    return dict(scope="matched", ticks=(a, b), xruns=rises, next_xruns=following)


class XrunOrder(unittest.TestCase):
    def test_multiple_nodes_and_first_rise_vs_all_increments(self):
        result = run([gap(rises=2)], player=(1, 1, 6, 8), monitor=(4, 5), capture=(4, 5))
        self.assertEqual(result["first"], dict(before=1))
        self.assertEqual(result["nodes"]["player"], dict(before=2, after=1, outside_compared=1))
        self.assertEqual(result["nodes"]["monitor"], dict(same=1, after=1))
        for edge, label in [(0, "quiet"), (3, "before"), (4, "same"), (6, "after")]:
            self.assertEqual(run([gap()], monitor=(edge,))["first"], {label: 1})

    def test_adjacent_windows_share_an_edge_without_doubling_the_delta(self):
        rows = [gap(following=1), gap(6, 9)]
        result = run(rows, player=(6,), capture=(4, 6))
        self.assertEqual(result["first"], dict(after=1, same=1))
        self.assertEqual(result["nodes"]["player"], dict(shared=1))

    def test_incomplete_or_unanchored_events_are_not_evidence_of_silence(self):
        rows = [gap(0, 1, 0), gap(), gap(8, 10, 0), dict(scope="outside")]
        result = run(rows, player=(2, 4), broken=2, omitted=3)
        self.assertEqual(result["first"], dict(incomplete=2, no_capture_rise=1, unmatched=1, omitted=3))
        self.assertEqual(result["nodes"]["player"], dict(discontinuous=1, outside_compared=1))
        for row in [gap(rises=2), gap(following=1), gap(4, 13)]:
            with self.assertRaises(ValueError):
                run([row])
        with self.assertRaises(ValueError):
            run([gap()], broken=5)
