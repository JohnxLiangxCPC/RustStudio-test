import unittest

from audio_gaps import file_ranges
from linux_cut_audio import counter_groups, recovery_windows, window_map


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

    def test_rise_ownership_and_multiple_counts(self):
        events = [dict(end=i, delta=d, gaps=g) for i, d, g in
                  [(1, 1, []), (2, 2, [0]), (3, 1, [0, 1]), (4, 1, [1]), (5, 4, []), (7, 3, None)]]
        trace = dict(xruns=12, counter_timeline=dict(spans=[[1, 3], [2, 4]], changes=events))
        self.assertEqual(counter_groups(trace), dict(inside=4, following=4, elsewhere=1, unresolved=3))
        trace["counter_timeline"]["spans"].append(None)
        self.assertEqual(counter_groups(trace), dict(inside=4, following=0, elsewhere=0, unresolved=8))
        trace["xruns"] = 11
        with self.assertRaises(ValueError):
            counter_groups(trace)

    def test_recovery_stops_at_next_loss_and_restarts_on_local_aac_clock(self):
        import math
        from recording_content import LEAD_IN
        # The first recovery lasts only 479 frames, then an adjacent
        # source change extends the next outage to the AAC restart.
        data = dict(restart=46528, ranges=[dict(start=45500, frames=21),
                    dict(start=46000, frames=28), dict(start=46028, frames=500)])
        samples = [0.0] * (2 * (LEAD_IN + 46528))
        for n in range(67200 - 46528):
            sample = sum(0.1 * math.sin(2 * math.pi * f * n / 48000) for f in (440, 660))
            samples.extend([sample, sample])
        separate = samples.copy()
        separate[(LEAD_IN + 46528) * 2 + 1] = 0.25
        a, b = recovery_windows(cut(), data, dict(independent=separate, continuous=samples))
        self.assertEqual(a["available"], 479)
        self.assertIsNone(a["continuous"]["delay"]["both"])
        self.assertNotIn("peak_difference", a)
        self.assertEqual(b["from_restart"], 0)
        self.assertEqual(b["peak_difference"], [0, 0.25])
        for mode in ("independent", "continuous"):
            self.assertEqual(b[mode]["delay"], dict(system=0, microphone=0, both=0))
            self.assertEqual(b[mode]["files"], [dict(file="00002.mp4", start=0, frames=2400)])
