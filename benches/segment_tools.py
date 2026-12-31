"""Common file and streaming helpers for independent MP4 checks."""

from contextlib import contextmanager
import re
import subprocess
import tempfile

from gst_trace import HARDWARE_TYPES
from audio_gaps import MAX_AUDIO_SEGMENTS, file_ranges, interrupted_coverage
from video_modes import MODES


# Display strings of the live DeliveryStall variants. Startup and encoder
# timeouts have different diagnostics and do not authorize an input retry.
DELIVERY_STALLS = {
    "screen": "Screen capture stopped delivering frames or idle notifications.",
    "microphone": "Microphone input timed out. Check the device and microphone access.",
    "playback": "System audio delivery timed out. Check the selected source and audio access.",
}


def is_idr(file, pos, size, *, expected_slices=None):
    """Confirm the actual length-prefixed AVC slices, even for unmarked IDRs."""
    end = pos + size
    picture = None
    slices = 0
    while pos < end:
        file.seek(pos)
        header = file.read(5)
        length = int.from_bytes(header[:4], "big")
        pos += 4 + length
        if len(header) != 5 or not length or pos > end or header[4] & 0x80:
            raise ValueError("Malformed AVC access unit")
        kind = header[4] & 31
        if kind in (1, 5):
            if picture is not None and picture != kind:
                raise ValueError("Conflicting AVC slices")
            picture = kind
            slices += 1
    if picture is None:
        raise ValueError("No AVC picture")
    if expected_slices is not None and slices != expected_slices:
        raise ValueError(f"Expected {expected_slices} AVC slices, got {slices}")
    return picture == 5


def read_report(path):
    # Windows PowerShell redirection uses UTF-16LE with BOM. PowerShell 7
    # and cmd.exe can write UTF-8, with or without its signature.
    with path.open("rb") as file:
        data = file.read(65537)
    if len(data) > 65536:
        raise ValueError("Expected at most 64 KiB from one recording")
    encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    return data.decode(encoding)


def encoder_retry(output, profile, platform, *, submitted=None, expected_codec=None):
    """Validate a single observation before drain, independent of later peak timings."""
    rows = [line for line in output.splitlines() if line.startswith("Encoder retry timeout")]
    if not rows:
        return None  # Earlier releases and intervals without a stable observation.
    capacity = {"Linux": 12, "Windows": 6}.get(platform)
    number = r"([0-9]{1,10})"
    duration = r"([0-9]{1,23}\.[0-9]{3})"
    match = re.fullmatch(
        rf"Encoder retry timeout: slot {number} waited {duration} ms, {number}/{capacity} frames pending, "
        rf"(?:active frame unavailable|frame {number} active for {duration} ms)", rows[0])
    if not capacity or len(rows) != 1 or not match:
        raise ValueError("invalid encoder retry observation")
    slot, pending = int(match[1]), int(match[3])
    if (not capacity <= slot <= 0xffffffff or pending > capacity
            or (submitted is not None and slot != submitted)):
        raise ValueError("encoder retry disagrees with the submitted prefix")

    reasons = re.findall(
        rf"(Linux|Windows) (software|hardware) encoder queue full at playout deadline\. "
        rf"(\w+) (\w+) missed the 100 ms playout limit by {duration} ms\.", output)
    if len(reasons) != 1:
        raise ValueError("expected one encoder queue deadline")
    system, kind, codec, mode, excess = reasons[0]
    if expected_codec is not None and codec != expected_codec:
        raise ValueError("encoder retry does not match requested codec")
    software = kind == "software" and codec == "Software"
    hardware = platform == "Linux" and kind == "hardware" and codec in HARDWARE_TYPES
    # Both durations end at the same instant. The first full send was
    # between the due time and the deadline, including both endpoints.
    wait_us = int(match[2].replace(".", ""))
    excess_us = int(excess.replace(".", ""))
    if (system != platform or mode != profile or not (software or hardware)
            or not -1 <= wait_us - excess_us <= 100_001):
        raise ValueError("inconsistent encoder retry timing or mode")
    result = dict(slot=slot, waited_ms=wait_us / 1000, pending=pending, capacity=capacity)
    if match[4] is not None:
        index = int(match[4])
        if index + 1 + pending != slot:
            raise ValueError("active worker frame disagrees with pending count")
        result.update(active_frame=index, active_ms=float(match[5]))
    return result


