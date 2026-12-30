import unittest
from unittest.mock import patch

import pipewire_manual_recovery as manual


class Recovery(unittest.TestCase):
    def setUp(self):
        self.graph = {k: (i, i+20) for i, k in enumerate((*manual.SOURCES, *manual.NODES, "pw-play"), 1)}
        self.objects = [{"id": n, "type": "PipeWire:Interface:Node",
                         "info": {"props": {"node.name": key, "object.serial": s, "client.id": 17}}}
                        for key, (n, s) in self.graph.items()]
        for n in (1, 2, 1, 2):
            self.objects.append({"type": "PipeWire:Interface:Link",
                                 "info": {"state": "active", "output-node-id": n, "input-node-id": n+2}})

    def test_client_requires_two_live_routes_and_same_owner(self):
        self.assertEqual(manual.active_client(self.objects, self.graph), 17)
        with self.assertRaises(ValueError):
            manual.active_client(self.objects[:-1], self.graph)
        self.objects[3]["info"]["props"]["client.id"] += 1
        with self.assertRaises(ValueError):
            manual.active_client(self.objects, self.graph)

    def test_reused_id_and_ambiguous_source(self):
        with self.assertRaises(ValueError):
            manual.active_client(self.objects+[self.objects[1]], self.graph)
        self.graph["tone-mic"] = (2, 99)
        with self.assertRaises(ValueError):
            manual.active_client(self.objects, self.graph)

    def test_reacquire_preserves_sources_only(self):
        new = self.graph | dict(zip(manual.NODES, ((3, 50), (4, 51))))
        manual.verify_fresh(self.graph, new, 11, 12)
        with self.assertRaises(ValueError):
            manual.verify_fresh(self.graph, new, 11, 11)
        for k in self.graph:
            stale = self.graph[k] if k in manual.NODES else (1, 90)
            with self.assertRaises(ValueError):
                manual.verify_fresh(self.graph, new | {k: stale}, 11, 12)

    def test_failure_must_be_terminal_and_offer_manual_restart(self):
        message = "\n".join(["Retry requires the original PipeWire microphone.", manual.REASON, manual.ADVICE])
        manual.check_failure(1, message)
        for code, text in ((0, message), (1, message+"\nRetry after 61 frames"),
                           (1, message+"\n"+manual.REASON), (1, message.replace(manual.ADVICE, ""))):
            with self.assertRaises(ValueError):
                manual.check_failure(code, text)

    def test_edges_are_mix_relative_and_exclude_tail(self):
        frames = 94400
        with patch.object(manual, "stereo_windows", side_effect=lambda samples, offsets: list(offsets)):
            result = manual.edges([0.] * (2*96256), frames)
            self.assertEqual(result["first"], list(range(0, 4800, 480)))
            self.assertEqual(result["last"], list(range(89600, 94400, 480)))
            with self.assertRaises(ValueError):
                manual.edges([0.] * (2*95999), frames)
