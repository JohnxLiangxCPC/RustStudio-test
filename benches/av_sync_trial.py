"""Check the sync verifier against known positive and negative MP4 replays."""

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import subprocess
import sys
import tempfile


@dataclass(frozen=True)
class Trial:
    name: str
    initial_ms: int
    final_ms: int
    segment: int
    local_shift: int
    absolute_ok: bool
    change_ok: bool
    platform: str = "windows"
    linux_edits: bool = False


# At t=4 s the unedited cut follows 188 complete AAC packets. The two
# markers in the next file both play 512 samples early on its local clock.
CASES = (
    Trial("aligned", 0, 0, 4, -512, True, True),
    Trial("windows-edit", -5, 0, 5, 0, True, True),
    Trial("pulse-across-edit", -5, 0, 5, 0, True, True, platform="macos"),
    # The Linux black frame shifts the first eligible cut to frame 121.
    Trial("linux-lead", 0, 0, 4, -960, True, True, platform="linux"),
    # With a five-second interval the delayed IDR and first flash coincide.
    Trial("linux-edited-crossing", -5, 0, 5, 0, True, True, platform="linux", linux_edits=True),
    Trial("linux-edited-lag", 100, 100, 5, 0, False, True, platform="linux", linux_edits=True),
    Trial("linux-edited-drift", -20, 30, 5, 0, True, False, platform="linux", linux_edits=True),
    Trial("fixed-lag", 100, 100, 4, -512, False, True),
    Trial("drift", -20, 30, 4, -512, True, False),
)


def check_result(case, result, status):
    expected_pass = case.absolute_ok and case.change_ok
    if status != int(not expected_pass) or result["within_limits"] is not expected_pass:
        raise ValueError("unexpected sync verdict")
    lead = int(case.platform == "linux")
    if (result["frames"], result["markers"], result["segments"],
            result["profile"]) != (360 + lead, 2, 3, "1080p30"):
        raise ValueError("unexpected replay layout")
    if case.linux_edits:
        edits = result["edits"]
        if ([(e["start"], e["frames"]) for e in edits] != [(0, 241600), (241600, 240000), (481600, 96000)]
                or [e["leading"] for e in edits] != [0, 3072 - 64, 3072 - 704]):
            raise ValueError("wrong Linux edit placement")
    for key, shift in (("presentation", case.local_shift), ("continuous_tracks", 0), ("continuous_aac", 0)):
        timing = result[key]
        flashes = [t + lead * 1600 for t in (240000, 336000)]
        if timing["flash_ticks"] != flashes or timing["within_limits"] is not expected_pass:
            raise ValueError("wrong flash times or clock verdict")
        for side in ("left", "right"):
            report = timing[side]
            offsets = report["offset_ticks"]
            expected = (case.initial_ms * 48 + shift, case.final_ms * 48 + shift)
            if len(offsets) != 2 or any(abs(a - b) > 12 for a, b in zip(expected, offsets)):
                raise ValueError("injected offset differs by more than 0.25 ms")
            if (report["within_80ms"] is not case.absolute_ok
                    or report["within_30ms_change"] is not case.change_ok):
                raise ValueError("incorrect sync failure reason")
    for side in ("left", "right"):
        shifts = [a - b for a, b in zip(result["continuous_tracks"][side]["offset_ticks"],
                                        result["continuous_aac"][side]["offset_ticks"])]
        if shifts != result["decoder_shift_ticks"][side]:
            raise ValueError("incorrect AAC decoder shift")


def trial(generator, case):
    with tempfile.TemporaryDirectory() as root:
        output = Path(root) / "trial"
        mode = {"linux": "--sync-linux", "macos": "--sync-edited", "windows": "--sync"}[case.platform]
        if case.name == "windows-edit":
            mode = "--sync-windows"
        elif case.linux_edits:
            mode = "--sync-linux-edited"
        subprocess.run([generator, output, "12", str(case.segment), mode,
                        str(case.initial_ms), str(case.final_ms)], timeout=60, check=True)
        # Exercise the actual user-facing exit code. An unrelated decoder
        # error must never count as a successfully rejected negative case.
        run = subprocess.run([
            sys.executable, "-B", Path(__file__).with_name("av_sync.py"), output,
            "--platform", case.platform, "--continuous-aac",
            *(["--aac-edits"] if case.linux_edits else []),
            "--seconds", "12", "--segment-seconds", str(case.segment),
        ], stdout=subprocess.PIPE, timeout=120)
        check_result(case, json.loads(run.stdout), run.returncode)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("generator", type=Path, help="path to the compiled segment_soak example")
    args = parser.parse_args()
    for case in CASES:
        trial(args.generator.resolve(), case)
        print(f"{case.name} matched both channels, clocks and expected verdict", flush=True)


if __name__ == "__main__":
    main()
