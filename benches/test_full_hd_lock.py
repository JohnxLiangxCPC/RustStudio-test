from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from full_hd_lock import NODES, locked_client, verify_locks, verify_release


class QuantumLock(TestCase):
    def test_private_override_is_stream_specific(self):
        with TemporaryDirectory() as name:
            root = Path(name)
            (root / "client.conf").write_text("original")
            env = dict(PIPEWIRE_CONFIG_DIR=name, PIPEWIRE_CONFIG_NAME="override", PIPEWIRE_REMOTE="test")
            capture = locked_client(root, env)
            self.assertEqual(env["PIPEWIRE_CONFIG_NAME"], "override")
            self.assertNotIn("PIPEWIRE_CONFIG_NAME", capture)
            self.assertEqual(capture["PIPEWIRE_REMOTE"], "test")
            client = Path(capture["PIPEWIRE_CONFIG_DIR"])
            self.assertEqual((client / "client.conf").read_text(), "original")
            self.assertFalse((root / "client.conf.d").exists())
            rule = (client / "client.conf.d/90-lock.conf").read_text()
            self.assertEqual(rule.count("node.name"), 2)
            for n in NODES:
                self.assertIn(n, rule)
            self.assertIn("node.lock-quantum = true", rule)
            self.assertNotIn("force-quantum", rule)

    def test_lock_ownership_and_forcing(self):
        def node(name, lock=True, force=0):
            return dict(type="PipeWire:Interface:Node", info=dict(props={
                "node.name": name, "node.lock-quantum": lock, "node.force-quantum": force}))
        pair = [node(NODES[0]), node(NODES[1], "true")]
        self.assertEqual(verify_locks(pair, True), sorted(NODES))
        self.assertEqual(verify_locks([node("player", False)], False), [])
        for bad in (pair[:1], pair*2, pair+[node("player")], pair+[node("player", False, 128)]):
            with self.assertRaises(ValueError):
                verify_locks(bad, True)
        with self.assertRaises(ValueError):
            verify_locks(pair, False)

    def test_released_clock_requires_full_coverage_and_cadence(self):
        rows = [dict(type="clock", id=3, rate="1/48000", nsec=round(i*128e9/48000), duration=128)
                for i in range(190)]
        def read(records):
            return verify_release(records, 3, 0, 500_000_000, 128)
        self.assertEqual(read(rows), dict(frames=128, cycles=188, regular=187))
        for bad in (rows[:50], rows[::2], [*rows[:2], *rows[1:]],
                    [dict(rows[0], id=4), *rows[1:]], [dict(rows[0], duration=512), *rows[1:]]):
            with self.assertRaises(ValueError):
                read(bad)
