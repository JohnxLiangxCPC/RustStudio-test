"""Exercise exact joins, tail limits, channel identity and the edited profile."""
from array import array
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from lite_fade_players import compare, locate_window, packet_window
from lite_overlay import fade_trial
from retry_edits import segment


class StudioPlayers(unittest.TestCase):
    def setUp(self):
        self.part = array("f", [0., 0.])*1040
        self.ref = self.part*2

    def check(self, parts):
        return compare(parts, 480, [1040, 1040], [1, 3], self.ref, self.ref)

    def test_extra_tail_is_not_inserted_at_the_next_cut(self):
        a = self.part+array("f", [1., -.5])
        b = self.part+array("f", [.25, 0.])*3
        row = self.check([a, b])
        self.assertEqual(row["extra"], [1, 3])
        self.assertEqual(row["final_offset"], 1)
        self.assertEqual((row["first_peak"], row["rest_peak"]), (0, 0))
        b[0], b[2079] = -.25, .5
        row = self.check([a, b])
        self.assertEqual((row["first_peak"], row["rest_peak"]), (.25, .5))
        self.assertEqual(row["vs_independent_peak"], .5)

    def test_incompatible_playback_retains_lengths_without_a_weak_window_score(self):
        from lite_fade_players import assess
        for extra in (-1, 1152):
            part = array("f", [0., 0.])*(1040+extra)
            result = assess([self.part, part], 480, [1040]*2, [0, 768], self.ref, self.ref)
            self.assertEqual(result["rejected"], [dict(file=2, extra=extra, limit=768)])
            self.assertNotIn("presented", result)
            self.assertNotIn("fresh", result)
        with self.assertRaises(ValueError):
            assess([self.part, self.part[:-1]], 480, [1040]*2, [0, 768], self.ref, self.ref)

    def test_locate_whole_edit_without_using_padding(self):
        signal = array("f", [1., -1., 0.5, 0.25])
        for shift in (0, 64, 128, 256, 384):
            raw = array("f", [0., 0.])*shift+signal+self.part
            self.assertEqual(locate_window(raw, signal),
                             dict(status="unique", prefix=shift, tail=1040))
            raw[2*shift+3] = 0.5
            self.assertEqual(locate_window(raw, signal), dict(status="unmatched"))

    def test_isolate_first_presented_packet_without_hiding_damage(self):
        signal = array("f", [1., -1.])*1500
        signal[-1] = .125
        for leading, cut in [(0, 1024), (2944, 128), (3072, 1024)]:
            raw = array("f", [.25, .25])*7+signal
            raw[2*(7+cut)-1] = -.5
            self.assertEqual(packet_window(raw, signal, leading), dict(
                status="suffix", prefix=7, tail=0, first_frames=cut, peak=.5, changed=1))
            raw[2*(7+cut)] = .5
            self.assertEqual(packet_window(raw, signal, leading), dict(status="unmatched"))

    def test_silence_right_channel_and_short_audio(self):
        self.assertEqual(locate_window(self.ref, self.part), dict(status="ambiguous"))
        self.assertEqual(locate_window(self.part, self.ref), dict(status="unmatched"))
        signal = array("f", [1., -1.])
        self.assertEqual(locate_window(array("f", [0., 1., -1., 0.]), signal),
                         dict(status="unmatched"))
        for bad in (self.part[:0], self.part[:-1], array("d", [0., 0.])):
            with self.assertRaises(ValueError):
                locate_window(bad, signal)

    def test_bad_stereo_alignment_and_missing_files_fail(self):
        for bad in (self.part[:-1], self.part[:-2], self.part+array("f", [0.])*4,
                    self.part+array("f", [0., float("nan")])):
            with self.assertRaises(ValueError):
                self.check([bad, self.part])
        with self.assertRaises(ValueError):
            self.check([self.part])
        with self.assertRaises(ValueError):
            compare([self.part]*2, 479, [1040]*2, [0]*2, self.ref, self.ref)

    def test_equal_totals_can_hide_a_different_speaker(self):
        with patch("lite_fade_players.weak", side_effect=[
                set(), {("left", "system", 0)}, {("right", "system", 0)}]):
            row = self.check([self.part]*2)
        self.assertEqual((row["presented"], row["lost"], row["added"]), (1, 1, 1))

    def test_full_hd_edit_must_match_requested_size_and_rate(self):
        part = SimpleNamespace(profile="1080p60", frames=60, leading=0, padding=128)
        with patch("retry_edits.inspect_packets", return_value=part), \
                patch("retry_edits.check_edit", return_value=47), \
                patch("retry_edits.seek_frames.check", return_value=[]):
            self.assertIs(segment(None, 60, None, expected_size=(1920, 1080))[0], part)
            for fps, size in [(30, (1920, 1080)), (60, (1280, 1080)), (60, None)]:
                with self.assertRaises(ValueError):
                    segment(None, fps, None, expected_size=size)

    def test_players_and_edits_require_a_replay(self):
        for flags in (dict(players=True), dict(edited=True), dict(players=1, replay=True)):
            with self.assertRaises(ValueError):
                fade_trial("lite", "portal", 512, 30, **flags)
