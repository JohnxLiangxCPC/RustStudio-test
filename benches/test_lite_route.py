import unittest

from lite_route import NODES, RouteTrace


def fixture():
    nodes = {name: (i, 200+i) for i, name in enumerate((*NODES, "pw-play", "test-output", "tone-mic"))}
    cycles, records = [], []
    for i in range(4):
        stamp = (i+1)*10_000_000
        counts = dict(zip(nodes, [10+i, 2, 5, 4, 7+int(i >= 2)], strict=True))
        cycles.append(dict(stamp=stamp, sequence=100+i, duration=480, clock=20,
                           inputs={n: counts[n] for n in NODES}))
        records.extend([dict(type="info"), dict(type="clock", nsec=stamp, id=20)])
        for name, (node, _) in nodes.items():
            records.append(dict(type="follower", id=node, name=name, xrun_count=counts[name],
                                status="finished", signal=stamp+5, awake=stamp+20, finish=stamp+50))
    return records, nodes, cycles


class RouteTests(unittest.TestCase):
    def test_independent_route_counters_and_relative_waits(self):
        trace = RouteTrace(*fixture())
        system = trace.gap("system", 960, 1920)
        self.assertEqual((system["first_edge"], system["edges"]), (1, 2))
        self.assertEqual(system["capture"]["xruns"], [1, 1])
        for key in ("player", "monitor"):
            self.assertEqual(system[key]["xruns"], [0, 0])
            self.assertEqual(system[key]["wait_ns"], (15, 15, 15))
        mic = trace.gap("microphone", 480, 1440)
        self.assertEqual(mic["capture"]["xruns"], [0, 0])
        self.assertEqual(mic["source"]["xruns"], [0, 1])
        self.assertNotIn("player", mic)

    def test_missing_upstream_measurement_does_not_bridge_counters(self):
        records, nodes, cycles = fixture()
        del records[13]  # second microphone source observation
        report = RouteTrace(records, nodes, cycles).gap("microphone", 480, 1920)
        self.assertEqual(report["source"]["xruns"], [None, None, 0])
        self.assertEqual(report["source"]["states"][1], "absent")
        self.assertIsNone(report["source"]["wait_ns"][1])
        self.assertEqual(report["capture"]["xruns"], [0, 0, 0])

    def test_follower_state_is_not_inferred_from_a_flat_counter(self):
        records, nodes, cycles = fixture()
        records[4].update(status="not-triggered")
        records[11].update(awake=1)
        records[18].update(finish=1)
        report = RouteTrace(records, nodes, cycles).gap("system", 480, 1440)["player"]
        self.assertEqual(report["states"], ("not_triggered", "wake_before_signal", "finish_before_wake"))
        self.assertEqual(report["wait_ns"], (None, None, None))
        self.assertEqual(report["xruns"], [0, 0])

    def test_incomplete_ambiguous_and_unmatched_clock_intervals(self):
        records, nodes, cycles = fixture()
        cycles[1]["sequence"] += 1
        trace = RouteTrace(records, nodes, cycles)
        self.assertEqual(trace.gap("system", 480, 1440), dict(status="incomplete"))
        self.assertEqual(trace.gap("system", 480, 480), dict(status="nonforward"))
        self.assertEqual(trace.gap("system", 0, 480), dict(status="unmatched"))
        records, nodes, cycles = fixture()
        cycles[1]["duration"] = 512
        trace = RouteTrace(records, nodes, cycles)
        self.assertEqual(trace.gap("system", 480, 1440), dict(status="incomplete"))
        records[8]["nsec"] = cycles[1]["stamp"] = cycles[0]["stamp"]+1
        trace = RouteTrace(records, nodes, cycles)
        self.assertEqual(trace.gap("system", 480, 1440), dict(status="ambiguous"))

    def test_reject_stale_identity_duplicate_or_reset(self):
        for change in ("node", "duplicate", "reset", "capture", "clock"):
            records, nodes, cycles = fixture()
            if change == "node":
                records[11]["id"] += 1
            elif change == "duplicate":
                records.insert(12, records[11])
            elif change == "reset":
                records[11]["xrun_count"] = 1
            elif change == "capture":
                cycles[1]["inputs"][NODES[0]] += 1
            else:
                cycles[1]["stamp"] = cycles[0]["stamp"]
            with self.subTest(change=change), self.assertRaises(ValueError):
                RouteTrace(records, nodes, cycles).gap("system", 480, 1440)

    def test_ignore_other_clock_and_unattached_follower(self):
        records, nodes, cycles = fixture()
        records[7:7] = [dict(type="info"), records[2],
                        dict(type="clock", nsec=cycles[0]["stamp"], id=99), records[2]]
        result = RouteTrace(records, nodes, cycles).gap("system", 480, 960)
        self.assertEqual(result["capture"]["xruns"], [1])

    def test_reference_cycles_keep_clean_timings_and_relative_counters(self):
        records, nodes, cycles = fixture()
        for cycle in cycles:
            cycle["sequence"] += 9000
        trace = RouteTrace(records, nodes, cycles)
        controls = trace.capture_cycles(200)
        self.assertEqual([r["start"] for r in controls], [280, 760, 1240, 1720])
        self.assertEqual([r["sequence"] for r in controls], [0, 1, 2, 3])
        self.assertEqual([r["system"]["xruns"] for r in controls], [0, 1, 2, 3])
        self.assertEqual(controls[2]["microphone"],
                         dict(xruns=0, state="ordered", wait_ns=15, signal_ns=5, work_ns=30))
        self.assertEqual(set(controls[0]), {"period", "sequence", "start", "system", "microphone"})

    def test_stale_wake_retains_its_state_and_no_durations(self):
        records, nodes, cycles = fixture()
        records[9].update(awake=1)
        cycles[1]["stamp"] += 1
        records[8]["nsec"] += 1
        for cycle in cycles[1:]:
            cycle["sequence"] += 2
        controls = RouteTrace(records, nodes, cycles).capture_cycles(0)
        self.assertEqual((controls[1]["start"], controls[1]["sequence"]), (961, 3))
        self.assertEqual(controls[1]["system"], dict(xruns=1, state="wake_before_signal", wait_ns=None))
        self.assertEqual(controls[1]["microphone"]["signal_ns"], 4)