def picture_cadence(text, n, repeats, fps):
    """Cross-check the new selections against the submitted output timeline."""
    if not 0 < n <= 0xffffffff or not 0 <= repeats < n or fps not in (30, 60):
        raise ValueError("invalid picture timeline")
    rows = [s for s in text.splitlines() if s.startswith("Picture cadence")]
    if not repeats and not rows:
        return None
    unit = "selection" if n-repeats == 1 else "selections"
    prefix = (f"Picture cadence  ·  {n-repeats} new {unit} in {n} submitted frames "
              f"({(n-repeats)*fps/n:.2f}/s at {fps} fps)  ·  Repeat runs ")
    if len(rows) != 1 or not rows[0].startswith(prefix):
        raise ValueError("inconsistent picture cadence")
    match = re.fullmatch(r"([1-9][0-9]{0,9})(?:, starts ([1-9][0-9]{0,9})(?:–([1-9][0-9]{0,9}))? frames apart)?", rows[0][len(prefix):])
    if not match:
        raise ValueError("invalid picture cadence")
    runs, low, high = (int(v) if v is not None else None for v in match.groups())
    if (not 1 <= runs <= min(repeats, n-repeats) or (runs > 1) != (low is not None)
            or low is not None and (low < 2 or (runs-1)*low > n-2)
            or high is not None and (high <= low or runs < 3 or (runs-2)*low+high > n-2)):
        raise ValueError("impossible repeat spacing")
    return dict(new_selections=n-repeats, runs=runs, spacing=[low, high or low] if low else None)


def source_pictures(output, result, *, platform=None, partial=False, retry=None, lite=False):
    """Check the submitted timeline, mapping only its published portion to MP4s."""
    rows = [line for line in output.splitlines() if line.startswith("Source pictures")]
    cadence = any(line.startswith("Picture cadence") for line in output.splitlines())
    if not rows:
        if cadence:
            raise ValueError("missing source pictures for cadence")
        return {}  # Older recordings and pure codec trials.
    integer = r"(0|[1-9][0-9]{0,9})"
    row = re.fullmatch(rf"Source pictures: {integer} submitted, repeats {integer}"
                       rf"(?:, longest {integer} from frame {integer})?", rows[0])
    if len(rows) != 1 or not row:
        raise ValueError("Invalid or duplicate source picture report")
    submitted, repeats = map(int, row.groups()[:2])
    captured = result["captured_frames"] if "captured_frames" in result else result["frames"]
    # A live source can stall before the first cut. A zero published
    # prefix is meaningful only for an interrupted attempt, never a success.
    minimum = 0 if partial and platform in ("Windows", "macOS") and result["interrupted"] else 1
    if (not minimum <= captured <= submitted <= 0xffffffff or repeats >= submitted
            or (not partial and submitted != captured) or (retry and retry["slot"] != submitted)):
        raise ValueError("Source picture count disagrees with the recording")
    if platform == "Linux" and not lite and not result["interrupted"]:
        summary = re.findall(r"^PipeWire \w+: \d+ output frames, (\d+) repeated,", output, re.M)
        if summary != [str(repeats)]:
            raise ValueError("Source picture repeats disagree with PipeWire")
    if platform == "macOS":
        summary = re.findall(r"^Host playout: (\d+) frames at 30 fps, \d+ stereo frames, (\d+) repeats,", output, re.M)
        if summary and summary != [(str(submitted), str(repeats))]:
            raise ValueError("Source picture repeats disagree with host playout")
    evidence = dict(submitted=submitted, repeats=repeats)
    if bool(repeats) != bool(row[3]):
        raise ValueError("Source picture repeat run missing or unexpected")
    if repeats:
        length, start = map(int, row.groups()[2:])
        if not 0 < length <= repeats or not 1 <= start <= submitted - length:
            raise ValueError("Invalid longest source picture repeat")
        # The prefix must end in a new picture and contain no earlier tie.
        # The suffix, if present, must begin with a new picture.
        def ceil_div(n, divisor):
            return (n + divisor - 1) // divisor

        fresh_before = 1 + ceil_div(start - 1, length)
        fresh_after = ceil_div(submitted - start - length, length + 1)
        if (submitted - repeats < fresh_before + fresh_after
                or (platform in ("Linux", "Windows") and length >= MODES[result["profile"]].fps)):
            raise ValueError("Impossible first longest source picture repeat")
        run = dict(start=start, frames=length)
        if captured == 0:
            run["files"] = []
        elif counts := result.get("video_frames_by_file"):
            # Only Linux has black lead-in frames. A failed take may include
            # uncommitted submissions, never point at a partial file.
            lead = MODES[result["profile"]].linux_lead if platform == "Linux" else 0
            if sum(counts) != captured + lead:
                raise ValueError("Video tracks disagree with the published pictures")
            published = min(length, max(0, captured - start))
            run["files"] = file_ranges(counts, start + lead, published) if published else []
        evidence["longest"] = run
    if cadence:
        mode = MODES.get(result.get("profile"))
        if not repeats or not mode:
            raise ValueError("unexpected picture cadence")
        stats = picture_cadence(output, submitted, repeats, mode.fps)
        runs = stats["runs"]
        if not length+runs-1 <= repeats <= length*runs:
            raise ValueError("repeat runs disagree with longest repeat")
        if length == 1 and runs > 1:
            # Every run ties, so the recorded longest is also the first.
            low, high = stats["spacing"]
            if start+(runs-2)*low+high >= submitted:
                raise ValueError("repeat spacing exceeds submitted range")
        evidence["cadence"] = stats
    return dict(reported_source_pictures=evidence)


