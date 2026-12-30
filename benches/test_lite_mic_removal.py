import unittest
from unittest.mock import Mock

from lite_mic_removal import check_disconnected, check_graph, cut_retry_mic


def fixture():
    names = ("tone-mic", "test-output", "Dummy-Driver", "ruststudio-system", "ruststudio-mic")
    graph = {name: (i, i+100) for i, name in enumerate(names, 1)}
    objects = []
    for name, (node, serial) in graph.items():
        props = {"node.name": name, "object.serial": serial}
        if name == "tone-mic":
            props.update({"factory.name": "audiotestsrc", "media.class": "Audio/Source"})
        objects.append(dict(id=node, type="PipeWire:Interface:Node", info=dict(props=props)))
    for serial in (71, 72):
        info = {"input-node-id": 4, "output-node-id": 2, "state": "active", "props": {"object.serial": serial}}
        objects.append(dict(type="PipeWire:Interface:Link", info=info))
    return graph, objects


class RetryRemoval(unittest.TestCase):
    def test_private_socket_required_before_any_command(self):
        run = Mock()
        with self.assertRaises(ValueError):
            cut_retry_mic({}, ".", {}, run, "remove")
        run.assert_not_called()

    def test_unlink_and_removal_require_distinct_graphs(self):
        graph, objects = fixture()
        check_graph(objects, graph)
        check_graph(objects[1:], graph, removed=True)
        for removed, snapshot in ((True, objects), (False, objects[1:])):
            with self.assertRaises(ValueError):
                check_graph(snapshot, graph, removed=removed)

    def test_decline_changed_or_ambiguous_sources(self):
        for change in ("serial", "class", "factory", "duplicate", "driver"):
            graph, objects = fixture()
            props = objects[0]["info"]["props"]
            if change == "serial":
                props["object.serial"] += 1
            elif change == "class":
                props["media.class"] = "Audio/Sink"
            elif change == "factory":
                props["factory.name"] = "hardware"
            elif change == "duplicate":
                objects.append(objects[0])
            else:
                objects[2]["id"] += 50
            with self.subTest(change=change), self.assertRaises(ValueError):
                check_graph(objects, graph)

    def test_only_other_original_links_may_remain(self):
        system = dict(FL=71, FR=72)
        for change in ("extra", "microphone", "missing", "inactive", "reused"):
            graph, objects = fixture()
            check_disconnected(objects, graph, system)
            if change == "extra":
                objects.append(objects[-1])
            elif change == "microphone":
                objects.append(dict(type="PipeWire:Interface:Link", info={"input-node-id": 5}))
            elif change == "missing":
                objects.pop()
            elif change == "inactive":
                objects[-1]["info"]["state"] = "paused"
            else:
                objects[-1]["info"]["props"]["object.serial"] += 1
            with self.subTest(change=change), self.assertRaises(ValueError):
                check_disconnected(objects, graph, system)
