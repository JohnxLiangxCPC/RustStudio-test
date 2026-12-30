import unittest

from audio_gaps import file_ranges
from linux_cut_audio import window_map


def cut(*starts, system=0, mic=0, both=0):
    return dict(profile="720p30", captured_frames=42, windows=140, audio_packets_by_file=[47, 21],
                reported_missing_frames=dict(system=system, microphone=mic, both=both),
                weak_bins=[dict(start=i, files=file_ranges([48128, 21504], 1600 + i, 480)) for i in starts])


class WindowMap(unittest.TestCase):
    def test_restart_even_when_strong(self):
        data = window_map(cut(), dict(ranges=[]))
        self.assertEqual(data["restart"], 46528)
        window, = data["windows"]
        self.assertEqual((window["start"], window["from_restart"], window["weak_indices"]),
                         (46080, -448, []))

    def test_distinct_decoders_and_partial_joint_loss(self):
        spans = [dict(start=46000, frames=160, system=dict(gaps=[0])),
                 dict(start=46160, frames=400, system=dict(gaps=[0]), microphone=dict(gaps=[])),
                 dict(start=46560, frames=110, microphone=dict(gaps=[1, 2]))]
        row = cut(46560, 46080, 46080, system=560, mic=510, both=400)
        data = window_map(row, dict(ranges=spans))
        a, b = data["windows"]
        self.assertEqual(a["weak_indices"], [1, 2])
        self.assertEqual(a["missing"], dict(system=480, microphone=400, both=400))
        self.assertEqual(a["parts"], [dict(range_index=0, frames=80), dict(range_index=1, frames=400)])
        self.assertEqual((b["from_restart"], b["weak_indices"]), (32, [0]))
        self.assertEqual(b["missing"], dict(system=0, microphone=110, both=0))
        self.assertEqual(data["ranges"][2]["microphone"]["gaps"], [1, 2])

    def test_weak_without_mix_loss_and_loss_without_weak(self):
        row = cut(0, system=200)
        data = window_map(row, dict(ranges=[dict(start=480, frames=200, system=dict(gaps=[]))]))
        self.assertEqual(data["windows"][0]["parts"], [])
        self.assertEqual(data["ranges"][0]["frames"], 200)

    def test_reject_incomplete_loss_history(self):
        span = dict(start=0, frames=1, system=dict(gaps=[]))
        for spans in (None, [], [span, span], [dict(span, start=67200)], [dict(span, frames=0)]):
            with self.assertRaises(ValueError):
                window_map(cut(system=1), dict(ranges=spans))

    def test_bad_aac_positions(self):
        row = cut(46080)
        row["weak_bins"][0]["files"].pop()
        for bad in (row, cut(1), cut(67200), dict(cut(), windows=141)):
            with self.assertRaises(ValueError):
                window_map(bad, dict(ranges=[]))
