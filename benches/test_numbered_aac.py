"""Validate decoded fixture amplitudes, exact cuts and one-time lead alignment."""
from copy import deepcopy
import math
from unittest import TestCase

from numbered_aac import LEAD_IN, RATE, levels, measure, verify


def sample(i, mic, system):
    return .03 + mic*math.cos(math.tau*440*i/RATE+.5) + system*math.sin(math.tau*660*i/RATE+.8)


def layout(start=448):
    data = dict(zero_reads=dict(runs=[dict(packet=4, mask=3, count=1, start=start)]))
    frames = 60*RATE
    files = [dict(audio_packets=2), dict(audio_packets=(frames+LEAD_IN+1023)//1024-2)]
    tracks = dict(system=dict(losses=[]), microphone=dict(losses=[dict(start=430, frames=55)]))
    return data, tracks, files, frames


class EncodedSilence(TestCase):
    def test_separate_nonorthogonal_tones_on_short_intervals(self):
        for n in (128, 256, 768):
            for mic, system in ((.1, .35), (.5, 0), (0, .3), (0, 0)):
                v = levels([sample(i, mic, system) for i in range(n)])
                self.assertAlmostEqual(v["system"], system, places=10)
                self.assertAlmostEqual(v["microphone"], mic, places=10)
        for samples in ([0]*127, [float("nan")]*128):
            with self.assertRaises(ValueError):
                levels(samples)

    def test_channels_and_single_lead_across_decoder_restart(self):
        data, tracks, _, _ = layout()
        pcm = [sample(i-LEAD_IN, mic, 0 if 448 <= i-LEAD_IN < 576 else .3)
               for i in range(3072) for mic in (.1, .5)]
        files = [dict(audio_packets=2), dict(audio_packets=1)]
        row, = measure(data, tracks, files, 1024, pcm)
        self.assertEqual([row[k]["restart_frames"] for k in ("before", "during", "after")], [0, 128, 128])
        self.assertEqual(row["during"]["missing"]["microphone"], 37)
        self.assertAlmostEqual(row["during"]["channels"][0]["system"], 0)
        self.assertAlmostEqual(row["during"]["channels"][1]["microphone"], .5)
        self.assertAlmostEqual(row["after"]["channels"][0]["system"], .3)
        with self.assertRaises(ValueError):
            measure(data, tracks, files, 1024, pcm[:-2])

    def test_replay_checks_boundaries_and_channels(self):
        data, tracks, files, frames = layout(0)
        data["aac_silence"] = measure(data, tracks, files, frames)
        row, = data["aac_silence"]
        self.assertIsNone(row["before"])
        for key in ("during", "after"):
            row[key]["channels"] = [dict(microphone=.1, system=.2, rms=.15)]*2
        take = dict(stage="profile", numbered_returns=data, packets=tracks, files=files)
        self.assertEqual(verify(take), [row])
        for key, value in (("start", False), ("frames", 129), ("channels", []), ("restart_frames", 4)):
            bad = deepcopy(take)
            bad["numbered_returns"]["aac_silence"][0]["during"][key] = value
            with self.assertRaises(ValueError):
                verify(bad)