def interrupted_audio(output, result, platform):
    """Intersect the measured mix range with presented media, excluding AAC padding."""
    if not any(row.startswith(("Interrupted input coverage", "Longest input gap", "Published gap range",
                               "Missing through end of mix", "System ending ", "Microphone ending "))
               for row in output.splitlines()):
        return {}  # Earlier reports only have rounded times.
    measured = interrupted_coverage(output)
    coverage = measured["coverage"]
    mode = MODES[result["profile"]]
    lead = 1600 if platform == "Linux" else 0
    preroll = coverage["preroll_frames"]
    played = result["frames"] * mode.step - lead
    if played < 0 or preroll + played > coverage["mixed_frames"]:
        raise ValueError("interrupted mix shorter than published output")
    if platform == "macOS":
        # The edit lists discard codec priming and repeated packets at cuts.
        lengths = [n * mode.step for n in result["video_frames_by_file"]]
        if sum(lengths) != played:
            raise ValueError("inconsistent edited audio duration")
    elif platform in ("Linux", "Windows") and not preroll:
        lengths = [n * 1024 for n in result["audio_packets_by_file"]]
        if not 0 <= sum(lengths) - lead - played < 1024:
            raise ValueError("inconsistent published AAC duration")
    else:
        raise ValueError("unexpected interrupted mix platform or preroll")
    if len(lengths) != result["segments"]:
        raise ValueError("inconsistent published segment count")

    def locate(gap, publication):
        left = max(preroll, gap["start"])
        right = min(preroll + played, gap["start"] + gap["frames"])
        in_file = max(0, right - left)
        gap["files"] = file_ranges(lengths, left - preroll + lead, in_file) if in_file else []
        gap["outside_published_frames"] = gap["frames"] - in_file
        if publication:
            expected = dict(published_frames=in_file, outside_published_frames=gap["outside_published_frames"])
            if gap["files"]:
                first, last = gap["files"][0], gap["files"][-1]
                # The recorder keeps at most 32768 local AAC track ends. Counts
                # remain exact after that, but an unindexed end has no position.
                if int(last["file"][:-4]) <= MAX_AUDIO_SEGMENTS:
                    expected["range"] = dict(first=int(first["file"][:-4]), start=first["start"],
                                             last=int(last["file"][:-4]), end=last["start"] + last["frames"])
            if publication != expected:
                raise ValueError("reported input gap disagrees with published audio tracks")

    locate(coverage["longest_incomplete_gap"], measured.get("publication"))
    for name, frames in measured.get("ending_frames", {}).items():
        if frames:
            gap = dict(start=coverage["mixed_frames"] - frames, frames=frames)
            locate(gap, measured.get("ending_publication", {}).get(name))
            coverage.setdefault("ending_gaps", {})[name] = gap
    return dict(reported_interrupted_mix=coverage)


