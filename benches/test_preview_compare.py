import unittest

from preview_compare import ROLES, cases, label, period_cases, rate_change, summarize


def fixture(loaded=False, fixed=False):
    result = []
    order = cases() if loaded else [(flag, None) for flag in (False, True, True, False)]
    if fixed:
        loaded = True
        order = [(False, nice) for _, nice in period_cases()]
    for i, (remove, nice) in enumerate(order):
        row = dict(stage="complete", observe_preview=True, pauses=[], preview_restart=remove, request=960,
                   owners=[sorted([ROLES["mic"], ROLES["system"]]), []] * 2, previews=[])
        if loaded:
            slot = i // (len(order) // 2)
            row.update(load_case=i+1, encoder_nice=nice, encoder_slot=slot, server_slot=slot)
        periods = (128, 512 if remove else 128)
        if fixed:
            row["extra_period"] = period_cases()[i][0]
            periods = (row["extra_period"],) * 2
        for period in periods:
            counters = dict(xruns={k: [0, 0] for k in ROLES},
                            runnable_wait_ns=dict(server=[3_000_000, 4_000_000], capture=[0, 300]))
            windows = [dict(**counters, missing=[0, 0], end_ns=i*20_000_000) for i in range(1, 121)]
            windows[0]["missing"] = [128, 0]
            item = dict(**counters, period=period, readings=121, elapsed_ns=2_400_000_000, repeated_stamps=0,
                        initial_missing=[0, 128], last_missing=[128, 128], missing=[128, 0], intervals=windows)
            if loaded:
                item["encoder_progress"] = 80
            if fixed:
                item["background_xruns"] = [0, 1]
            row["previews"].append(item)
        result.append(row)
    return result


class Comparison(unittest.TestCase):
    def test_compare_with_player_still_active(self):
        rows = fixture(fixed=True)
        for row in rows:
            if row["extra_period"] == 512:
                for p in row["previews"]:
                    p["missing"] = [0, 0]
                    p["last_missing"] = [0, 128]
                    p["intervals"][0]["missing"] = [0, 0]
        result = summarize(rows, loaded=False, fixed_player=True)
        self.assertEqual(len(result["groups"]), 12)
        self.assertEqual(result["groups"]["initial-128-nice0"]["missing_ms_per_second"], [1.111, 0])
        self.assertEqual(result["matched_rates"]["128-256"]["system"], {"same": 8})
        self.assertEqual(result["matched_rates"]["256-512"], {"system": {"lower": 8}, "mic": {"same": 8}})

    def test_equal_counts_can_mean_different_rates(self):
        first = dict(missing=[2, 0], elapsed_ns=10**10)
        second = dict(missing=[2, 0], elapsed_ns=10**10 + 1)
        self.assertEqual(rate_change(first, second, 0), "lower")
        self.assertEqual(rate_change(second, first, 0), "higher")
        self.assertEqual(rate_change(first, second, 1), "same")

    def test_reject_incomplete_or_mixed_period_runs(self):
        rows = fixture(fixed=True)
        with self.assertRaises(ValueError):
            summarize(rows, loaded=True)
        for bad in (dict(extra_period=256), dict(server_slot=1), dict(preview_restart=True),
                    dict(encoder_nice=10), dict(encoder_slot=False)):
            with self.assertRaises(ValueError):
                summarize([rows[0] | bad, *rows[1:]], loaded=False, fixed_player=True)
        for bad in (dict(period=256), dict(background_xruns=None), dict(background_xruns=[3, 1])):
            row = rows[0] | {"previews": [rows[0]["previews"][0] | bad, rows[0]["previews"][1]]}
            with self.assertRaises(ValueError):
                summarize([row, *rows[1:]], loaded=False, fixed_player=True)

    def test_threshold_and_unknown(self):
        self.assertEqual(label([0, 0]), "no")
        self.assertEqual(label([0, 1]), "uncertain")
        self.assertEqual(label(None), "unavailable")
        self.assertEqual(label([0, 2_666_666], 128), "no")
        self.assertEqual(label([2_666_666, 2_666_667], 128), "uncertain")
        self.assertEqual(label([2_666_667, 2_666_667], 128), "yes")
        for value in ([2, 1], [-1, 0], [False, 0], None):
            with self.assertRaises(ValueError):
                label(value, 512)

    def test_separate_initial_and_reopened(self):
        groups = summarize(fixture(), loaded=False)
        self.assertEqual(groups["initial-128"]["missing"], [512, 0])
        self.assertEqual(groups["reopened-512"]["clear"]["windows"], 238)
        self.assertEqual(groups["reopened-512"]["loss"]["server"], {"no": 2})
        self.assertEqual(groups["reopened-128"]["loss"]["server"], {"yes": 2})

    def test_reject_bad_counters_and_totals(self):
        rows = fixture()
        item = rows[0]["previews"][0]
        for bad in (dict(last_missing=[0, 0]), dict(elapsed_ns=12), dict(period=512),
                    dict(readings=120), dict(xruns=item["xruns"] | {"mic": None})):
            rows[0]["previews"][0] = item | bad
            with self.assertRaises(ValueError):
                summarize(rows, loaded=False)
        rows[0]["previews"][0] = item
        item["intervals"][1]["end_ns"] = 1
        with self.assertRaisesRegex(ValueError, "reversed"):
            summarize(rows, loaded=False)

    def test_load_conditions(self):
        rows = fixture(True)
        groups = summarize(rows, loaded=True)
        self.assertEqual(groups["initial-128-nice0"]["encoder_progress"], 320)
        self.assertEqual(groups["reopened-512-nice10"]["missing"], [256, 0])
        for bad in (dict(server_slot=1), dict(encoder_nice=10), dict(preview_restart=True),
                    dict(pauses=[95]), dict(owners=[]), dict(request=1024)):
            with self.assertRaises(ValueError):
                summarize([rows[0] | bad, *rows[1:]], loaded=True)
        with self.assertRaises(ValueError):
            summarize(rows, loaded=False)
