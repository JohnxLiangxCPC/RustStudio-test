from pathlib import Path
import unittest

from probe_drivers import DRIVERS, NODES, configure, verify


class DriverTests(unittest.TestCase):
    def setUp(self):
        self.nodes = {name: (i, i + 4) for i, name in enumerate(DRIVERS + NODES)}
        self.items = []
        for stamp in (0, 10, 20):
            for i in range(2):
                self.items.extend([dict(type="info"),
                                   dict(type="clock", id=i, rate="1/48000", duration=512, nsec=stamp),
                                   dict(type="driver", id=i),
                                   dict(type="follower", name=NODES[i], id=i+2, xrun_count=stamp//10*i)])

    def test_independent_rows_and_driver_ids(self):
        row = dict(separate="microphone")
        verify(self.items, 0, 20, self.nodes, row)
        self.assertEqual(row["drivers"]["microphone"]["xruns"], 2)
        self.assertEqual(row["drivers"]["system"]["xruns"], 0)
        with self.assertRaisesRegex(ValueError, "unintended driver"):
            verify(self.items, 0, 20, self.nodes, dict(separate="shared"))

    def test_missing_or_misidentified_input_and_counter_reset(self):
        for i, patch in [(11, dict(name="other")), (15, dict(id=8)), (23, dict(xrun_count=0)),
                         (17, dict(nsec=10)), (18, dict(id=1))]:
            items = self.items.copy()
            items[i] = dict(items[i], **patch)
            with self.subTest(i=i), self.assertRaises(ValueError):
                verify(items, 0, 20, self.nodes, dict(separate="microphone"))

    def test_roles_are_reversible(self):
        text = Path(__file__).with_name("pipewire-audio.conf").read_text()
        self.assertEqual(configure(text, "shared"), text)
        self.assertEqual(configure(text, "system").count("node.group = pipewire.second"), 3)
        self.assertEqual(configure(text, "microphone").count("node.group = pipewire.second"), 2)