def check_mixed_tail(evidence, published, submitted, profile):
    """Split an interrupted mix at the publication, submission and playout boundaries."""
    coverage = evidence.get("reported_interrupted_mix")
    if not coverage:
        return
    # Count only captured pictures. Linux has one or two black lead-in
    # pictures before capture and both platforms consume 480-frame blocks.
    step = MODES[profile].step
    # A source can stall in the queue wait after preparing one more interval.
    prepared, carry = divmod(coverage["mixed_frames"], step)
    if (not 0 <= published <= submitted or coverage["preroll_frames"]
            or prepared not in (submitted, submitted + 1) or carry >= 480):
        raise ValueError("Interrupted mixer length disagrees with playout submissions")
    coverage["unsubmitted_intervals"] = prepared - submitted
    coverage["carry_frames"] = carry
    gap = coverage["longest_incomplete_gap"]
    start = gap["start"]
    end = start + gap["frames"]

    def overlap(left, right):
        return max(0, min(end, right) - max(start, left))

    gap["submitted_unpublished_frames"] = overlap(published * step, submitted * step)
    gap["unsubmitted_frames"] = overlap(submitted * step, prepared * step)
    gap["carry_frames"] = overlap(prepared * step, coverage["mixed_frames"])


def verify_edit_line(text, lengths):
    """Confirm the CLI used this attempt's completed files and the presentation clock."""
    lines = [line for line in text.splitlines() if line.startswith("Linux AAC edits")]
    if len(lines) != 1 or not lengths or min(lengths) <= 0:
        raise ValueError("missing or duplicate AAC edit report")
    row = re.fullmatch(r"Linux AAC edits: (\d+) stereo frames at 48000 Hz including lead-in\. "
                       r"Last file (\d+)\.mp4 presents (\d+) frames\. "
                       r"(?:For a full AAC decode without edits, keep frames (\d+)\.\.(\d+) "
                       r"\(zero-based, end excluded\)\. )?"
                       r"Use a player that supports MP4 edit lists\.", lines[0])
    total = sum(lengths)
    if not row or row.groups()[:3] != (str(total), f"{len(lengths):05d}", str(lengths[-1])):
        raise ValueError("AAC edit report disagrees with presented files")
    if row[4] is not None:
        # Older reports lack this window. Derive the physical prefix from
        # the cumulative cut, including the packet straddling the boundary.
        start = 3072 - (-(total-lengths[-1]) % 1024) if len(lengths) > 1 else 0
        if row.groups()[3:] != (str(start), str(start+lengths[-1])):
            raise ValueError("wrong physical AAC window")
    return total


def linux_tail_report(rows, result):
    """Rebuild a Linux interruption hint from whole published AAC packets."""
    counts = result.get("audio_packets_by_file")
    segments = result["segments"]
    if (not result["interrupted"] or "aac_leading_frames" in result or not counts
            or not 1 <= segments <= MAX_AUDIO_SEGMENTS or len(counts) != segments
            or min(counts) < 1 or sum(counts) != result.get("audio_packets")):
        raise ValueError("Expected an interrupted, unedited Linux recording with indexed AAC")
    video = result["frames"] * MODES[result["profile"]].step
    tail = sum(counts) * 1024 - video
    end = counts[-1] * 1024
    if not 0 < tail < 1024:
        raise ValueError("Expected a partial final AAC packet beyond published video")
    name = f"{segments:05d}.mp4"
    expected = (f"Published AAC extends {tail} stereo frames beyond the combined video duration. "
                f"Before sharing, review audio frames {end-tail}..{end} of {name} (48000 Hz, end excluded).")
    if rows != [expected]:
        raise ValueError("Published AAC tail disagrees with the last confirmed file")
    return dict(reported_aac_tail=dict(frames=tail, last_file=name, start=end-tail, end=end))


def linux_edit_report(text, result):
    """Check optional Linux AAC presentation advice against this take."""
    tails = [line for line in text.splitlines() if line.startswith("Published AAC")]
    if tails:
        if any(line.startswith("Linux AAC edits") for line in text.splitlines()):
            raise ValueError("Conflicting edited and unedited AAC reports")
        return linux_tail_report(tails, result)
    if not any(line.startswith("Linux AAC edits") for line in text.splitlines()):
        return {}
    counts = result.get("video_frames_by_file")
    if (result.get("aac_leading_frames") != 0 or not counts
            or len(counts) != result["segments"] or sum(counts) != result["frames"]):
        raise ValueError("expected Linux edit lists and confirmed video cuts")
    step = MODES[result["profile"]].step
    lengths = [n*step for n in counts]
    total = verify_edit_line(text, lengths)
    return dict(reported_aac_edits=dict(frames=total, last_file=f"{len(counts):05d}.mp4",
                                        last_frames=lengths[-1]))


def reconcile_failure(path, result, *, platform=None):
    return match_failure(read_report(path), result, platform=platform)


