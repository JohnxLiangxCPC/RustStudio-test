import unittest

from saved_player_compare import MODES, NODES, ROUTES, SIDES, compare, measure, period_cases


def take(period, locked):
    paths = {m: {r: {k: [] for k in SIDES} for r in ROUTES} for m in MODES}
    weak = {m: [[0, 0], [0, 0]] for m in MODES}
    return dict(holes=[48, 96, 24], packets=[str(period)] * 2, encoder_progress=25, steady_requested=locked,
                decoded=dict(segments=2, pictures=33, windows=110, weak=weak, tone_path=paths),
                sample=dict(observed_ns=360000000, cycles=42, repeated=1,
                            xruns=dict(system=0, mic=1, background=4), server_wait_ns=5, capture_wait_ns=2),
                recording_worker=dict(wait_ns=40, elapsed_ns=1000000000))


def fixture():
    return [dict(stage="complete", load_case=i+1, server_slot=i//6, encoder_slot=i//6,
                 encoder_nice=nice, save_player=period, owners=[[], sorted(NODES), []],
                 takes=[take(period, lock) for lock in (False, True)])
            for i, (period, nice) in enumerate(period_cases())]


class SavedComparison(unittest.TestCase):
    def test_overlap_and_duration(self):
        rows = fixture()
        for row in rows:
            if row["save_player"] == 256:
                for recording in row["takes"]:
                    recording["decoded"].update(pictures=36, windows=120)
        summary = compare(rows)
        self.assertEqual(summary["totals"][128]["either"], 120*8)
        self.assertEqual(summary["changes"]["128-256"]["system"], {"lower": 8})
        self.assertEqual(summary["changes"]["256-512"]["either"], {"higher": 8})
        self.assertEqual(summary["changes"]["128-512"]["continuous_microphone"], {"same": 8})

    def test_speakers_and_aac_restart(self):
        t = take(128, False)
        d = t["decoded"]
        d["weak"]["independent"][0] = [4, 1]
        d["tone_path"]["independent"]["system"].update(left=[95, 96, 99, 100], right=[96])
        d["weak"]["continuous"][0] = [1, 1]
        d["tone_path"]["continuous"]["system"].update(left=[94], right=[96])
        result = measure(t, 128, False)
        self.assertEqual(result["independent_system"], 4)
        self.assertEqual(result["independent_system_both"], 1)
        self.assertEqual(result["continuous_system"], 2)
        self.assertEqual(result["independent_only"], 4)
        self.assertEqual(result["independent_only_near_cut"], 2)
        self.assertEqual(result["continuous_only"], 1)
        self.assertEqual(result["continuous_only_near_cut"], 0)

    def test_thirty_cuts_use_the_cumulative_endpoint(self):
        t = take(512, True)
        d = t["decoded"]
        d.update(segments=31, pictures=903, windows=3010)
        # The first complete packet in file 31 starts at frame 1439168 of the mix.
        d["tone_path"]["independent"]["system"]["left"] = [2997, 2998, 2999, 3000, 3001]
        d["weak"]["independent"][0][0] = 5
        result = measure(t, 512, True, full_hd=True)
        self.assertEqual(result["independent_only_cut30"], 3)
        self.assertEqual(result["independent_only_near_cut"], 3)
        d["segments"] = 30
        with self.assertRaises(ValueError):
            measure(t, 512, True, full_hd=True)

    def test_reject_unmatched_cases(self):
        rows = fixture()
        for bad in (rows[:-1], rows[::-1], rows + rows[:1]):
            with self.assertRaises(ValueError):
                compare(bad)
        for update in (dict(encoder_nice=10), dict(owners=[]), dict(server_slot=1), dict(encoder_slot=False),
                       dict(save_player=512), dict(takes=[take(128, True)]*2)):
            with self.assertRaises(ValueError):
                compare([rows[0] | update, *rows[1:]])

    def test_reject_unreliable_data(self):
        for update in (dict(holes=[20, 5, 10]), dict(holes=[50000, 50000, 0]), dict(packets=["128", "256"]),
                       dict(encoder_progress=0), dict(steady_requested=0)):
            with self.assertRaises(ValueError):
                measure(take(128, False) | update, 128, False)
        for bad in ([1], [110], [1, 1], [-1], [False], [2, 1]):
            t = take(128, False)
            t["decoded"]["tone_path"]["continuous"]["microphone"]["right"] = bad
            with self.assertRaises(ValueError):
                measure(t, 128, False)
