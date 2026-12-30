import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from audio_device_review import HOUR, RATE, review
from pulse_pairs import pulse_report


def fixture(seconds=3600):
    total = RATE*seconds
    line = (f"Input pulses: {seconds} pairs at 48000 Hz, system 24000..{total-24000}, "
            "mic minus system first -4, last 2, min -100, max 6, change 6 frames")
    row = dict(requested_seconds=seconds, mixed_frames=total, both_missing=0,
               pulses=pulse_report(line, seconds, total))
    for name in ("system", "microphone"):
        row[name] = dict(missing=0, expired=0, holes=0, underrun=0, resyncs=0,
                         clock=dict(mean_ppm=0.0, windows=seconds, elapsed_ticks=total,
                                    input_frames=total, outside_limit=0),
                         coverage=dict(accepted=total+480, measured=total, pending=480, interrupted=0))
    return row


class DeviceReview(unittest.TestCase):
    def test_completed_report_does_not_prove_hardware_origin(self):
        row = fixture()
        for origin in ("unknown", "synthetic"):
            self.assertFalse(review(row, origin)["physical_hour_for_review"])
        row["report_type"] = "offline_clock_replay"
        result = review(row, "physical")
        self.assertFalse(result["physical_hour_for_review"])
        self.assertIn("offline_replay", result["baseline"]["limitations"])

    def test_peak_change_can_exceed_signed_endpoint_change(self):
        result = review(fixture(), "physical")
        self.assertTrue(result["physical_hour_for_review"])
        pulses = result["baseline"]["pulses"]
        self.assertEqual((pulses["change_frames"], pulses["peak_change_frames"]), (6, 96))
        self.assertGreater(pulses["relative_ppm"], 0)

    def test_one_block_short_on_common_clock(self):
        row = fixture()
        row["mixed_frames"] = HOUR-480
        self.assertIn("short_mix", review(row, "physical")["baseline"]["limitations"])

    def test_incomplete_observations_are_not_clean_zeros(self):
        row = fixture()
        del row["pulses"], row["microphone"]["coverage"]
        row["microphone"]["clock"] = None
        result = review(row, "physical")
        self.assertFalse(result["physical_hour_for_review"])
        self.assertEqual(result["baseline"]["limitations"],
                         ["microphone_clock_unavailable", "microphone_coverage_unavailable", "no_pulse_comparison"])

    def test_count_shared_frames_once(self):
        row = fixture()
        row["system"].update(missing=100, holes=100)
        row["microphone"].update(missing=80, expired=80)
        row["both_missing"] = 60
        self.assertEqual(review(row, "physical")["baseline"]["any_missing"], 120)

    def test_corrupt_clock_loss_or_pulse_is_rejected(self):
        for key in ("pending", "ppm", "pulses", "mix", "bool", "loss", "joint", "interrupted"):
            row = fixture()
            if key == "pending":
                row["system"]["coverage"]["pending"] = 42
            elif key == "ppm":
                row["microphone"]["clock"]["mean_ppm"] = 10.0
            elif key == "pulses":
                row["pulses"]["change_frames"] = 0
            elif key == "mix":
                row["mixed_frames"] -= 1
            elif key == "bool":
                row["system"]["missing"] = False
            elif key == "loss":
                row["microphone"]["holes"] = 1
            elif key == "joint":
                row["both_missing"] = 1
            else:
                row["interrupted"] = True
            with self.subTest(key=key), self.assertRaises(ValueError):
                review(row, "physical")

    def test_cli_withholds_private_fields_and_rejects_duplicate_keys(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"private.json"
            cmd = [sys.executable, "-B", str(Path(__file__).with_name("audio_device_review.py")), str(path)]
            row = fixture()
            row["system"]["device"] = "PRIVATE"
            row["pulses"]["raw_log"] = "PRIVATE"
            path.write_text(json.dumps(row), encoding="utf-8")
            result = subprocess.run(cmd, text=True, capture_output=True)
            self.assertEqual(result.returncode, 1)
            self.assertEqual(json.loads(result.stdout)["declared_origin"], "unknown")
            self.assertNotIn("PRIVATE", result.stdout)
            path.write_text('{"both_missing":0,'+json.dumps(row)[1:], encoding="utf-8")
            result = subprocess.run(cmd, text=True, capture_output=True)
            self.assertEqual((result.returncode, result.stdout), (2, ""))
            self.assertNotIn(str(path), result.stderr)