def match_failure(output, result, *, platform=None):
    """Check one attempt against independently decoded, published media."""
    if not result["interrupted"] or result["profile"] not in MODES:
        raise ValueError("Expected an interrupted recording")
    lines = output.splitlines()

    def rows(*prefixes):
        return [line for line in lines if line.startswith(prefixes)]

    # Paths may change when the recording is moved for offline verification.
    # Require one attempt, but never open or print any path from the report.
    folders = rows("Recording directory:")
    if (len(folders) != 1 or not folders[0].removeprefix("Recording directory:").strip()
            or rows("Windows recording", "No MP4", "Saved ")
            or any(re.match(r"PipeWire (?:720|1080)p(?:30|60): [0-9]+ output frames,", line)
                   for line in lines)):
        raise ValueError("Expected one failure report with published files")

    count = result["segments"]
    published = ("Published MP4: 00001.mp4" if count == 1 else
                 f"Published MP4 files: 00001.mp4 through {count:05}.mp4")
    if rows("Published MP4") != [published]:
        raise ValueError("Published MP4 range does not match the directory")
    frames = result["frames"]
    # Truncate once after summing all segments, just like RecordingProgress.
    duration = frames * 1000 // MODES[result["profile"]].fps
    video = f"Published video {result['profile']} segments={count} duration_ms={duration}"
    if rows("Published video") != [video]:
        raise ValueError("Published video profile, segment count or duration mismatch")

    status = rows("Recording stopped early", "MP4 segment", "Could not verify ",
                  "Could not remove ", "Could not confirm ", "Could not create segment")
    retry = encoder_retry(output, result["profile"], platform)
    evidence = dict(reported_published_ms=duration)
    evidence.update(interrupted_audio(output, result, platform))
    evidence.update(source_pictures(output, result, platform=platform, partial=result["partial"] is not None, retry=retry))
    if platform == "Linux":
        evidence.update(linux_edit_report(output, result))
        published = result["captured_frames"]
        pictures = evidence.get("reported_source_pictures")
        if pictures or result["partial"] is None:
            # A counted drain saves all submissions. Older partial reports
            # without a producer count cannot identify the unsaved boundary.
            submitted = pictures["submitted"] if pictures else published
            check_mixed_tail(evidence, published, submitted, result["profile"])
    if retry:
        evidence["encoder_retry"] = retry
    if result["partial"] is None:
        # Linux publishes black lead-in pictures before the first submission.
        saved = result.get("captured_frames", frames)
        if saved <= 0 or status != [f"Recording stopped early. Saved all {saved} submitted frames."]:
            raise ValueError("Expected a matching saved frame count and no unfinished segment")
        if retry and retry["slot"] != saved:
            raise ValueError("encoder retry disagrees with the submitted prefix")
        return dict(evidence, saved_frames=saved)

    # An output error can supersede the deadline. A partial file may
    # contain accepted pictures beyond the last published frame.
    if retry and retry["slot"] < result.get("captured_frames", frames):
        raise ValueError("encoder retry precedes published pictures")
    number = count + 1
    if len(status) == 1 and result["partial"] == f"{number:05}.partial.mp4":
        for phase in ("writing", "finalizing", "syncing"):
            expected = (f"MP4 segment {number} incomplete while {phase} {number:05}.mp4. "
                        f"{number:05}.partial.mp4 may be unplayable.")
            if status[0] == expected:
                return dict(evidence, reported_partial_phase=phase)
    raise ValueError("Unfinished segment does not match the failure report")


def published_mix_range(output, result, platform, *, coverage=None, submitted=None):
    """Read one optional CLI range against captured pictures, excluding any codec lead."""
    rows = [line for line in output.splitlines() if line.startswith("Published mix")]
    if not rows:
        return None
    n = r"(0|[1-9][0-9]{0,19})"
    pattern = (rf"Published mix \(48000 Hz, end excluded\): {n}\.\.{n} of {n} stereo frames, "
               rf"{n} after the published range")
    if len(rows) != 1 or not (match := re.fullmatch(pattern, rows[0])):
        raise ValueError("Malformed or duplicate published mix range")
    start, end, mixed, tail = map(int, match.groups())
    mode = MODES[result["profile"]]
    captured = result["frames"] - (mode.linux_lead if platform == "Linux" else 0)
    if (not 0 <= start <= end <= mixed < 2**64 or mixed % 480 or mixed <= start
            or (platform != "macOS" and start) or mixed - end != tail
            or end - start != captured * mode.step or result.get("captured_frames", captured) != captured):
        raise ValueError("Published mix disagrees with decoded video")
    if coverage and (mixed != coverage["mixed_frames"] or start != coverage["preroll_frames"]):
        raise ValueError("Published mix disagrees with interrupted input coverage")
    if platform == "Linux" and submitted is not None:
        prepared, carry = divmod(mixed, mode.step)
        if not captured <= submitted <= prepared <= submitted+1 or carry >= 480:
            raise ValueError("Published mix disagrees with playout submissions")
    return dict(start=start, end=end, mixed_frames=mixed, tail_frames=tail)


