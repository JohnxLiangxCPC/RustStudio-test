import unittest
from unittest.mock import Mock

from fixture_rejoin import NAME, anchor, connected, observe, timing


def node(name, index):
    return dict(id=index, type="PipeWire:Interface:Node",
                info=dict(props={"node.name": name, "object.serial": 10+index}))


def link(port):
    return dict(type="PipeWire:Interface:Link",
                info={"state": "active", "output-node-id": 3, "input-node-id": 2,
                      "output-port-id": port, "input-port-id": port+2})


class Rejoin(unittest.TestCase):
    graph = {"pw-play": (1, 11), "test-output": (2, 12)}
    base = [node("pw-play", 1), node("test-output", 2)]

    def test_active_stereo_only(self):
        objects = self.base+[node(NAME, 3), link(4)]
        self.assertFalse(connected(objects, self.graph, "connect"))
        self.assertFalse(connected(objects+[link(4)], self.graph, "connect"))
        objects.append(link(5))
        self.assertTrue(connected(objects, self.graph, "connect"))
        objects[-1]["info"]["state"] = "paused"
        self.assertFalse(connected(objects, self.graph, "connect"))
        with self.assertRaises(ValueError):
            connected(objects, self.graph, "absent")
        with self.assertRaises(ValueError):
            connected(self.base, dict(self.graph, **{"pw-play": (1, 18)}), "absent")

    def test_control_does_not_create_a_player(self):
        import json
        run = Mock(return_value=json.dumps(self.base))
        player, start = Mock(), Mock()
        player.poll.return_value = None
        extra, stamps = observe("absent", 10, self.graph, player, start, run, None, None, "env", None)
        self.assertIsNone(extra)
        start.assert_not_called()
        run.assert_called_once_with("env", "pw-dump")
        self.assertEqual(list(stamps), ["target", "begin", "verified"])

    def test_relative_only(self):
        stamps = dict(target=10**12, begin=10**12+1000, verified=10**12+10**6)
        self.assertEqual(timing("absent", stamps, 47000000)["mix"]["verified"], 1000048)
        self.assertEqual(timing("absent", stamps, None),
                         dict(mode="absent", elapsed_ns=dict(target=0, begin=1000, verified=10**6), mix=None))
        with self.assertRaises(ValueError):
            timing("connect", stamps, None)
        with self.assertRaises(ValueError):
            timing("absent", dict(stamps, begin=10**12-1), None)
        with self.assertRaises(ValueError):
            timing("absent", dict(stamps, verified=10**12+10**9), None)

    def test_command_order(self):
        keys = ("target", "begin", "FL_begin", "FL_end", "FR_begin", "FR_end", "verified")
        stamps = dict(zip(keys, range(10000, 17000, 1000)))
        self.assertEqual(timing("connect", stamps, None)["elapsed_ns"]["FR_end"], 5000)
        with self.assertRaises(ValueError):
            timing("connect", dict(stamps, FL_end=14100), None)

    def test_anchor_without_gap_and_cross_check(self):
        text = """system fixture steps: 1 runs, 0 packets omitted
system fixture step: 1 128 - 0 0 3 7 -5
system zero packets: 1 retained, 0 omitted
system zero packet: 0 starts 100 for 128 frames, channels 3, clock accepted
system zero cycles: 0 packet 0 cycle 1105, previous none, next none"""
        sizes = dict(system=dict(packets=1, raw=128, min_frames=128, max_frames=128))
        self.assertIsNone(anchor("", {}))
        self.assertEqual(anchor(text, sizes), 1000)
        gap = "\nmicrophone gap cycles: 1500 to 1800, missing 172 input frames\nMix anchor microphone: "
        self.assertEqual(anchor(text+gap+"-500 frames from first gap cycle", sizes), 1000)
        with self.assertRaises(ValueError):
            anchor(text+gap+"-501 frames from first gap cycle", sizes)
