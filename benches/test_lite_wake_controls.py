import unittest

from lite_wake_controls import controls, details, summarize


def fixture():
    def sample(i, count):
        return dict(state="ordered", wait_ns=100*i, signal_ns=-5, work_ns=i, xruns=count)

    cycles = [dict(start=i*480, period=480, sequence=i,
                   system=sample(i, 2*int(i >= 2)), microphone=sample(i, int(i >= 4)))
              for i in range(6)]
    return dict(capture_cycles=cycles, breaks=0, skipped=0,
                loss_spans=dict(system=[[480, 960]], microphone=[[1200, 1440]]),
                windows=[dict(start=0, frames=2400, wait_ns=20, elapsed_ns=50_000_000,
                              edges=4, xruns=[2, 1], missing=[480, 240, 0])],
                groups=dict(within=dict(edges=4, xruns=[2, 1]), boundary=dict(edges=1, xruns=[0, 0]),
                            excluded=dict(edges=0, xruns=[0, 0])),
                events=[dict(edge=1, kind="within", start=480, frames=480, xruns=[2, 0], missing=[480, 0, 0]),
                        dict(edge=2, kind="within", start=960, frames=480, xruns=[0, 0], missing=[0, 240, 0]),
                        dict(edge=3, kind="within", start=1440, frames=480, xruns=[0, 1], missing=[0, 0, 0])])


class WakeControls(unittest.TestCase):
    def test_use_prior_endpoint_and_filter_each_source_separately(self):
        rows = list(controls(fixture()))
        system = [d for d in rows if d["source"] == "system"]
        mic = [d for d in rows if d["source"] == "microphone"]
        self.assertEqual([(d["edge"], d["category"]) for d in system],
                         [(1, "rise_loss"), (3, "intact"), (4, "intact")])
        self.assertEqual([(d["edge"], d["category"]) for d in mic],
                         [(1, "intact"), (2, "loss_only")])
        self.assertEqual((system[0]["wait_ns"], system[0]["xruns"]), (100, 2))

    def test_rise_without_loss_is_not_an_intact_control(self):
        mix = fixture()
        mix["events"][1]["missing"] = [0, 0, 0]
        mix["events"].pop(1)
        mix["loss_spans"]["microphone"] = []
        mix["windows"][0]["missing"] = [480, 0, 0]
        mic = [d["category"] for d in controls(mix) if d["source"] == "microphone"]
        self.assertEqual(mic, ["intact", "intact", "rise_only"])

    def test_missing_sequence_or_irregular_step_breaks_adjacency(self):
        for kind in ("break", "irregular"):
            mix = fixture()
            if kind == "break":
                mix["breaks"] = 1
                mix["groups"]["within"]["edges"] -= 1
                for c in mix["capture_cycles"][1:]:
                    c["sequence"] += 1
            else:
                mix["capture_cycles"][0]["period"] = 512
            with self.subTest(kind=kind):
                self.assertNotIn(1, [d["edge"] for d in controls(mix)])

    def test_unavailable_latency_is_not_zero(self):
        mix = fixture()
        mix["capture_cycles"][1]["system"] = dict(state="wake_before_signal", wait_ns=None, xruns=0)
        groups = list(summarize(details([dict(nice=19, connected_mix=mix)])))
        event, = [g for g in groups if g["category"] == "rise_loss"]
        self.assertIsNone(event["wait_ns"])
        self.assertEqual(event["states"], {"wake_before_signal": 1})
        normal, = [g for g in groups if g["category"] == "intact" and g["source"] == "system"]
        self.assertEqual(normal["wait_ns"], dict(median=350, p95=400, maximum=400))

    def test_do_not_combine_different_worker_placements(self):
        row = dict(low_priority=1, attempts=[dict(connected_mix=fixture()) for _ in range(2)])
        data = details([dict(row, mode="shared"), dict(row, mode="separate")])
        self.assertEqual(len(list(summarize(data))), 16)

    def test_incomplete_records_cannot_supply_controls(self):
        for error in ("legacy", "missing", "false_zero", "counter", "position", "excluded", "break"):
            mix = fixture()
            if error == "legacy":
                del mix["capture_cycles"]
            elif error == "missing":
                mix["events"].pop(1)
            elif error == "false_zero":
                mix["capture_cycles"][1]["system"]["state"] = "unknown"
            elif error == "counter":
                mix["capture_cycles"][1]["system"]["xruns"] = 1
            elif error == "position":
                mix["capture_cycles"][1]["start"] += 1
            elif error == "excluded":
                mix["groups"]["excluded"]["edges"] += 1
            else:
                mix["breaks"] += 1
            with self.subTest(error=error), self.assertRaises(ValueError):
                list(controls(mix))

    def test_same_load_controls_can_be_compared_within_each_take(self):
        first, second = fixture(), fixture()
        second["capture_cycles"][1]["system"]["wait_ns"] = 1010
        rows = [dict(nice=19, connected_mix=mix) for mix in (first, second)]
        pooled = [r for r in summarize(details(rows)) if r["category"] == "rise_loss"]
        self.assertEqual(pooled[0]["wait_ns"]["median"], 555)
        separate = [r for r in summarize(details(rows), by_take=True) if r["category"] == "rise_loss"]
        self.assertEqual([(r["row"], r["take"], r["wait_ns"]["median"]) for r in separate],
                         [(1, 1, 100), (2, 1, 1010)])