def stop_timing(output):
    """Only the recorder can time a stop. MP4 timestamps are media time."""
    rows = [line for line in output.splitlines() if line.startswith("Stop to final MP4")]
    if not rows:
        return {}
    match = re.fullmatch(r"Stop to final MP4: (0|[1-9][0-9]{0,22})[.]([0-9]{3}) ms", rows[0])
    if len(rows) != 1 or not match:
        raise ValueError("Invalid or duplicate stop timing")
    elapsed = int(match[1]) * 1000 + int(match[2])
    return dict(reported_stop_us=elapsed, stop_within_5s=elapsed <= 5_000_000)


def check_stop(result):
    if "reported_stop_us" not in result:
        raise ValueError("Expected a successful explicit stop in the recording report")
    if not result["stop_within_5s"]:
        raise ValueError(f"Stop exceeded five seconds ({result['reported_stop_us']} us)")


def verify_stop(result, elapsed_ns):
    """The outer measurement includes stdin and both child processes exiting."""
    check_stop(result)
    # The CLI rounds up to a microsecond. Preserve that same upper bound.
    if result["reported_stop_us"] > (elapsed_ns + 999) // 1000:
        raise ValueError("MP4 stop timing exceeds the parent observation")
    if elapsed_ns > 5_000_000_000:
        raise ValueError("Stop through process exit exceeded five seconds")


def inventory(directory, interrupted):
    files = []
    partial = None
    for path in sorted(directory.iterdir()):
        if path.suffix.lower() != ".mp4":
            continue
        if path.is_symlink() or not path.is_file():
            raise ValueError("Expected regular MP4 files")
        number = len(files) + 1
        if partial is not None:
            raise ValueError("Unexpected file after a partial segment")
        if interrupted and path.name == f"{number:05}.partial.mp4":
            partial = path
        elif path.name == f"{number:05}.mp4":
            files.append(path)
        else:
            raise ValueError(f"Unexpected or missing segment at {number:05}")
    if not files:
        raise ValueError("No published segments to verify")
    return files, partial


@contextmanager
def stream_output(command, *, text=True, stdin=None):
    # Keep only a few packets in memory even for long files. Stop the child
    # before closing its pipe if a check rejects an early packet.
    with subprocess.Popen(command, stdin=stdin, stdout=subprocess.PIPE, text=text) as child:
        try:
            yield child.stdout
            if child.wait():
                raise ValueError(f"{command[0]} failed")
        finally:
            if child.poll() is None:
                child.kill()


def packet_rows(rows):
    # Older ffprobe releases may put the hash after a side-data newline.
    fields = None
    for row in rows:
        if not row.strip():
            continue
        if row.startswith("stream_index="):
            if fields is not None:
                yield fields
            fields = {}
        if fields is None:
            raise ValueError("Unexpected packet output")
        fields.update(field.split("=", 1) for field in row.strip().split("|") if "=" in field)
    if fields is not None:
        yield fields


@contextmanager
def joined_aac(folder, segments, *, edited=False, timeout=15):
    """Pass the original packets through one AAC decoder without re-encoding."""
    ffmpeg = ["ffmpeg", "-nostdin", "-v", "error", "-xerror"]
    with tempfile.TemporaryFile() as packets:
        for index in range(1, len(segments) + 1):
            path = folder / f"{index:05d}.mp4"
            # For edited MP4s the caller has verified that the next three
            # preroll packets repeat the preceding suffix byte for byte.
            raw = ["-ignore_editlist", "1"] if edited else []
            history = ["-bsf:a", "noise=drop='lt(n,3)'"] if edited and index > 1 else []
            subprocess.run([*ffmpeg, *raw, "-i", path, "-map", "0:a:0", "-c:a", "copy", *history,
                            "-f", "adts", "pipe:1"], stdout=packets, check=True, timeout=timeout)
        packets.seek(0)
        yield packets
