import unittest

from saved_player_order import NODES, compare, order_cases, period_cases
from test_saved_player_compare import take


def fixture():
    rows = []
    for i, first in order_cases():
        period, nice = period_cases()[i-1]
        slot = (i-1)//6
        owners, takes = [], []
        for index, lock in enumerate((first, not first)):
            owners.append(sorted(NODES) if lock else [])
            t = take(period, lock)
            # Twice the loss after reselection, half the loss with the lock.
            frames = (2 if index else 1) * (1 if lock else 2) * period
            t.update(holes=[frames, frames, frames], worker_cpus_at_open=2, worker_cpus_at_stop=2)
            t["decoded"].update(segments=5, pictures=123, windows=410)
            t["sample"].update(observed_ns=3360000000)
            takes.append(t)
        rows.append(dict(stage="complete", load_case=i, save_player=period, encoder_nice=nice,
                         server_slot=slot, encoder_slot=slot, hold_first=first, owners=owners+[[]], takes=takes))
    return rows


class OrderedSaves(unittest.TestCase):
    def test_steady_and_repeat_changes_are_separate(self):
        result = compare(fixture())
        self.assertEqual(len(result["groups"]), 16)
        self.assertEqual(len(result["comparisons"]), 4)
        for block in result["comparisons"].values():
            self.assertEqual(block["off_to_on"]["either"], {"lower": 4})
            self.assertEqual(block["first_to_second"]["either"], {"higher": 4})
            self.assertEqual(block["off_to_on"]["capture_wait_ns"], {"same": 4})

    def test_compare_exact_rates_and_wait_durations(self):
        rows = fixture()
        first = rows[0]["takes"][0]
        self.assertIs(first["steady_requested"], True)
        first["sample"]["observed_ns"] += 1
        first["recording_worker"]["elapsed_ns"] -= 1
        block = compare(rows)["comparisons"]["256-nice0"]["off_to_on"]
        self.assertEqual(block["server_wait_ns"], {"lower": 1, "same": 3})
        self.assertEqual(block["recording_wait_ns"], {"higher": 1, "same": 3})

    def test_all_four_aac_cut_positions(self):
        rows = fixture()
        decoded = rows[0]["takes"][0]["decoded"]
        # First packet offsets from the mixed timeline: 46528, 94656, 142784 and 190912.
        indices = [95, 96, 99, 100, 197, 200, 297, 300, 397, 400]
        decoded["tone_path"]["independent"]["system"]["left"] = indices
        decoded["weak"]["independent"][0][0] = len(indices)
        result = compare(rows)["groups"]["256-nice0-take1-on"]
        self.assertEqual(result["independent_only"], 10)
        self.assertEqual(result["independent_only_near_cut"], 5)
        self.assertEqual([result[f"independent_only_cut{i}"] for i in range(1, 5)], [2, 1, 1, 1])

    def test_reject_incomplete_swapped_or_short(self):
        rows = fixture()
        for bad in (rows[1:], rows+[rows[-1]], rows[1::-1]+rows[2:]):
            with self.assertRaises(ValueError):
                compare(bad)
        for update in (dict(hold_first=1), dict(owners=[[], sorted(NODES), []]), dict(encoder_slot=1)):
            with self.assertRaises(ValueError):
                compare([rows[0] | update, *rows[1:]])
        for key, value in (("steady_requested", False), ("worker_cpus_at_stop", 1)):
            rows = fixture()
            rows[0]["takes"][0][key] = value
            with self.assertRaises(ValueError):
                compare(rows)
        for key, field, value in (("sample", "observed_ns", 360000000), ("decoded", "pictures", 122),
                                  ("decoded", "segments", 2)):
            rows = fixture()
            rows[0]["takes"][0][key][field] = value
            with self.assertRaises(ValueError):
                compare(rows)
