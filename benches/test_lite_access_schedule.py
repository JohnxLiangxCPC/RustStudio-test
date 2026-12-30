"""Worker and xrun attribution across the two Lite access attempts."""
import unittest

from lite_retry_schedule import access_schedules
from worker_trace_pair import NODES


def observation(base, serial):
    graph = {"Dummy-Driver": (1, 10), NODES[0]: (2, serial), NODES[1]: (3, serial+1)}
    points = [(base+t, base+t+1, (i*8, i*3, i)) for i, t in enumerate((0, 50, 100, 150))]
    return graph, points


def ticks(base, missing=None, *, skipped=False):
    for i in range(15):
        yield dict(type="info", count=i+int(skipped and i >= 8))
        yield dict(type="clock", nsec=base+5+i*10, rate="1/48000", duration=480, id=1)
        yield dict(type="driver", id=1)
        for node, name in enumerate(NODES, 2):
            if name == missing and 6 <= i <= 8:
                continue
            yield dict(type="follower", name=name, id=node, xrun_count=2*int(i >= 8)+int(i >= 11))


class AccessSchedule(unittest.TestCase):
    def setUp(self):
        self.pair = [observation(0, 51), observation(200, 61)]

    def test_only_selected_input_can_disappear_and_hidden_increments_remain_unassigned(self):
        records = [*ticks(0, NODES[1]), *ticks(200, NODES[0])]
        a, b = access_schedules(records, self.pair, ("microphone", "system"))
        for result, target, peer in [(a, "microphone", "system"), (b, "system", "microphone")]:
            entry = result[target]
            self.assertEqual(entry["xruns"], 3)
            self.assertEqual(entry["unassigned"], 2)
            self.assertEqual(entry["phases"]["transition"],
                             dict(visible=2, absent=3, edges=0, xruns=None))
            self.assertEqual(entry["phases"]["restored"]["xruns"], 1)
            self.assertEqual(result[peer]["phases"]["transition"]["xruns"], 2)
            self.assertEqual(result["worker"]["connected"]["wait_ns"], 3)
        for sources in [(None, None), ("microphone", "microphone"), ("system", "microphone")]:
            with self.assertRaises(ValueError):
                access_schedules(records, self.pair, sources)

    def test_skip_does_not_become_a_steady_xrun(self):
        a, b = access_schedules([*ticks(0, skipped=True), *ticks(200)], self.pair, (None, None))
        self.assertEqual(a["system"]["skipped_cycles"], 1)
        self.assertEqual(a["system"]["unassigned"], 2)
        self.assertEqual(a["system"]["phases"]["steady"]["xruns"], 0)
        self.assertEqual(b["system"]["phases"]["steady"]["xruns"], 2)

    def test_reject_reused_stream_or_incomplete_restoration(self):
        records = [*ticks(0), *ticks(200)]
        with self.assertRaises(ValueError):
            access_schedules(records, [self.pair[0], observation(200, 51)], (None, None))
        records.pop()
        with self.assertRaises(ValueError):
            access_schedules(records, self.pair, ("system", "microphone"))
