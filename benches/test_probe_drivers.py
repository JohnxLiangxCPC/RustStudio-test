from pathlib import Path
import unittest

from probe_drivers import DRIVERS, NODES, configure, packet_sizes, verify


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

    def test_period_requires_matching_clock_and_actual_steps(self):
        for item in self.items:
            if item["type"] == "clock":
                quantum = 256 if item["id"] else 512
                item.update(duration=quantum, nsec=round(quantum * item["nsec"] * 100000000 / 48000))
        # Extend the short-period clock through the full observation window.
        for stamp in (16000000, 21333333):
            self.items.extend([dict(type="info"),
                               dict(type="clock", id=1, rate="1/48000", duration=256, nsec=stamp),
                               dict(type="driver", id=1),
                               dict(type="follower", name=NODES[1], id=3, xrun_count=2)])
        row = dict(separate="microphone", quantum=256)
        verify(self.items, 0, 21333333, self.nodes, row)
        self.assertEqual(row["drivers"]["microphone"]["step_frames"], 256)
        for record in self.items:
            if record["type"] == "clock" and record["id"] == 1:
                record["duration"] = 1024
        row["quantum"] = 1024
        with self.assertRaisesRegex(ValueError, "period"):
            verify(self.items, 0, 21333333, self.nodes, row)
        with self.assertRaises(ValueError):
            configure("", "shared", 256)

    def test_packet_sizes_require_consistent_counts(self):
        text = "".join(f"{name} packet sizes: 768 raw frames, 0 rejected frames, "
                       "min 256, max 512, 1 changes\n" for name in ("system", "microphone"))
        row = {name: dict(packets=2, raw=768) for name in ("system", "microphone")}
        packet_sizes(text, row)
        self.assertEqual(row["microphone"]["max_frames"], 512)
        with self.assertRaises(ValueError):
            packet_sizes(text.replace("1 changes", "0 changes"), row)
