from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from full_hd_lock import NODES, capture_periods, locked_client, verify_locks, verify_playback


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

    def test_short_first_is_distinct_from_short_middle(self):
        for frames in (128, 256):
            short = [dict(frames=frames)]
            long = [dict(frames=512)]
            self.assertEqual(capture_periods(frames, True, False, short+long), (frames, 512))
            self.assertEqual(capture_periods(frames, False, False, short+long), (512, frames))
            self.assertEqual(capture_periods(frames, True, True, short), (frames, frames))
            self.assertEqual(capture_periods(frames, False, True, long), (512, 512))
            for first, wrong in ((True, long), (False, short), (True, []), (False, short+long)):
                with self.assertRaises(ValueError):
                    capture_periods(frames, first, True, wrong)

    def test_explicit_playback_period_must_survive_lock(self):
        short = [dict(frames=128)]
        long = [dict(frames=256)]
        for first in (True, False):
            expected = (128, 256) if first else (256, 128)
            self.assertEqual(capture_periods(128, first, False, short+long, baseline=256), expected)
            self.assertEqual(capture_periods(128, first, True, short if first else long, baseline=256),
                             (expected[0], expected[0]))
        with self.assertRaisesRegex(ValueError, "different playback"):
            capture_periods(128, False, True, [dict(frames=512)], baseline=256)

    def test_release_to_longer_period_requires_a_new_clock_sample(self):
        rows = [dict(type="clock", id=3, rate="1/48000", nsec=round(i*512e9/48000), duration=512)
                for i in range(48)]
        self.assertEqual(verify_playback(rows, 3, 0, 500_000_000, 512)["regular"], 46)
        with self.assertRaises(ValueError):
            verify_playback(rows, 3, 0, 500_000_000, 128)

    def test_released_clock_requires_full_coverage_and_cadence(self):
        rows = [dict(type="clock", id=3, rate="1/48000", nsec=round(i*128e9/48000), duration=128)
                for i in range(190)]
        def read(records):
            return verify_playback(records, 3, 0, 500_000_000, 128)
        self.assertEqual(read(rows), dict(frames=128, cycles=188, regular=187))
        for bad in (rows[:50], rows[::2], [*rows[:2], *rows[1:]],
                    [dict(rows[0], id=4), *rows[1:]], [dict(rows[0], duration=512), *rows[1:]]):
            with self.assertRaises(ValueError):
                read(bad)
