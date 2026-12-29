import unittest

from native_cycles import track
from recording_xruns import NODES


def cycles(counts):
    items = []
    node = NODES[0]
    for i, n in enumerate(counts):
        start = 1_000_000_000 + i*10_000_000
        sample = dict(signal=start+10, awake=start+10+i, finish=start+500, status="finished")
        items.append(dict(stamp=start, duration=480, inputs={node: n} if n is not None else {},
                          followers={node: sample} if n is not None else {}))
    return items


def change(i, gaps, delta=1):
    return dict(start=i-1, end=i, delta=delta, gaps=gaps)


class NativeCycles(unittest.TestCase):
    def test_split_return_and_nearby_unaffected_counters(self):
        data = cycles([0, 0, 0, 1, 2, 2, 2, 4, 4])
        timeline = dict(spans=[[1, 3]], changes=[change(3, [0]), change(4, []), change(7, [], 2)])
        result = track(data, NODES[0], timeline, [dict(status="unique", index=0, aligned=True)])
        first, second, third = result["events"]
        self.assertEqual([e["relation"] for e in result["events"]], ["inside", "following", "outside"])
        self.assertTrue(first["mixer_loss"] and second["mixer_loss"])
        self.assertEqual([first["before"], first["after"]], [[1, 1], [5, 5]])
        self.assertEqual(third["delta"], 2)
        self.assertEqual(result["flat"], dict(observations=4, measured=4, p50_ns=5, p95_ns=8, peak_ns=8))

    def test_previous_signal_stays_on_the_rise_and_repeats_cannot_supply_controls(self):
        data = cycles([0, 0, 1, 1, 1])
        signal = data[1]["stamp"] + 100
        for i in (2, 3):
            data[i]["followers"][NODES[0]].update(signal=signal, awake=signal)
        result = track(data, NODES[0], dict(spans=[], changes=[change(2, [])]), [])
        event, = result["events"]
        self.assertEqual((event["end"], event["signal"], event["wake_ns"]), (2, "previous", 0))
        self.assertEqual(event["after"], [4, 4])

    def test_missing_counter_does_not_supply_a_cycle_or_bridge_controls(self):
        data = cycles([1, 1, None, 4, 5])
        timeline = dict(spans=[], changes=[dict(start=1, end=3, gaps=None, delta=3), change(4, [])])
        first, second = track(data, NODES[0], timeline, [])["events"]
        self.assertEqual(first, dict(start=1, end=3, delta=3, relation="unpaired"))
        self.assertIsNone(second["before"])
        self.assertIsNone(second["after"])

    def test_multiple_candidates_and_unaligned_gaps_remain_unattributed(self):
        data = cycles([0, 1, 2])
        timeline = dict(spans=[[0, 1], [0, 2]], changes=[change(1, [0, 1]), change(2, [1])])
        first, second = track(data, NODES[0], timeline, [dict(status="unique", index=1, aligned=False)])["events"]
        self.assertEqual(first["relation"], "ambiguous")
        self.assertNotIn("gap", first)
        self.assertFalse(second["mixer_loss"])


class SignalTests(unittest.TestCase):
    def row(self, preceding=-50, conflict=False):
        from test_native_dispatch import example
        row = example()
        for run in row["capture"]["system"]:
            run["aligned"] = True
        data = cycles([0, 0, 0, 1, 2, 2])
        node = NODES[0]
        if not conflict:
            data[2]["followers"][node].update(status="not-triggered")
        for i, offset in ((3, preceding), (4, 10)):
            at = data[3]["stamp"] + offset
            data[i]["followers"][node].update(signal=at, awake=at+2, finish=at+3)
        timeline = dict(spans=[[1, 3]], changes=[change(3, [0]), change(4, [])])
        result = track(data, node, timeline, row["capture"]["system"])
        row.update(cycles=dict(system=result), period=480)
        return row

    def test_previous_signal_and_callback_clock_bracket(self):
        from native_signals import signal_summary
        entry, = signal_summary(self.row(), "system")
        self.assertEqual(entry["preceding"], dict(cycle=2, observed=3, phase="inside",
                                                exit_minus_signal_ns=[37, 46], wake_ns=2))
        self.assertEqual(entry["returning"], dict(cycle=3, observed=4, phase="after",
                                                exit_minus_signal_ns=[-23, -14], wake_ns=2))

    def test_clock_uncertainty_spans_both_wait_edges(self):
        from native_signals import signal_summary
        for offset, phase in ((-85, "before"), (-80, "uncertain"), (-10, "uncertain"), (-4, "after")):
            entry, = signal_summary(self.row(offset), "system")
            self.assertEqual(entry["preceding"]["phase"], phase)

    def test_no_choice_between_conflicting_signals_or_inferred_exit(self):
        from native_signals import signal_summary
        row = self.row(conflict=True)
        entry, = signal_summary(row, "system")
        self.assertIsNone(entry["preceding"])
        for key in ("spa_phases", "callback_cycle_ns"):
            row = self.row()
            del row["dispatch"]["system"][0]["poll"][key]
            entry, = signal_summary(row, "system")
            self.assertIsNone(entry["returning"]["exit_minus_signal_ns"])
            self.assertIsNone(entry["returning"]["phase"])

    def test_reject_changed_reference_observation_and_event_wake(self):
        from native_signals import signal_summary
        for change in (dict(signal_ns=0), dict(observed=4), dict(wake_ns=5), dict(end_ns=1), dict(start_ns=True)):
            row = self.row()
            row["cycles"]["system"]["signals"][0]["preceding"].update(change)
            with self.assertRaises(ValueError):
                signal_summary(row, "system")
        for bounds in ([5, -4], [0, True], [-2**63-1, 2]):
            row = self.row()
            row["dispatch"]["system"][0]["poll"]["callback_cycle_ns"] = bounds
            with self.assertRaises(ValueError):
                signal_summary(row, "system")
