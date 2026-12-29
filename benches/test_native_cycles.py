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
