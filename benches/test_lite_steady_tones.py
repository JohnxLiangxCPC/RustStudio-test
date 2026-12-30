import unittest

from lite_steady_tones import tone_path


class SteadyTones(unittest.TestCase):
    def setUp(self):
        self.text = ("Private tones: 3 windows, input and limited 025000\n"
                     "Private activity: 3 windows, system and microphone SSGGSS")
        self.returns = dict(system=dict(rows=[dict(start=480, frames=480, scope="matched", xruns=1),
                                             dict(start=480, frames=1, scope="matched", xruns=1)]),
                            microphone=dict(rows=[dict(start=480, frames=480, scope="outside")]))
        self.audio = dict(windows=3,
                          independent=dict(system=dict(left=[1, 2], right=[]), microphone=dict(left=[], right=[])),
                          continuous=dict(system=dict(left=[1], right=[0, 1]), microphone=dict(left=[1], right=[])))

    def test_each_speaker_has_one_first_weak_stage_and_repeated_xruns_count_once(self):
        result = tone_path(self.text, self.returns, self.audio, 1441)
        system = result["system"]
        self.assertEqual([system[k] for k in ("input", "limited", "mp4", "aac")], [1, 1, 2, 3])
        self.assertEqual([system[k] for k in ("aac_input", "aac_mix", "aac_decode", "mp4_only")], [1, 1, 1, 1])
        self.assertEqual((system["rise_window"], system["aac_partial_rise"]), (1, 2))
        self.assertEqual(result["microphone"]["aac_input"], 1)
        self.assertEqual(result["microphone"].get("aac_partial_rise", 0), 0)

    def test_clipping_excludes_trailing_partial_and_respects_half_open_start(self):
        self.returns["system"]["rows"] = [dict(start=-20, frames=500, scope="matched", xruns=1),
                                           dict(start=1440, frames=500, scope="matched", xruns=1)]
        result = tone_path(self.text, self.returns, self.audio, 1600)["system"]
        self.assertEqual((result["rise_window"], result["aac_partial_rise"]), (1, 0))

    def test_reject_repeated_or_truncated_windows(self):
        for n in (0, 960, 1920):
            with self.assertRaises(ValueError):
                tone_path(self.text, self.returns, self.audio, n)
        for values in ([1, 1], [2, 1], [-1], [3]):
            self.audio["continuous"]["system"]["left"] = values
            with self.assertRaises(ValueError):
                tone_path(self.text, self.returns, self.audio, 1440)
