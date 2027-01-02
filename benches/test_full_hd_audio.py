"""AAC coverage checks for precisely located Full HD mixer losses."""
from array import array
import math
from types import SimpleNamespace
import unittest

from full_hd_audio import LEAD_IN, SHORT, measure


def loss(start, frames):
    return dict(start=start, frames=frames, system=dict(gaps=[0]), microphone=dict(gaps=[1]))


class DecodedLosses(unittest.TestCase):
    def setUp(self):
        self.pcm = array("f", [0.0]) * (5*2048)

    def test_confirmed_stop_uses_joint_coverage_and_both_decoded_speakers(self):
        from full_hd_audio import pause_recovery

        start = 250
        frames = start+8*SHORT
        pcm = array("f", [0.0]) * (2*(LEAD_IN+start))
        for i in range(frames-start):
            value = sum(.2*math.sin(math.tau*hz*i/48000) for hz in (440, 660))
            pcm.extend([value, value])
        independent = pcm[:]
        base = 2*(LEAD_IN+start)
        independent[base+1:base+2*SHORT:2] = array("f", [0.0])*SHORT
        # Each input returns within a short interval. The joint 50 ms
        # stretch is interrupted again after system alone became stable.
        ranges = [dict(start=start-20, frames=40, system={}),
                  dict(start=start+30, frames=10, microphone={}),
                  dict(start=start+5*SHORT+20, frames=10, microphone={})]
        lengths = [LEAD_IN+start+2*SHORT, 6*SHORT]
        result = pause_recovery(start, frames, ranges, independent, pcm, [3, 3], lengths)
        self.assertEqual(result["mixer"], dict(system=20, microphone=None, both=None))
        self.assertEqual(result["independent"]["delay"]["both"], SHORT)
        self.assertEqual(result["continuous"]["delay"]["both"], 0)
        self.assertEqual([r["frames"] for r in result["independent"]["files"]], [SHORT, 4*SHORT])
        with self.assertRaises(ValueError):
            pause_recovery(start, frames, ranges[::-1], independent, pcm, [3, 3], lengths)

    def test_no_late_padding_confirmation_for_short_recovery(self):
        from full_hd_audio import pause_recovery

        result = pause_recovery(0, 5*SHORT-1, [], self.pcm, self.pcm, [5], None)
        self.assertIsNone(result["mixer"]["both"])
        self.assertIsNone(result["continuous"]["delay"]["both"])

    def test_compare_every_cut_even_without_mixer_loss(self):
        separate = self.pcm[:]
        separate[2*3072+1] = .25
        cuts = []
        self.assertEqual(measure(separate, self.pcm, [3, 2], 3400, [], cut_report=cuts), [])
        row, = cuts
        self.assertEqual((row["file"], row["start"], row["missing"]), (2, 1472, 0))
        self.assertEqual(row["before"]["max_difference"], 0)
        self.assertEqual(row["after"]["max_difference"], .25)
        self.assertEqual(row["first_1024"]["max_difference"], .25)

    def test_edited_cut_uses_presentation_excludes_tail_and_counts_shared_once(self):
        cuts = []
        separate = self.pcm[:10000]
        self.pcm[-1] = .5
        separate[2*2800] = .125
        losses = measure(separate, self.pcm, [3, 2], 3400, [loss(1100, 150), loss(2200, 80)],
                         presented=[2800, 2200], cut_report=cuts)
        row, = cuts
        self.assertEqual(row["start"], 1200)
        self.assertEqual(row["missing"], 150+24)
        self.assertEqual(row["after"]["max_difference"], .125)
        self.assertEqual(losses[0]["missing"]["restart_frames"], 50)
        self.assertEqual(losses[1]["missing"]["restart_frames"], 24)

    def test_edit_requires_correct_packet_history_and_coverage(self):
        from windows_segments import check_edit
        previous = SimpleNamespace(leading=0, padding=272, suffix=("a", "b", "c"))
        part = SimpleNamespace(leading=2800, packets=5, prefix=previous.suffix)
        self.assertEqual(check_edit(part, previous, linux_edits=True), 2)
        for field, value in [("prefix", ("a", "c", "b")), ("leading", 2801)]:
            bad = SimpleNamespace(**{**vars(part), field: value})
            with self.assertRaises(ValueError):
                check_edit(bad, previous, linux_edits=True)
        for lengths in ([5000], [2800, 2201], [3073, 1927], [2048, 2952]):
            with self.assertRaises(ValueError):
                measure(self.pcm[:10000], self.pcm, [3, 2], 3400, [], presented=lengths)

    def test_shift_only_verified_pause_and_keep_worker_interval(self):
        from full_hd_capture import checkpoints
        self.assertEqual(checkpoints(False, 0), (1, 58))
        self.assertEqual(checkpoints(True, 0), (1, 30, 58))
        self.assertEqual(checkpoints(True, 35), (1, 29.965, 58))
        self.assertEqual(checkpoints(True, 55), (1, 29.945, 58))
        for enabled, advance in [(False, 1), (True, -1), (True, 56), (True, True), (True, 1.5)]:
            with self.assertRaises(ValueError):
                checkpoints(enabled, advance)

    def test_recovery_can_straddle_end_of_restart_packet(self):
        # At frame 2256, 240 frames remain in the restarted decoder's first packet.
        row, = measure(self.pcm, self.pcm, [3, 2], 3400, [loss(2000, 256)])
        self.assertEqual(row["missing"]["restart_frames"], 256)
        self.assertEqual(row["after"]["restart_frames"], 240)

    def test_cut_inside_shared_loss_uses_one_lead_and_two_channels(self):
        # Three packets put the restart at mix frame 1472.
        for i in range(1344, 1600):
            pos = 2*(LEAD_IN+i)
            self.pcm[pos] = 0.25
            self.pcm[pos+1] = -0.5
        separate = self.pcm[:]
        for i in range(1472, 1600):
            separate[2*(LEAD_IN+i)] = 0
        row, = measure(separate, self.pcm, [3, 2], 3400, [loss(1344, 256)])
        self.assertEqual(row["inputs"], dict(system=[0], microphone=[1]))
        w = row["missing"]
        self.assertEqual(w["restart_frames"], 128)
        self.assertEqual(w["continuous"]["rms"], [0.25, 0.5])
        self.assertAlmostEqual(w["independent"]["rms"][0], math.sqrt(0.25**2/2))
        self.assertEqual(w["max_difference"], 0.25)
        self.assertEqual(row["before"]["restart_frames"], 0)
        self.assertEqual(row["after"]["restart_frames"], SHORT)

    def test_shared_empty_suffix_and_unmarked_prefix_decode_across_an_edit(self):
        gap = dict(start=1344, frames=256, empty="positioned", empty_span=dict(offset=128, frames=128))
        tracks = dict(system=dict(gaps=[gap]), microphone=dict(gaps=[{}, gap]))
        separate = self.pcm[:10000]
        for i in range(1344, 1600):
            p = 2*(LEAD_IN+i)
            self.pcm[p] = .25 if i < 1472 else .5
            separate[p] = .25 if i < 1472 else 0
            separate[p+1] = self.pcm[p+1] = -.125

        def read():
            row, = measure(separate, self.pcm, [3, 2], 3400, [loss(1344, 256)],
                           presented=[3000, 2000], tracks=tracks)
            return row

        row = read()
        self.assertIsNone(row["buffered_holes"])
        self.assertTrue(all(w["buffered_holes"] is None for w in row["empty_windows"]))
        tracks["buffered_holes"] = []
        self.assertEqual(read()["buffered_holes"], 0)
        tracks["buffered_holes"] = [dict(start=1400, frames=200)]
        row = read()
        a, b = row["empty_windows"]
        self.assertEqual((row["buffered_holes"], a["buffered_holes"], b["buffered_holes"]), (200, 72, 128))
        self.assertEqual([(x["marked"], x["start"], x["frames"], x["restart_frames"]) for x in (a, b)],
                         [("neither", 1344, 128, 72), ("both", 1472, 128, 128)])
        self.assertEqual(a["continuous"]["rms"], [.25, .125])
        self.assertEqual(b["independent"]["rms"], [0, .125])
        self.assertEqual(b["continuous"]["rms"], [.5, .125])
        self.assertEqual((a["max_difference"], b["max_difference"]), (0, .5))
        self.assertEqual(row["missing"]["restart_frames"], 200)
        self.assertAlmostEqual(row["missing"]["continuous"]["rms"][0]**2, (.25**2+.5**2)/2)
        tracks["system"]["gaps"][0] = dict(gap, empty_span=dict(offset=64, frames=128))
        self.assertEqual([x["marked"] for x in read()["empty_windows"]],
                         ["neither", "system_only", "both", "microphone_only"])
        tracks["system"]["gaps"][0] = dict(gap, empty="untraced")
        self.assertNotIn("empty_windows", read())

    def test_never_use_priming_padding_or_another_loss_as_reference(self):
        rows = [loss(0, 128), loss(128+SHORT-1, 128), loss(3400-128, 128)]
        a, b, c = measure(self.pcm, self.pcm, [3, 2], 3400, rows)
        self.assertIsNone(a["before"])
        self.assertIsNone(a["after"])
        self.assertIsNone(b["before"])
        self.assertIsNone(c["after"])
        self.assertEqual(c["before"]["independent"]["rms"], [0, 0])

    def test_individual_return_crosses_peer_loss_and_decoder_restart(self):
        # A 128-frame return for system is too short. Microphone continues
        # through both the next system loss and the segment cut at 1472.
        rows = [loss(1200, 64), loss(1264, 64), dict(start=1456, frames=128, system=dict(gaps=[1]))]
        separate = self.pcm[:]
        for i in range(SHORT):
            pos = 2*(LEAD_IN+1328+i)
            self.pcm[pos] = .12*math.sin(2*math.pi*440*i/48000)
            separate[pos+1] = self.pcm[pos]
        a, b, c = measure(separate, self.pcm, [3, 2], 3400, rows)
        self.assertNotIn("input_returns", a)
        self.assertIsNone(b["after"])
        self.assertEqual(list(b["input_returns"]), ["microphone"])
        m = b["input_returns"]["microphone"]
        self.assertEqual((m["peer_missing"], m["restart_frames"]), (128, 336))
        self.assertGreater(m["continuous"][0], .02)
        self.assertEqual(m["continuous"][1], 0)
        self.assertEqual(m["independent"], m["continuous"][::-1])
        self.assertEqual(c["input_returns"]["system"]["peer_missing"], 0)

    def test_decode_checks_individual_lengths_including_tail(self):
        returns = [dict(end=128, continuous=480), dict(end=3400, continuous=0)]
        tracks = dict(system=dict(mix_returns=returns), microphone=dict(mix_returns=[]))
        rows = [dict(start=a, frames=b-a, system=dict(gaps=[])) for a, b in [(0, 128), (608, 3400)]]
        a, b = measure(self.pcm, self.pcm, [5], 3400, rows, tracks=tracks)
        self.assertEqual(a["input_returns"]["system"]["continuous"], [0, 0])
        self.assertNotIn("input_returns", b)
        returns[0]["continuous"] -= 1
        with self.assertRaisesRegex(ValueError, "mixer coverage"):
            measure(self.pcm, self.pcm, [5], 3400, rows, tracks=tracks)

    def test_both_tones_after_gap_on_both_speakers(self):
        for i in range(SHORT):
            value = sum(.12*math.sin(2*math.pi*hz*i/48000) for hz in (440, 660))
            j = 2*(LEAD_IN+128+i)
            self.pcm[j] = self.pcm[j+1] = value
        a, b = measure(self.pcm, self.pcm, [5], 3400, [loss(0, 128), loss(128+SHORT, 1)])
        self.assertEqual(a["after"], b["before"])
        for side in ("left", "right"):
            self.assertEqual(a["after"]["continuous"]["tones"][side], dict(system="1", microphone="1"))

    def test_reject_invalid_lengths_overlaps_and_nonfinite_samples(self):
        for counts, ranges in [([4], []), ([5], [loss(3399, 2)]), ([5], [loss(0, 2), loss(1, 4)])]:
            with self.assertRaises(ValueError):
                measure(self.pcm, self.pcm, counts, 3400, ranges)
        with self.assertRaises(ValueError):
            measure(self.pcm[:-1], self.pcm, [5], 3400, [])
        self.pcm[2*LEAD_IN] = float("nan")
        with self.assertRaisesRegex(ValueError, "nonfinite"):
            measure(self.pcm, self.pcm, [5], 3400, [loss(0, 1)])
