import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from fixture_recovery import recovery
from fixture_repeat import pause_coverage
from test_fixture_repeat import recording


def paused(edited=True):
    t = recording()
    t.update(extra_encoder=False, extra_encoder_fps=None)
    t["audio_server_pause"] = dict(mix_interval=[656, 1040], requested_ms=8,
                                   observed_ns=8000000, confirmed_ticks=384, packet_offsets={})
    for name in ("system", "microphone"):
        for g in t["packets"][name]["gaps"]:
            g.update(driver_minus_raw_start=0, driver_minus_raw_end=0)
        t["audio_server_pause"]["packet_offsets"][name] = [[216, 88], [9816, 9688]]
    t["files"] = []
    carry = 0
    for frames in [300]*6+[1]:
        samples = 1600*frames
        packets = (samples-carry+1023)//1024
        row = dict(video_packets=frames, audio_packets=packets)
        if edited:
            row.update(presented=samples, leading=3072-carry if t["files"] else 0,
                       padding=carry+packets*1024-samples)
        t["files"].append(row)
        carry += packets*1024-samples
    q = dict(start=1040, checked_frames=48000, mixer=dict(system=88, microphone=88, both=88))
    for key in ("independent", "continuous"):
        q[key] = dict(delay=dict(system=0, microphone=0, both=0),
                      files=[dict(file="00001.mp4", start=2640, frames=2400)],
                      flags={k: dict(system="11111", microphone="11111") for k in ("left", "right")})
    t["aac_cuts"] = dict(edited=edited, pause_recovery=q)
    return t


class RecoveredTones(unittest.TestCase):
    def test_pause_load_requires_live_encoder_and_cpu_evidence(self):
        t = paused()
        t["audio_server_pause"]["encoder_cpu"] = dict(inner_ns=0, outer_ns=100)
        with self.assertRaises(ValueError):
            pause_coverage(t)
        t.update(extra_encoder=True, extra_encoder_fps=30,
                 priority=dict(encoder_nice=0, encoder_policy="other", capture_nice=0, frames=1710, cpu_ns=10000))
        self.assertEqual(pause_coverage(t)["encoder"], dict(fps=30, frames=1710, inner_ns=0, outer_ns=100))
        for changes in (dict(encoder_policy="batch"), dict(encoder_nice=10), dict(frames=0), dict(cpu_ns=0)):
            with self.assertRaises(ValueError):
                pause_coverage(dict(t, priority=t["priority"] | changes))
        for bad in (None, {}, dict(inner_ns=3, outer_ns=1), dict(inner_ns=-1, outer_ns=12)):
            t["audio_server_pause"]["encoder_cpu"] = bad
            with self.assertRaises(ValueError):
                pause_coverage(t)

    def test_tone_detection_does_not_exclude_an_88_frame_loss(self):
        for edited in (True, False):
            take = paused(edited)
            self.assertEqual(pause_coverage(take)["during"]["shared"], 40)
            result = recovery(take)
            self.assertEqual(result["mixer"]["both"], 88)
            for mode in ("independent", "continuous"):
                self.assertEqual(result[mode]["missing"], dict(system=88, microphone=88))

    def test_one_delayed_decoder_and_no_joint_window(self):
        t = paused()
        q = t["aac_cuts"]["pause_recovery"]
        r = q["continuous"]
        for side in r["flags"].values():
            side.update(system="011111", microphone="111111")
        r["delay"].update(system=480, both=480)
        r["files"][0]["start"] += 480
        self.assertEqual(recovery(t)["continuous"]["missing"]["system"], 0)
        for side in r["flags"].values():
            side.update(system="0"*100, microphone="1"*100)
        r.update(delay=dict(system=None, microphone=0, both=None), files=None)
        self.assertIsNone(recovery(t)["continuous"]["missing"])
        r["flags"]["left"]["microphone"] = "1"*99
        with self.assertRaises(ValueError):
            recovery(t)

    def test_aac_confirmation_straddles_cut_with_disjoint_input_losses(self):
        for edited, first in ((True, 400), (False, 656)):
            t = paused(edited)
            t["audio_server_pause"]["mix_interval"] = [477616, 478000]
            for name, a, b in (("system", 410, 420), ("microphone", 425, 600)):
                t["packets"][name]["mix_returns"] = [dict(start=478000+a, end=478000+b)]
            q = t["aac_cuts"]["pause_recovery"]
            q.update(start=478000, mixer=dict(system=420, microphone=600, both=600))
            for mode in ("independent", "continuous"):
                q[mode]["files"] = [dict(file="00001.mp4", start=479600, frames=first),
                                    dict(file="00002.mp4", start=0, frames=2400-first)]
            result = recovery(t)
            self.assertEqual(result["independent"]["missing"], dict(system=10, microphone=175))
            self.assertEqual(result["continuous"]["files"][0]["frames"], first)
            q["independent"]["files"][1]["start"] = False
            with self.assertRaisesRegex(ValueError, "presentation range"):
                recovery(t)

    def test_reject_shifted_reports(self):
        for field in ("mixer", "decoder", "range", "padding", "history", "anchor", "truncated"):
            t = paused()
            q = t["aac_cuts"]["pause_recovery"]
            r = q["independent"]
            if field == "mixer":
                q["mixer"]["both"] = 0
            elif field == "decoder":
                r["delay"]["system"] = False
            elif field == "range":
                r["files"][0]["start"] += 1
            elif field == "padding":
                t["files"][-1]["padding"] += 1
            elif field == "history":
                t["files"][1]["leading"] += 1
            elif field == "anchor":
                q["start"] -= 1
            else:
                q["checked_frames"] -= 1
            with self.subTest(field=field), self.assertRaises(ValueError):
                recovery(t)

    def test_saved_review_retains_failed_profile(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"take.json"
            path.write_text(json.dumps(paused()))
            cmd = [sys.executable, "-B", str(Path(__file__).with_name("fixture_repeat.py")), "--pause", str(path)]
            out = json.loads(subprocess.check_output(cmd))
            self.assertEqual(out["stage"], "profile")
            self.assertEqual(out["recovery"]["independent"]["missing"]["microphone"], 88)
