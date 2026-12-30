"""Trace the original microphone marker through the two takes of a private Lite switch."""
import re

from recording_content import LEAD_IN, MARKER_LIMIT, ORIGINAL_MIC, SHORT, tone_level, tone_window


def _read(text, label, fields, alphabet, submitted):
    prefix = f"Private {label}: "
    rows = [line for line in text.splitlines() if line.startswith(prefix)]
    pattern = rf"{prefix}([1-9][0-9]{{0,3}}) windows, {fields} ([{alphabet}]{{2,12000}})"
    if (len(rows) != 1 or not (match := re.fullmatch(pattern, rows[0]))
            or int(match[1]) != submitted//SHORT or len(match[2]) != 2*(submitted//SHORT)):
        raise ValueError(f"inconsistent private {label} coverage for private recording")
    return match[2]


def read_trace(text, submitted):
    masks = _read(text, "tones", "input and limited", "0-9a-f", submitted)
    activity = _read(text, "activity", "system and microphone", "SZMG", submitted)
    return masks, activity


def original_marker(text, submitted, frames, separate, continuous):
    """Use only complete published windows. Bit 0 is left, bit 1 is right, set means present."""
    if (not SHORT <= frames <= submitted <= 60*48000 or len(separate) != len(continuous)
            or len(separate) != 2*((LEAD_IN+frames+1023)//1024)*1024):
        raise ValueError("invalid microphone marker coverage")
    masks, activity = read_trace(text, submitted)
    rows = []
    for i in range(frames//SHORT):
        # The Rust trace uses weak flags in the high two bits. Lower bits
        # refer to a fixed playback frequency and are irrelevant here.
        source, limited = (3 ^ (int(c, 16) >> 2) for c in masks[2*i:2*i+2])
        decoded = []
        for pcm in (separate, continuous):
            decoded.append(sum(1 << side for side in (0, 1)
                               if tone_level(tone_window(pcm, i*SHORT, side), ORIGINAL_MIC) >= MARKER_LIMIT))
        rows.append((source, limited, *decoded))
    # Only a short list of discrepancies is needed in CI. Always count all.
    changes = [[i*SHORT, *row, activity[2*i:2*i+2]] for i, row in enumerate(rows) if len(set(row)) != 1]
    totals = [[sum(bool(value & bit) for value in stage) for bit in (1, 2)] for stage in zip(*rows)]
    return dict(windows=len(rows), input=totals[0], limited=totals[1], mp4=totals[2], aac=totals[3],
                differences=len(changes), examples=changes[:6])


def check_input(measured, first):
    if first:
        if not all(measured["input"]):
            raise ValueError("missing original microphone input before switch")
    elif any(measured["input"]):
        raise ValueError("unexpected 440 Hz at microphone input after switch")
