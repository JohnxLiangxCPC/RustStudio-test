"""Observe mpv playback clocks at both ends of edited five-minute recordings."""
import json
import math
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from linux_edit_lengths import layout


PROBE = """
local utils = require("mp.utils")
local function sample()
    local row = {}
    for _, key in ipairs({"audio-pts", "time-pos", "avsync"}) do
        row[key] = mp.get_property_number(key)
    end
    if row["time-pos"] then
        mp.msg.info("CLOCK " .. utils.format_json(row))
    end
end
mp.add_periodic_timer(0.01, sample)
"""


def report(rows):
    pairs = [(r["audio-pts"], r["time-pos"], r["avsync"]) for r in rows
             if all(k in r for k in ("audio-pts", "time-pos", "avsync"))]
    if not pairs or not all(math.isfinite(x) for pair in pairs for x in pair):
        raise ValueError(f"incomplete mpv clock observations ({len(rows)} polls, "
                         f"fields {sorted(set().union(*(set(r) for r in rows)))})")
    if pairs[-1][1]-pairs[0][1] < 0.5:
        raise ValueError("less than half a second of simultaneous readings")
    return dict(polls=len(rows), paired=len(pairs), first=list(pairs[0]), last=list(pairs[-1]),
                peak_avsync=max(abs(sync) for _, _, sync in pairs),
                peak_position_delta=max(abs(a-position) for a, position, _ in pairs))


def play(path, script, start):
    select = ["--length=1"] if start == 0 else [f"--start={start:.9f}", "--hr-seek=yes"]
    cmd = ["mpv", "--no-config", "--load-scripts=no", f"--script={script}",
           "--no-input-default-bindings", "--no-osc", "--input-terminal=no",
           "--no-msg-color", "--no-msg-module", "--msg-level=all=error,probe=info",
           "--ao=null", "--vo=null", "--hwdec=no", "--audio-samplerate=48000",
           *select, "--", str(path.resolve(strict=True))]
    result = subprocess.run(cmd, text=True, capture_output=True, timeout=15)
    if result.returncode:
        raise ValueError(f"mpv exit {result.returncode} {(result.stderr or result.stdout)[:160]}")
    return report([json.loads(line.split("CLOCK ", 1)[1]) for line in result.stdout.splitlines()
                   if "CLOCK " in line])


def verify(directory, seconds):
    files, edits = layout(directory, seconds)
    version = subprocess.check_output(["mpv", "--no-config", "--version"], text=True, timeout=10)
    results = []
    with TemporaryDirectory() as folder:
        script = Path(folder) / "probe.lua"
        script.write_text(PROBE)
        for path, edit in zip(files, edits, strict=True):
            if edit["frames"] < 96000:
                raise ValueError("overlapping observation windows")
            results.append(dict(**edit, head=play(path, script, 0),
                                tail=play(path, script, edit["frames"]/48000-1)))
    return dict(stage="complete", version=version.splitlines()[0], files=results)


if __name__ == "__main__":
    print(json.dumps(verify(Path(sys.argv[1]), int(sys.argv[2]))))
