"""Guard sample positions and per-speaker matching across thirty edited cuts."""
from copy import deepcopy
import unittest

from saved_history_compare import compare
from test_saved_player_compare import NODES, measure, take


def recording(locked):
    item = take(512, locked)
    item["sample"].update(observed_ns=27_360_000_000)
    data = item["decoded"]
    data.update(pictures=903, windows=3010, segments=31)
    edits, cuts = [], []
    cold = deepcopy(data["tone_path"]["continuous"])
    for i in range(31):
        start = i*48000
        size = 48000 if i < 30 else 6400
        before = (start+1023)//1024
        end = (start+size+1023)//1024
        edits.append(dict(start=start, frames=size, leading=3072+start-before*1024 if i else 0,
                          padding=end*1024-start-size, audio_packets=end-before,
                          first_peak=.0001, peak=.0002, seeks=4 if i < 30 else 3))
        if i:
            cuts.append(dict(file=i+1, start=before*1024-1600, first_peak=.05, edited_peak=.0001,
                             rest_peak=.01, rms=.002, frames=(end*1024 if i < 30 else start+size)-before*1024))
    data.update(edits=edits, cold=dict(weak=cold, cuts=cuts))
    last = edits[-1]["leading"]
    item.update(presentation=dict(frames=1446400, seeks=123, peak=.0002, last=6400, last_window=[last, last+6400]),
                metrics=measure(item, 512, locked, full_hd=True))
    return item


def fixture():
    return [dict(stage="complete", load_case=4, server_slot=0, encoder_slot=0, encoder_nice=10,
                 save_player=512, owners=([sorted(NODES), []] if first else [[], sorted(NODES)])+[[]],
                 takes=[recording(first), recording(not first)], hold_first=first, full_hd_pair=True,
                 aac_edits=True) for first in (False, True)]


class Comparison(unittest.TestCase):
    def test_exact_tone_positions(self):
        rows = fixture()
        item = rows[0]["takes"][0]
        d = item["decoded"]
        d["cold"]["weak"]["system"].update(left=[95, 96, 97, 98], right=[97, 98])
        d["tone_path"]["continuous"]["system"]["left"] = [95]
        d["weak"]["continuous"][0][0] = 1
        d["tone_path"]["independent"]["system"]["left"] = [98, 101]
        d["weak"]["independent"][0][0] = 2
        item["metrics"] = measure(item, 512, False, full_hd=True)
        output = compare(rows)
        self.assertEqual(output["totals"]["system"],
                         dict(continuous=1, cold=4, edited=2, removed=3, removed_sides=4,
                              removed_near=3, removed_near_sides=4, cuts_affected=1,
                              added=1, added_sides=1, shared_extra=1, missing_reference=1))
        self.assertEqual([t["lower"] for t in output["takes"]], [30]*4)

    def test_bad_boundaries(self):
        for field, replacement in (("start", 48000), ("frames", 0), ("file", 3),
                                   ("first_peak", float("nan")), ("edited_peak", .001)):
            rows = fixture()
            rows[0]["takes"][0]["decoded"]["cold"]["cuts"][0][field] = replacement
            with self.assertRaises(ValueError):
                compare(rows)
        for field in ("leading", "padding", "seeks", "frames", "audio_packets"):
            rows = fixture()
            rows[1]["takes"][1]["decoded"]["edits"][-1][field] += 1
            with self.assertRaises(ValueError):
                compare(rows)

    def test_incomplete_and_mixed_trials(self):
        rows = fixture()
        for altered in (rows[::-1], rows[:1], rows*2, [rows[0] | dict(aac_edits=False), rows[1]]):
            with self.assertRaises(ValueError):
                compare(altered)
        rows[1]["takes"][1]["decoded"]["cold"]["weak"]["microphone"]["left"] = [3010]
        with self.assertRaises(ValueError):
            compare(rows)
