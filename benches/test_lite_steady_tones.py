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

    def test_ambiguous_gap_on_mix_clock_and_separate_weak_stages(self):
        self.returns["system"]["rows"] = [dict(start=959, frames=1, scope="ambiguous")]
        result = tone_path(self.text, self.returns, self.audio, 1440)
        self.assertEqual(result["system"]["aac_by_gap"], {
            "outside": dict(windows=1, channels=1, partial=0, input=0, mix=1, decode=0),
            "ambiguous": dict(windows=1, channels=2, partial=2, input=1, mix=0, decode=1)})
        self.assertEqual(result["microphone"]["aac_by_gap"]["driver_outside"]["input"], 1)

    def test_native_speakers_use_their_own_clocks_and_retained_gap_reasons(self):
        self.returns["system"]["rows"] = [dict(start=480, frames=1, scope="irregular")]
        text = self.text+"\nPrivate native tones: 3 windows, system and microphone LR UUUUZHWPXXPP"
        result = tone_path(text, self.returns, self.audio, 1440)
        self.assertEqual(result["system"]["native"], dict(
            all=dict(U=2, Z=1, H=1, X=2), weak_input=dict(Z=1),
            weak_aac=dict(outside=dict(U=1), driver_irregular=dict(Z=1, H=1))))
        self.assertEqual(result["microphone"]["native"], dict(
            all=dict(U=2, W=1, P=3), weak_input=dict(W=1),
            weak_aac=dict(driver_outside=dict(W=1))))
        self.assertNotIn("native", tone_path(self.text, self.returns, self.audio, 1440)["system"])

    def test_reject_malformed_or_duplicate_native_traces(self):
        line = "\nPrivate native tones: 3 windows, system and microphone LR "+"P"*12
        for invalid in (line[:-1], line+"P", line[:-1]+"A", line+line, line.replace("3 windows", "2 windows")):
            with self.assertRaises(ValueError):
                tone_path(self.text+invalid, self.returns, self.audio, 1440)

    def test_overlapping_windows_count_once_and_omitted_gaps_prevent_negative_claims(self):
        self.returns["system"]["omitted"] = 1
        result = tone_path(self.text, self.returns, self.audio, 1440)["system"]
        self.assertEqual(result["aac_by_gap"]["multiple"]["channels"], 2)
        self.assertEqual(result["aac_by_gap"]["unresolved"]["channels"], 1)
        self.assertEqual(result["aac_partial_rise"], 2)

    def test_zero_weak_bins_and_half_open_packet_boundary(self):
        self.returns["system"]["rows"] = [dict(start=-1, frames=481, scope="matched", xruns=0),
                                           dict(start=480, frames=480, scope="matched", xruns=1)]
        self.audio["continuous"]["microphone"]["left"] = []
        result = tone_path(self.text, self.returns, self.audio, 1441)
        self.assertEqual(result["microphone"]["aac_by_gap"], {})
        self.assertEqual(result["system"]["aac_by_gap"]["flat"]["channels"], 1)
        self.assertEqual(result["system"]["aac_by_gap"]["rise"]["channels"], 2)

    def test_reject_repeated_or_truncated_windows(self):
        for n in (0, 960, 1920):
            with self.assertRaises(ValueError):
                tone_path(self.text, self.returns, self.audio, n)
        for values in ([1, 1], [2, 1], [-1], [3]):
            self.audio["continuous"]["system"]["left"] = values
            with self.assertRaises(ValueError):
                tone_path(self.text, self.returns, self.audio, 1440)
