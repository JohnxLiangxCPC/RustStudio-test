"""Verify one Windows input timeout and its successful replacement offline."""

import argparse
import json
from pathlib import Path
import re
import subprocess

from segment_tools import (DELIVERY_STALLS, check_mixed_tail, interrupted_audio, match_failure,
                           read_report, source_pictures)
from windows_segments import match_completion, verify

STALL = {key: DELIVERY_STALLS[key] for key in ("screen", "microphone")}
BUDGET = re.compile(
    r"Windows recovery: source=(screen|microphone) profile=(720p30|1080p30) "
    r"total_seconds=([1-9][0-9]{0,9}) segment_seconds=([1-9][0-9]{0,9}) "
    r"submitted_frames=([1-9][0-9]{0,9}) published_frames=(0|[1-9][0-9]{0,9}) "
    r"unpublished_frames=(0|[1-9][0-9]{0,9}) remaining_seconds=([1-9][0-9]{0,9}) "
    r"microphone=(default|original)")


def one(lines, prefix):
    matches = [line for line in lines if line.startswith(prefix)]
    if len(matches) != 1:
        raise ValueError(f"Expected one {prefix} line")
    return matches[0]


def budget(diagnostics, same_microphone=False):
    lines = diagnostics.splitlines()
    interrupted = one(lines, "Recording interrupted")
    row = one(lines, "Windows recovery")
    prompt = one(lines, "Retry after")
    done = one(lines, "Recovery completed")
    if (not lines.index(interrupted) < lines.index(row) < lines.index(prompt) < lines.index(done)
            or done != "Recovery completed separately. Counts cover only the new recording."
            or any(line.startswith(("Recording recovery cancelled", "Recording stopped early",
                                    "Encoder retry timeout", "Capture cleanup failed", "Encoder worker failed",
                                    "record-windows:", "Windows recording ")) for line in lines)):
        raise ValueError("Expected one completed input retry")
    match = BUDGET.fullmatch(row)
    if not match or interrupted != f"Recording interrupted: {STALL[match[1]]}":
        raise ValueError("Invalid Windows recovery source or counters")
    total, segment, submitted, published, unpublished, remaining = map(int, match.groups()[2:8])
    if (total > 0xffffffff // 30 or segment > 0xffffffff or not unpublished
            or published + unpublished != submitted
            or remaining != total - (submitted + 29) // 30):
        raise ValueError("Incorrect submitted count or remaining time")
    microphone = "original" if same_microphone else "default"
    if (microphone != match[9]
            or not prompt.startswith(f"Retry after {submitted} submitted frames, up to {remaining} s. ")
            or not prompt.endswith(f"Select a source again to record system audio and the {microphone} "
                                   "microphone, or cancel.")):
        raise ValueError("Retry prompt disagrees with the microphone or time budget")
    return dict(source=match[1], profile=match[2], total_seconds=total, segment_seconds=segment,
                submitted_frames=submitted, published_frames=published, unpublished_frames=unpublished,
                remaining_seconds=remaining, microphone=microphone)


def mp4_files(directory):
    files = [path for path in directory.iterdir() if path.suffix.lower() == ".mp4"]
    if any(path.is_symlink() or not path.is_file() for path in files):
        raise ValueError("Expected regular MP4 files")
    return files


def before_first_cut(files, diagnostics, profile):
    # An encoder waiting for its first packets can leave no file at all.
    # Never open a partial file or turn its byte length into a duration.
    lines = diagnostics.splitlines()
    partial = "00001.partial.mp4" if files else None
    expected = ["MP4 segment 1 incomplete while writing 00001.mp4. 00001.partial.mp4 may be unplayable."] if files else []
    if ([f.name for f in files] != ([partial] if partial else [])
            or not one(lines, "Recording directory:").removeprefix("Recording directory:").strip()
            or one(lines, "No MP4") != "No MP4 published."
            or any(line.startswith(("Published MP4", "Published video", "Could not ")) for line in lines)
            or [line for line in lines if line.startswith("MP4 segment")] != expected):
        raise ValueError("Expected an unpublished first attempt")
    result = dict(profile=profile, interrupted=True, frames=0, segments=0, partial=partial,
                  video_frames_by_file=[], audio_packets_by_file=[])
    result.update(source_pictures(diagnostics, result, platform="Windows", partial=True))
    result.update(interrupted_audio(diagnostics, result, "Windows"))
    return result


def verify_recovery(first, replacement, report, diagnostics, *, same_microphone=False,
                    check_seeks=False, allow_early_stop=False):
    info = budget(diagnostics, same_microphone)
    if first.is_symlink() or replacement.is_symlink():
        raise ValueError("Expected original recording directories")
    first, replacement = first.resolve(), replacement.resolve()
    if first == replacement:
        raise ValueError("Expected separate recording directories")
    # Paths in the text may be stale or private. Only inspect the supplied
    # directories. Check file identities even when names and lengths match.
    files = mp4_files(first) if first.exists() or info["published_frames"] else []
    identities = {(st.st_dev, st.st_ino) for st in (f.stat() for f in files)}
    for path in mp4_files(replacement):
        st = path.stat()
        if (st.st_dev, st.st_ino) in identities:
            raise ValueError("Replacement reuses an earlier MP4")
    options = dict(profile=info["profile"], check_seeks=check_seeks, include_video_counts=True,
                   include_audio_counts=True)
    if info["published_frames"]:
        before = verify(first, info["segment_seconds"], interrupted=True, **options)
        before.update(match_failure(diagnostics, before, platform="Windows"))
        if before.get("reported_partial_phase") != "writing":
            raise ValueError("Expected a writing interruption after the published prefix")
    else:
        before = before_first_cut(files, diagnostics, info["profile"])
    if (before["frames"] != info["published_frames"]
            or before.get("reported_source_pictures", {}).get("submitted") != info["submitted_frames"]):
        raise ValueError("Published or submitted frames disagree with the interruption")
    check_mixed_tail(before, before["frames"], info["submitted_frames"], info["profile"])
    if any(line.startswith(("Selection cancelled", "Stopped before", "Recording interrupted",
                            "Windows recovery", "Retry after")) for line in report.splitlines()):
        raise ValueError("Expected one successful replacement")
    saved = verify(replacement, info["segment_seconds"], **options)
    saved.update(match_completion(report, saved))
    limit = info["remaining_seconds"] * 30
    if not 0 < saved["frames"] <= limit or (saved["frames"] != limit and
            not (allow_early_stop and "reported_stop_us" in saved)):
        raise ValueError("Replacement duration exceeds or does not fill the remaining time")
    if "reported_source_pictures" not in saved:
        raise ValueError("Missing replacement source pictures")
    return dict(budget=info, interrupted=before, recovered=saved)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("first", type=Path)
    parser.add_argument("replacement", type=Path)
    parser.add_argument("--report", type=Path, required=True, help="record-windows stdout")
    parser.add_argument("--diagnostics", type=Path, required=True, help="record-windows stderr")
    parser.add_argument("--check-seeks", action="store_true")
    parser.add_argument("--same-microphone", action="store_true")
    parser.add_argument("--allow-early-stop", action="store_true",
                        help="accept a shorter replacement with explicit stop timing")
    args = parser.parse_args()
    try:
        data = verify_recovery(args.first, args.replacement, read_report(args.report), read_report(args.diagnostics),
                               same_microphone=args.same_microphone, check_seeks=args.check_seeks,
                               allow_early_stop=args.allow_early_stop)
    except (OSError, ValueError, subprocess.SubprocessError, KeyError):
        parser.exit(1, "Windows recovery verification failed. Check the two directories, reports and retry options.\n")
    print(json.dumps(data, allow_nan=False))


if __name__ == "__main__":
    main()
