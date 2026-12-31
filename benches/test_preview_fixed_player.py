import unittest

from lite_preview_restart import EXTRA, verify_player
from preview_pressure import period_cases, period_settings
from preview_watch import timeline
from test_preview_watch import traces
from worker_trace_pair import placement


class FixedPlayback(unittest.TestCase):
    def test_same_six_conditions_on_each_cpu(self):
        order = period_cases()
        self.assertEqual(len(order), 12)
        self.assertEqual(order[:6], order[6:][::-1])
        self.assertEqual(set(order[:6]), {(n, p) for n in (128, 256, 512) for p in (0, 10)})
        for index, (period, nice) in enumerate(order, 1):
            config = period_settings(index, False, period)
            self.assertEqual(config["encoder_nice"], nice)
            cpus = placement({1, 5}, config["mode"], index, block_size=config["placement_block_size"])
            self.assertEqual(cpus, (1, 1) if index <= 6 else (5, 5))
            with self.assertRaises(ValueError):
                period_settings(index, True, period)
        for index, frames in ((0, 128), (13, 128), (True, 128), (1, 256), (1, 128.0)):
            with self.assertRaises(ValueError):
                period_settings(index, False, frames)

    def test_player_state_identity_and_request(self):
        graph = {EXTRA: (7, 33)}
        props = {"node.name": EXTRA, "object.serial": 33, "node.latency": "256/48000"}

        def verify(state="running", **changes):
            obj = dict(id=7, type="PipeWire:Interface:Node", info=dict(state=state, props=props | changes))
            verify_player([obj], graph, 256)

        verify()
        for changes in ({"object.serial": 34}, {"node.latency": "128/48000"},
                        {"node.name": "other"}, {"state": "idle"}):
            with self.assertRaises(ValueError):
                verify(**changes)

    def test_player_must_remain_visible_on_every_cycle(self):
        graph, records = traces()
        graph[EXTRA] = (7, 99)
        rows = []
        for rec in records:
            rows.append(rec)
            if rec.get("type") == "clock":
                rows.append(dict(type="follower", name=EXTRA, id=7, xrun_count=0))
        streams, count, _ = timeline(rows, graph, 0, 80, 128, extra=EXTRA)
        self.assertEqual(len(streams["background"]), count)
        with self.assertRaisesRegex(ValueError, "incomplete"):
            timeline(rows[:2] + rows[3:], graph, 0, 80, 128, extra=EXTRA)
        rows[2]["id"] = 8
        with self.assertRaisesRegex(ValueError, "follower"):
            timeline(rows, graph, 0, 80, 128, extra=EXTRA)
