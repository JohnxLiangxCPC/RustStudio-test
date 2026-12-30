"""Marker unit tests and opt-in live negative controls on a private PipeWire graph."""
import argparse
import json
import math
from pathlib import Path
import unittest
from unittest.mock import patch

from recording_content import LEAD_IN, MARKER_LIMIT, ORIGINAL_MIC, SHORT
from reselection_markers import MarkerFailure, classify, require_clean


class Attribution(unittest.TestCase):
    frames = 18*SHORT
    cut = 5*SHORT + 160

    def setUp(self):
        self.silent = [0.] * (2*(LEAD_IN+self.frames+1024))

    def signal(self, side, start, length=SHORT):
        samples = self.silent.copy()
        for n in range(length):
            samples[(LEAD_IN+start+n)*2+side] = .11*math.sin(math.tau*ORIGINAL_MIC*n/48000)
        return samples

    def test_reproduced_restart_still_fails_playback(self):
        cold = self.signal(0, self.cut, 1024)
        report = classify(cold, self.silent, cold, self.frames, [self.cut])
        self.assertEqual(report["left"]["decoder_restart"]["cut"], self.cut)
        self.assertEqual(report["right"], {})
        with self.assertRaisesRegex(MarkerFailure, "decoder_restart .* on left"):
            require_clean(report)

    def test_simulated_restart_does_not_fail_clean_presentation(self):
        cold = self.signal(1, self.cut)
        report = classify(self.silent, self.silent, cold, self.frames, [self.cut])
        self.assertIn("simulation_only", report["right"])
        require_clean(report)

    def test_actual_old_tone_on_either_channel_survives_history(self):
        for side, name in enumerate(("left", "right")):
            for start in (0, self.cut, self.frames-SHORT):
                signal = self.signal(side, start)
                report = classify(signal, signal, signal, self.frames, [self.cut])
                with self.assertRaisesRegex(MarkerFailure, "continuous .* on "+name):
                    require_clean(report)

    def test_continuous_signal_wins_even_if_playback_masks_it(self):
        cold = self.signal(0, self.cut)
        other = self.signal(1, self.frames-SHORT)
        report = classify(cold, other, cold, self.frames, [self.cut])
        self.assertIn("decoder_restart", report["left"])
        with self.assertRaisesRegex(MarkerFailure, "continuous .* on right"):
            require_clean(report)

    def test_unmatched_playback_or_outside_first_packet(self):
        for start, matched in ((self.cut, False), (self.cut+1024, True), (0, True)):
            signal = self.signal(1, start)
            report = classify(signal, self.silent, signal if matched else self.silent, self.frames, [self.cut])
            with self.assertRaisesRegex(MarkerFailure, "unexplained .* on right"):
                require_clean(report)

    def test_off_grid_end_and_packet_padding_are_distinct(self):
        frames = self.frames+SHORT//2
        tail = self.signal(0, frames-SHORT)
        report = classify(tail, tail, tail, frames, [self.cut])
        self.assertEqual(report["left"]["continuous"]["frame"], frames-SHORT)
        padding = self.signal(0, frames)
        self.assertEqual(classify(padding, padding, padding, frames, [self.cut])["left"], {})

    def test_equal_to_limit_fails(self):
        with patch("reselection_markers.tone_level", return_value=MARKER_LIMIT):
            report = classify(self.silent, self.silent, self.silent, self.frames, [self.cut])
        self.assertEqual(report["left"]["continuous"]["count"], 18)
        with self.assertRaises(MarkerFailure):
            require_clean(report)

    def test_incomplete_replay_or_invalid_cuts(self):
        for cuts in ([], [0], [self.frames], [self.cut, self.cut+1], [self.cut, 100]):
            with self.assertRaises(ValueError):
                classify(self.silent, self.silent, self.silent, self.frames, cuts)
        with self.assertRaises(ValueError):
            classify(self.silent, self.silent, self.silent[:-2049], self.frames, [self.cut])


def injected_trial(cli, portal, side, edited):
    """Require the specific, sustained reference failure for the injected side."""
    from pipewire_retry_recording import trial

    row = dict(manual_recovery="replace", aac_edits=edited, inject_old=side)
    try:
        trial(cli, portal, 30, row)
    except MarkerFailure:
        markers = row["restart"]["markers"]
        other = "right" if side == "left" else "left"
        count = markers[side].get("continuous", {}).get("count", 0)
        if (row["stage"] != "recovered-playback" or markers["windows"] != 300
                or count < 150 or "continuous" in markers[other]):
            raise
        row["detected"] = side
    else:
        raise AssertionError("recording with an old microphone marker passed validation")
    finally:
        print(json.dumps(row, allow_nan=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cli", type=Path)
    parser.add_argument("portal", type=Path)
    parser.add_argument("side", choices=("left", "right"))
    parser.add_argument("--aac-edits", action="store_true")
    args = parser.parse_args()
    injected_trial(args.cli.resolve(), args.portal.resolve(), args.side, args.aac_edits)
