import unittest

from lite_steady_cuts import summarize
from pipewire_retry_recording import weak_positions


def sample(bins):
    segments = [dict(audio_packets=n) for n in (10, 9, 3)]
    audio = dict(windows=43)
    for mode in ("independent", "continuous"):
        audio[mode] = {name: dict(left=[], right=[]) for name in ("system", "microphone")}
    audio["independent"]["system"]["left"] = bins
    audio["continuous"]["microphone"]["right"] = [37]
    positions = weak_positions(audio, segments, set())
    return dict(weak_positions=positions, history={i: dict(weak_positions=positions) for i in range(4)})


class Restarts(unittest.TestCase):
    def test_boundary_replay_tracks_signed_offsets_and_new_speakers(self):
        from lite_steady_cuts import boundary_replay
        data = sample([17, 18, 37])
        data["segments"] = 3
        data["edits"] = []
        data["weak_positions"] = sample([19])["weak_positions"]
        for n, item in data["history"].items():
            item["cuts"] = [dict(file=i, first_peak=0.1, rest_peak=None) for i in (2, 3)]
            if n:
                item["weak_positions"] = sample([18] if n == 1 else [])["weak_positions"]
        result = boundary_replay(data)["boundary"]
        self.assertEqual(result["continuous"], 1)
        self.assertEqual(result["retained"], [3, 1, 0, 0, 0])
        self.assertEqual(result["added"], [0, 0, 0, 0, 1])
        self.assertEqual(result["overlapping"], 2)
        self.assertEqual(result["examples"][-1], [37, 3, -96, 384, 1, 0, 0, 0, 0])

    def test_boundary_replay_rejects_mismatched_continuous_reference_and_missing_cuts(self):
        from lite_steady_cuts import boundary_replay
        for kind in ("continuous", "cuts"):
            data = sample([])
            data["segments"] = 2
            for item in data["history"].values():
                item["cuts"] = [dict(file=2, first_peak=0, rest_peak=0)]
            if kind == "cuts":
                data["history"][1]["cuts"] = []
            else:
                data["history"][1]["weak_positions"] = []
            with self.assertRaises(ValueError):
                boundary_replay(data)

    def test_exact_and_straddling_cuts(self):
        result = summarize(sample([17, 18, 20, 21, 37]))["restart"]
        self.assertEqual(result["counts"], [[5, 3, 1]] * 4)
        self.assertEqual(result["rows"][:5], [
            [0, 17, 1, 0, 1, 0], [0, 18, 2, 480, 1, 0], [0, 20, 2, 64, 1, 0],
            [0, 21, 2, 0, 1, 0], [0, 37, 3, 384, 1, 8]])
        self.assertEqual(result["omitted"], 0)

    def test_counts_survive_bounded_detail(self):
        result = summarize(sample(list(range(43))))["restart"]
        self.assertEqual(result["omitted"], 140)
        self.assertEqual(result["counts"][-1], [43, 6, 1])

    def test_unmatched_replay(self):
        data = sample([1])
        data["weak_positions"] = []
        with self.assertRaises(ValueError):
            summarize(data)

    def test_replay_tracks_the_same_speaker_and_excludes_shared_weakness(self):
        from lite_steady_cuts import adjusted_replay
        data = sample([17, 18, 37])
        data["pictures"] = 12
        for depth, speakers in enumerate((["system_left", "microphone_right"],
                                          ["system_right", "microphone_right"], [], ["system_left"])):
            data["history"][depth]["weak_positions"] = [
                dict(p, independent=speakers if p["start"] == 37*480 else p["independent"])
                for p in data["history"][depth]["weak_positions"]]
        data["weak_positions"] = data["history"][0]["weak_positions"]
        for bad in (-1, 12, True):
            with self.assertRaises(ValueError):
                adjusted_replay(data, bad)
        result = adjusted_replay(data, 6)["restart"]["fresh_only"]
        self.assertEqual(result["weak_channels"], [3, 2, 2, 3])
        self.assertEqual(result["samples"][1], dict(
            bin=18, file=2, offset=0, restart=480, from_click=-960, masks=[1]*4))
        self.assertEqual(result["samples"][2], dict(
            bin=37, file=3, offset=0, restart=384, from_click=8160, masks=[1, 0, 0, 1]))

    def test_replay_bounds_only_example_rows(self):
        from lite_steady_cuts import adjusted_replay
        data = sample(list(range(43)))
        data["pictures"] = 12
        result = adjusted_replay(data, 0)["restart"]["fresh_only"]
        self.assertEqual(result["weak_channels"], [43]*4)
        self.assertEqual(len(result["samples"]), 12)
