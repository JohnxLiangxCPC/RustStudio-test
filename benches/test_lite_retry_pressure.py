"""Check paired pressure controls without accessing an audio device."""
from copy import deepcopy
import json
import unittest

from lite_retry_pressure import ORDER, compare, read_pairs, summarize, validate


def series():
    for first_nice in (0, 19):
        for delay in (550, 680):
            for pair, mode in enumerate(ORDER, 1):
                cpu = 3 if pair <= 3 else 8
                other = 11 - cpu if mode == "separate" else cpu
                p = dict(pair=pair, mode=mode, capture_cpu=cpu, encoder_cpu=None if mode == "idle" else other,
                         frames=None if mode == "idle" else 22)
                phase = dict(visible=40, edges=39, absent=0, xruns=0)
                weak = dict(left=[0, 0, 0], right=[0, 0, 1])
                w = dict(elapsed_ns=delay*1_000_000, wait_ns=delay*(3000 if mode == "shared" else 1000),
                         cpu_ns=10, slices=9)
                a = dict(pressure=p, attempt=1, nice=first_nice, delay=delay, terminal=36000, saved_gap=10400,
                         worker=w, connected=[phase, phase.copy()], total_xruns=[0, 0], loss=[0, 0],
                         weak=dict(system=weak, microphone=deepcopy(weak)), skips=0, irregular=0, absent=59)
                b = deepcopy(a)
                b.update(attempt=2, nice=19-first_nice, delay=1230-delay)
                b["worker"].update(elapsed_ns=b["delay"]*1_000_000, wait_ns=b["delay"]*2000)
                yield [a, b]


class PressureControls(unittest.TestCase):
    def setUp(self):
        self.pairs = list(series())

    def test_mirrored_controls_are_matched_before_subtraction(self):
        row = self.pairs[2][0]
        row["loss"] = [100, 5]
        row["total_xruns"] = [2, 1]
        row["connected"][0]["xruns"] = 1
        row["weak"]["system"]["left"][0] = 1
        result = compare(read_pairs(map(json.dumps, reversed(self.pairs))))
        for nice in ("0", "19"):
            values = result[nice]
            self.assertEqual(values["shared_minus_separate"], dict(median_ms_per_s=1, positive=4))
            self.assertEqual(values["idle"]["takes"], 8)
        case = result["0"]["shared"]
        self.assertEqual(case["loss"], [100, 5])
        self.assertEqual(case["affected"], 1)
        self.assertEqual(case["xruns"], [1, 0])
        self.assertEqual(case["weak_before"], [1, 0])
        self.assertEqual(result["19"]["shared"]["loss"], [0, 0])

    def test_unobserved_counters_stay_unknown(self):
        first, second = self.pairs[0]
        first["skips"] = 39
        for phase in first["connected"]:
            phase.update(edges=0, xruns=None)
        validate(first)
        self.assertEqual(summarize([first])["xruns"], [None, None])
        self.assertEqual(summarize([first, second])["unknown_takes"], 1)
        first["connected"][1]["xruns"] = 0
        with self.assertRaises(ValueError):
            validate(first)

    def test_reject_partial_duplicate_and_mixed_pairs(self):
        first = self.pairs[0]
        for rows in (self.pairs[:-1], self.pairs+[first], [first[::-1], *self.pairs[1:]],
                     [[first[0], self.pairs[1][1]], *self.pairs[1:]]):
            with self.assertRaises(ValueError):
                compare(rows)
        self.pairs[1][0]["pressure"]["encoder_cpu"] = 7
        with self.assertRaises(ValueError):
            compare(self.pairs)

    def test_invalid_counters_and_terminal_bounds(self):
        row = self.pairs[2][0]
        for bad in (dict(row, loss=[-1, 0]), dict(row, saved_gap=500), dict(row, skips=True),
                    dict(row, pressure=dict(row["pressure"], frames=0)), dict(row, total_xruns=[0]),
                    dict(row, worker=dict(row["worker"], elapsed_ns=0))):
            with self.assertRaises(ValueError):
                validate(bad)
        row["terminal"], row["saved_gap"] = 46399, 1
        for source in row["weak"].values():
            source["right"] = [0, 0, 0]
        validate(row)
        row["weak"]["microphone"]["right"][1] = 1
        with self.assertRaises(ValueError):
            validate(row)

    def test_raw_notice_pair_requires_complete_input(self):
        raw = []
        for row in self.pairs[0]:
            tracks = [dict(phases=dict(connected=phase, disconnected=dict(absent=row["absent"])),
                           xruns=0, skipped_cycles=0, irregular=0) for phase in row["connected"]]
            schedule = dict(system=tracks[0], microphone=tracks[1], worker=dict(connected=row["worker"]))
            full = dict(row, schedule=schedule, system_loss=0, other_mic_loss=0,
                        gap_start=row["terminal"], delay_ms=row["delay"])
            raw.append("::notice::LITE "+json.dumps(full))
        self.assertEqual(list(read_pairs(raw)), [self.pairs[0]])
        for incomplete in (raw[:1], [raw[0], json.dumps(self.pairs[1])], ["unknown"]):
            with self.assertRaises(ValueError):
                list(read_pairs(incomplete))
