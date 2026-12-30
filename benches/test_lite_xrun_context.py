import unittest

from lite_xrun_context import classify, summarize


def event(edge, rise, loss, kind="within"):
    return dict(edge=edge, start=512*edge, frames=512, kind=kind, xruns=rise, missing=loss)


def mix(*events):
    groups = {}
    for kind in ("within", "boundary"):
        rows = [e for e in events if e["kind"] == kind]
        groups[kind] = dict(edges=len(rows), xruns=[sum(e["xruns"][i] for e in rows) for i in range(2)])
    return dict(events=events, groups=groups)


class ContextTests(unittest.TestCase):
    def test_cross_read_with_multiple_increments_and_asymmetric_loss(self):
        data = mix(event(0, [1, 0], [12, 0, 0]), event(1, [3, 2], [0, 0, 0], "boundary"),
                   event(2, [0, 1], [0, 512, 0]))
        s, m = classify(data).values()
        self.assertEqual((s["same_edges"], s["after_loss_edges"], s["after_loss_xruns"]), (1, 1, 3))
        self.assertEqual((m["before_loss_edges"], m["before_loss_xruns"]), (1, 2))
        self.assertEqual((s["missing_frames"], m["missing_frames"]), (12, 512))

    def test_between_losses_is_counted_once_and_same_edge_wins(self):
        data = mix(event(1, [0, 0], [1, 4, 1]), event(2, [1, 3], [0, 1, 0]),
                   event(3, [1, 0], [2, 2, 0]))
        s, m = classify(data).values()
        self.assertEqual((s["between_losses_edges"], s["after_loss_edges"]), (1, 0))
        self.assertEqual((m["same_xruns"], m["between_losses_edges"], m["loss_only_edges"]), (3, 0, 2))

    def test_sparse_events_do_not_bridge_a_missing_edge_or_another_take(self):
        first = mix(event(0, [0, 0], [1, 0, 0]), event(2, [1, 0], [0, 0, 0]))
        second = mix(event(3, [0, 0], [1, 0, 0]))
        rows = [dict(low_priority=2, mode="shared", attempts=[dict(connected_mix=d) for d in (first, second)]),
                dict(nice=0, pressure=dict(mode="shared"), connected_mix=mix())]
        system = [r for r in summarize(rows) if r["source"] == "system"]
        self.assertEqual([r["takes"] for r in system], [2, 1])
        self.assertEqual(system[0]["unmatched_edges"], 1)
        self.assertEqual(system[1]["loss_only_edges"], 1)

    def test_reject_reordered_edges_clock_discontinuities_and_impossible_counts(self):
        for field, value in (("edge", 0), ("start", 513), ("missing", [400, 400, 0]),
                             ("missing", [0, 1, 1]), ("xruns", [-1, 2])):
            data = mix(event(0, [0, 0], [1, 1, 1]), event(1, [1, 0], [0, 0, 0]))
            data["events"][1][field] = value
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                classify(data)

    def test_reject_an_omitted_increment_even_if_the_other_source_matches(self):
        data = mix(event(1, [2, 1], [0, 0, 0], "boundary"))
        data["groups"]["boundary"]["xruns"][0] += 1
        with self.assertRaisesRegex(ValueError, "totals"):
            classify(data)
