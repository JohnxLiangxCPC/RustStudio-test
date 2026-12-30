"""Control the 440 Hz detector during a synthetic system tone onset, without device routing."""
from array import array
import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile

from recording_content import (ALTERNATE_MIC, LEAD_IN, MARKER_LIMIT, ORIGINAL_MIC, SHORT,
                               marker_context)

START = 10*SHORT
LENGTH = 24*SHORT


def generate(hz, boundary, injected, phase_step=0):
    pcm = array("f")
    for i in range(LENGTH):
        phase = math.tau*i/48_000
        value = .125*math.sin(ALTERNATE_MIC*phase)
        if i >= START+boundary:
            value += .125*math.sin(hz*phase + phase_step*math.tau/12)
        if injected:
            value += .05*math.sin(ORIGINAL_MIC*phase)
        pcm.extend((value, value))
    return pcm


def roundtrip(pcm, path):
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-xerror"]
    raw = ["-f", "f32le", "-ar", "48000", "-ac", "2"]
    data = pcm[:]
    if sys.byteorder != "little":
        data.byteswap()
    subprocess.run([*cmd, *raw, "-i", "pipe:0", "-c:a", "aac", "-b:a", "192k", path],
                   input=data.tobytes(), check=True, timeout=15)
    data = array("f", subprocess.check_output([*cmd, "-i", path, *raw, "pipe:1"], timeout=15))
    if sys.byteorder != "little":
        data.byteswap()
    if not 0 <= len(data)-len(pcm) < 2*1024 or len(data) % 2:
        raise ValueError("unexpected AAC roundtrip length")
    return data[:len(pcm)]


def measure(pcm, hz):
    # FFmpeg has removed the M4A priming. Supply the analysis helper's lead-in.
    samples = array("f", [0])*(2*LEAD_IN)+pcm
    pairs = [marker_context(samples, START, side, LENGTH, system_hz=hz) for side in range(2)]
    for before, during, after in pairs:
        if before[1] >= MARKER_LIMIT or after[1] < .08 or min(before[2], during[2], after[2]) < .08:
            raise ValueError("unverified system onset or replacement microphone")
    return [max(ch[index][0] for ch in pairs) for index in range(3)]


def main():
    with tempfile.TemporaryDirectory() as folder:
        for hz in (660, 2640):
            for injected in (False, True):
                rows = []
                cases = [(pos, 0) for pos in (0, 120, 240, 360, 480)]
                if not injected:
                    cases.extend((240, step) for step in range(1, 12))
                for i, (pos, step) in enumerate(cases):
                    pcm = generate(hz, pos, injected, step)
                    decoded = roundtrip(pcm, Path(folder)/f"{hz}-{int(injected)}-{i}.m4a")
                    raw, aac = measure(pcm, hz), measure(decoded, hz)
                    if injected and min(*raw, *aac) < MARKER_LIMIT:
                        raise ValueError("missing positive control")
                    rows.append(dict(onset=pos, degrees=step*30, pcm=raw, aac=aac))
                print(json.dumps(dict(hz=hz, injected=injected, limit=MARKER_LIMIT, rows=rows),
                                 separators=(",", ":")), flush=True)


if __name__ == "__main__":
    main()
