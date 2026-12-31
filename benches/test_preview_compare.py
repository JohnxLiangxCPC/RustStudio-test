import unittest

from preview_compare import ROLES, cases, label, summarize


def fixture(loaded=False):
    result = []
    order = cases() if loaded else [(flag, None) for flag in (False, True, True, False)]
    for i, (remove, nice) in enumerate(order):
        row = dict(stage="complete", observe_preview=True, pauses=[], preview_restart=remove, request=960,
                   owners=[sorted([ROLES["mic"], ROLES["system"]]), []] * 2, previews=[])
        if loaded:
            row.update(load_case=i+1, encoder_nice=nice, encoder_slot=i//4, server_slot=i//4)
        for period in (128, 512 if remove else 128):
            counters = dict(xruns={k: [0, 0] for k in ROLES},
                            runnable_wait_ns=dict(server=[3_000_000, 4_000_000], capture=[0, 300]))
            windows = [dict(**counters, missing=[0, 0], end_ns=i*20_000_000) for i in range(1, 121)]
            windows[0]["missing"] = [128, 0]
            item = dict(**counters, period=period, readings=121, elapsed_ns=2_400_000_000, repeated_stamps=0,
                        initial_missing=[0, 128], last_missing=[128, 128], missing=[128, 0], intervals=windows)
            if loaded:
                item["encoder_progress"] = 80
            row["previews"].append(item)
        result.append(row)
    return result


class Comparison(unittest.TestCase):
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
