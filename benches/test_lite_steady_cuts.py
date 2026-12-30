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
