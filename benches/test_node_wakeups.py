"""Verify one-to-one links between PipeWire target logs and profiler signals."""
import unittest

from node_wakeups import NODES, collect, logging_env, match_signals

GRAPH = {NODES[0]: (7, 11), NODES[1]: (8, 12)}
EVENT = ("[I] pw.node: (ruststudio-system-7) xrun state:0x1234 pending:1/1 s:101 a:99 f:100 "
         "waiting:0 process:1 status:triggered (0 suppressed)")
MISSED = "[I] pw.node: (ruststudio-system-32) client missed 3 wakeups"


class Wakeups(unittest.TestCase):
    def test_private_logger_leaves_parent_unchanged(self):
        env = dict(PIPEWIRE_LOG="file", PIPEWIRE_DEBUG="0", PIPEWIRE_REMOTE="private")
        self.assertEqual(logging_env(env, 4), dict(PIPEWIRE_REMOTE="private", PIPEWIRE_DEBUG="1,pw.node:4",
                                                    PIPEWIRE_LOG_COLOR="false"))
        self.assertEqual(env["PIPEWIRE_LOG"], "file")

    def test_count_messages_and_coalesced_wakeups_separately(self):
        daemon = "\n".join((EVENT, EVENT.replace("-7)", "-9)"), EVENT.replace("triggered", "awake"),
                            "(ruststudio-mic-8) running -> idle", MISSED))
        client = "\n".join((MISSED, MISSED.replace("3 wakeups", "1 wakeups"), EVENT))
        report, signals = collect(daemon, client, GRAPH)
        self.assertEqual(report["system"], dict(target=dict(triggered=1, awake=1), client=dict(messages=2, missed=4)))
        self.assertEqual(report["microphone"], dict(target=dict(triggered=0, awake=0), client=None))
        self.assertEqual(signals, dict(system=[101, 101], microphone=[]))
        self.assertIsNone(collect("", "", GRAPH)[1]["system"])

    def test_target_state_stays_at_counter_rise_even_for_previous_signal(self):
        daemon = [EVENT.replace("s:101", f"s:{n}") for n in (101, 102, 102, 103, 104, 105, 106, 0)]
        daemon[4] = daemon[4].replace("triggered", "awake")
        _, signals = collect("\n".join(daemon), "", GRAPH, with_states=True)
        cycles = [dict(followers={NODES[0]: dict(signal=s)}) for s in (101, 102, 103, 103, 104, 105, 106, 0)]
        rises = [dict(last=20+i, delta=1, signal="current", gaps=[1], wake_ns=0) for i in range(8)]
        rises[0].update(signal="previous", delta=2, wake_ns=None)
        rises[4]["gaps"] = [1, 2]
        rises[5]["signal"] = "early"
        rises[6]["gaps"] = []
        result = match_signals(cycles, NODES[0], 20, signals["system"], rises, with_states=True)
        self.assertEqual(result, dict(rise_cycles=[20, 24, 26], unmatched=5, observations=[
            dict(cycle=20, status="triggered", delta=2, signal="previous", gap=1, wake_ns=None),
            dict(cycle=24, status="awake", delta=1, signal="current", gap=None, wake_ns=0),
            dict(cycle=26, status="triggered", delta=1, signal="current", gap=None, wake_ns=0)]))
        self.assertIsNone(signals["microphone"])

    def test_unobserved_gap_end_can_still_cover_the_same_signal(self):
        cycles = [dict(stamp=10**9, followers={"n": dict(signal=101)})]
        rises = [dict(last=7, delta=1, signal="previous", gaps=[0], wake_ns=None)]
        for right, owner in ((47999, 0), (48000, None)):
            result = match_signals(cycles, "n", 7, [(101, "triggered")], rises,
                                   with_states=True, pairs=[(47990, 48000), (47900, right)])
            self.assertEqual(result["rise_cycles"], [7])
            self.assertEqual(result["observations"][0]["gap"], owner)

    def test_unknown_format_does_not_imply_zero(self):
        for server, client in [(EVENT.replace(" s:", " time:"), ""), ("", MISSED.replace("3 wakeups", "0 wakeups"))]:
            with self.assertRaises(ValueError):
                collect(server, client, GRAPH)

    def test_only_unique_signals_at_paired_rises_match(self):
        cycles = [dict(followers={"n": dict(signal=s)}) for s in (0, 100, 101, 101, 102, 103, 104)]
        rises = [dict(last=i, signal="previous") for i in range(2, 7)] + [dict(last=7), dict(last=8, signal="early")]
        result = match_signals(cycles, "n", 2, [0, 100, 101, 102, 102, 103, 104, 105], rises)
        self.assertEqual(result, dict(rise_cycles=[3], unmatched=7))
