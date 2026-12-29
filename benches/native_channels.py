"""Verify a generated VisualOn AAC track in RustStudio MP4 segments and FLV."""
import json
from pathlib import Path
import subprocess as sp
import sys

from channel_mix import BLOCK, ROUTES, amplitudes, compare

LEAD = 1600
BLOCKS = 350
PACKETS = (LEAD + BLOCKS * BLOCK + 1023) // 1024


def read(path):
    def run(*args):
        return sp.check_output(args, timeout=30, stderr=sp.DEVNULL)

    # Compare elementary payloads without including container headers.
    probe = json.loads(run("ffprobe", "-v", "error", "-select_streams", "a:0",
                           "-show_entries", "packet=data_hash:stream=codec_name,sample_rate,channels",
                           "-show_data_hash", "sha256", "-of", "json", path))
    stream, = probe["streams"]
    if stream["codec_name"] != "aac" or stream["channels"] != 2 or stream["sample_rate"] != "48000":
        raise ValueError("unexpected native track")
    hashes = [pkt["data_hash"] for pkt in probe["packets"]]
    pcm = run("ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", path,
              "-map", "0:a:0", "-f", "f32le", "-", "-map", "0:v:0", "-f", "null", "-")
    if not hashes or len(pcm) != len(hashes) * 1024 * 8:
        raise ValueError("unexpected native decoder length")
    return hashes, pcm


def verify(directory, row):
    index = row["trial"]
    cut = None if index == 0 else ROUTES[(index - 1) // 2]
    sustained = index > 0 and index % 2 == 0
    row.update(channel=cut, sustained=sustained, stage="inventory")
    files = sorted(directory.glob("*.mp4"))
    if [p.name for p in files] != [f"{n:05}.mp4" for n in range(1, 5)]:
        raise ValueError("unexpected MP4 segments")
    row["stage"] = "packets"
    shared, continuous = read(directory / "shared.flv")
    pieces = [read(p) for p in files]
    row["packets"] = [len(hashes) for hashes, _ in pieces]
    if len(shared) != PACKETS or shared != [h for hashes, _ in pieces for h in hashes]:
        raise ValueError("native AAC payload or order differs")
    row["stage"] = "continuous"
    start = 92 if index <= 4 else 192
    end = BLOCKS if sustained else start + 12
    raw = [[0 if start <= b < end and name == cut else 200000 for name in ROUTES]
           for b in range(BLOCKS)]
    # Only the first file has an encoder lead. Never realign individual cuts.
    decoded = amplitudes(continuous[8 * LEAD:], BLOCKS * BLOCK)
    compare(raw, decoded, row)
    row["stage"] = "segments"
    cold = amplitudes(b"".join(data for _, data in pieces)[8 * LEAD:], BLOCKS * BLOCK)
    boundaries = [(sum(row["packets"][:n]) * 1024 - LEAD) // BLOCK for n in range(1, 4)]
    if cut and not any(start < b < end for b in boundaries):
        raise ValueError("interruption did not cross a file boundary")
    row["cuts"] = boundaries
    # Report any cold decoder differences separately, including near a file cut.
    changes = [(b, side, cold[b][side] < 100000) for b in range(2, BLOCKS - 2) for side in range(4)
               if (cold[b][side] < 100000) != (decoded[b][side] < 100000)]
    row["cold"] = dict(changes=len(changes), blocks=sorted({b for b, _, _ in changes})[:12],
                       extra_weak=sum(weak for _, _, weak in changes))
    if any(not any(edge <= b <= edge + 3 for edge in boundaries) for b, _, _ in changes):
        raise ValueError("unexpected change away from an independent decoder start")
    row["stage"] = "complete"


if __name__ == "__main__":
    failures = 0
    for trial in range(9):
        record = dict(trial=trial)
        try:
            verify(Path(sys.argv[1]) / str(trial), record)
        except (OSError, ValueError, KeyError, sp.SubprocessError) as error:
            failures += 1
            record["error"] = str(error)[:140] if isinstance(error, ValueError) else type(error).__name__
        print("::notice::NATIVE " + json.dumps(record, separators=(",", ":")), flush=True)
    if failures:
        raise SystemExit(f"{failures} native trials failed")
