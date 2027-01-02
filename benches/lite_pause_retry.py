"""Check interrupted and saved Lite reports across a manual retry on private PipeWire."""
import argparse
from itertools import accumulate, groupby
import json
from pathlib import Path
import re
import time

from linux_cut_relink import check_detached, interrupt
from lite_pause_report import LABELS, copied, decoded, marker_counts, worker_timing
from probe_relink import ROUTES
from recording_content import (ALTERNATE_MIC, LEAD_IN, ORIGINAL_MIC, SHORT, MarkerExcess,
                               marker_context, weak_stereo_windows)


CASES = {
    "clean": ("lite-retry-fixed-mic", "microphone", None),
    "mic": ("lite-retry-fixed-mic", "microphone", "system"),
    "system": ("lite-retry-system", "system", "microphone"),
    "access-clean": ("lite-retry-source-hidden", None, None),
    "access-mic": ("lite-retry-source-hidden", "microphone", "system"),
    "access-system": ("lite-retry-source-hidden", "system", "microphone"),
    "switch-clean": ("lite-retry-source-hidden", None, None),
    "switch-mic": ("lite-retry-source-hidden", "microphone", "system"),
    "switch-system": ("lite-retry-source-hidden", "system", "microphone"),
}


def first_partial(parent, wait):
    partial, = wait(lambda: list(parent.glob("RustStudio-*/00001.partial.mp4")))
    return partial.parent


def fail_first(row, parent, wait, graph, dump, link, source):
    from pipewire_retry_recording import capture_links

    row["stage"] = "record-first"
    folder = first_partial(parent, wait)
    start = time.monotonic_ns()
    time.sleep(row.get("cut_delay_ms", 140)/1000)
    row["first_link"] = interrupt("relink-"+source, graph, dump, link)
    delay_ns = 1_590_000_000 if row.get("two_files") else 590_000_000
    remaining = start+delay_ns-time.monotonic_ns()
    if remaining <= 0:
        raise ValueError("missed terminal disconnection")
    time.sleep(remaining/1e9)
    initial = capture_links(dump(), graph)
    link(*ROUTES[source], "-d")
    check_detached(dump(), graph, initial, (source,))
    row.update(stage="wait-for-retry", terminal_ns=time.monotonic_ns()-start)
    return folder


def save_retry(row, parent, wait, graph, dump, link, source, mic_port, observations):
    from lite_pause_access import observe_link

    row["stage"] = "record-retry"
    folder = first_partial(parent, wait)
    observe_link(row, graph, dump, link, source, mic_port, observations, first=False)
    row["stage"] = "save-retry"
    return folder


def interrupted(weak, windows, source):
    """The last outage has no return packet and must not produce another pause marker."""
    left, right = (set(weak[source][side]) for side in ("left", "right"))
    runs = []
    for _, seq in groupby(enumerate(sorted(left & right)), lambda p: p[1]-p[0]):
        bins = [b for _, b in seq]
        if len(bins) >= 5:
            runs.append([bins[0], bins[-1]+1])
    if len(runs) != 2:
        raise ValueError("expected a temporary and a terminal interruption")
    (first, end), (cut, tail) = runs
    if not 12 <= end-first <= 32 or tail < windows-1 or cut < end+5:
        raise ValueError("incomplete recovery or missing terminal loss")
    peer, = set(LABELS)-{source}
    other = set().union(*weak[peer].values())
    if any(i in other for i in ((first+end)//2, (cut+tail)//2)):
        raise ValueError("other input weak during first take")
    unavailable = left | right | other
    for a, b in ((0, first), (end, cut)):
        if not any(unavailable.isdisjoint(range(i, i+5)) for i in range(a, b-4)):
            raise ValueError("missing stable tones in first take")
    return runs


def verify_runs(output, trace, action, name, report):
    """The archived UI rows follow the retry, but their packets precede it."""
    from lite_steady import gap_runs

    total = report["gaps"]
    headers = re.findall(rf"^{name} gap trace: (\d+) intervals, (\d+) omitted$", trace, re.M)
    ids = re.findall(rf"^{name} gap late: (\d+) packet (\d+) ", trace, re.M)
    indices = [int(i) for i, _ in ids]
    packets = [int(p) for _, p in ids]
    if (headers != [(str(total), "0")] or indices != list(range(total))
            or sorted(set(packets)) != packets or (packets and packets[0] < 1)):
        raise ValueError("missing or disordered retry packet trace")
    positions = re.findall(rf"^{name} gap position: (\d+) starts -?\d+ for (\d+) frames$", trace, re.M)
    widths = [int(width) for _, width in positions]
    pauses = [int(i) for i in re.findall(rf"^{name} pause return: (\d+) ", trace, re.M)]
    if ([int(i) for i, _ in positions] != indices or max(widths, default=0) != report["widest"]
            or pauses != sorted(set(pauses)) or len(pauses) != report["marked"]
            or any(i >= total for i in pauses) or sum(widths[i] for i in pauses) != report["pause_frames"]):
        raise ValueError("retry pause widths disagree with packet trace")
    details = dict(omitted=0, rows=[dict(packet_index=p) for p in packets])
    report["runs"] = gap_runs(output, name, total, details, action=action)
    report["pause_packets"] = [packets[i] for i in pauses]


def edited_window_pcm(separate, continuous, frames):
    """Adapt verified presentation samples to the whole-packet window reader."""
    end = frames + LEAD_IN
    if frames < SHORT or len(separate) != 2*end or len(continuous) != 2048*((end+1023)//1024):
        raise ValueError("invalid edited retry duration")
    # Only the tail after the last presented sample is synthetic. Never
    # insert padding between files or change the original comparison buffer.
    padded = separate[:]
    padded.extend([0.] * (len(continuous)-len(separate)))
    return padded


def player_windows(parts, segments, lengths, continuous, *, exact=False, microphone_marker=None):
    """Keep file-tail padding out of the comparison, without moving the cuts."""
    from array import array
    import math
    from linux_cut_players import differences, peaks
    from retry_edits import trim

    frames = sum(lengths)-LEAD_IN
    if (not lengths or frames < SHORT or min(lengths) < SHORT or
            len(continuous) != 2048*((sum(lengths)+1023)//1024) or not all(map(math.isfinite, continuous))):
        raise ValueError("invalid player reference")
    played = array("f")
    raw = array("f")
    files = []
    for samples, segment, size in zip(parts, segments, lengths, strict=True):
        if not all(map(math.isfinite, samples)):
            raise ValueError("nonfinite player output")
        start = len(played)//2
        offset = len(raw)//2-start
        raw.extend(samples)
        presented = trim(samples, size, 0 if exact else segment["padding"])
        played.extend(presented)
        change = differences(presented, continuous[2*start:2*(start+size)])
        files.append(dict(frames=len(samples)//2, offset=offset,
                          raw_peak=max(peaks(raw, continuous, start, SHORT)),
                          peak=max(peaks(played, continuous, start, size)), **change))
    padded = edited_window_pcm(played, continuous, frames)
    reference = weak_stereo_windows(continuous, frames, microphone_marker=microphone_marker)
    actual = weak_stereo_windows(padded, frames, microphone_marker=microphone_marker)
    changed = {}
    for name in LABELS:
        for side in ("left", "right"):
            old, new = set(reference[name][side]), set(actual[name][side])
            if old != new:
                changed[name+"_"+side] = dict(added=sorted(new-old), removed=sorted(old-new))
    return dict(files=files, changed=changed)


def players(folder, segments, lengths, continuous, marker):
    from full_hd_gst import play
    from linux_cut_players import mpv

    paths = [folder/f"{n+1:05d}.mp4" for n in range(len(segments))]
    results = {name: player_windows(map(reader, paths), segments, lengths, continuous, microphone_marker=marker)
               for name, reader in (("mpv", mpv), ("gst", play))}
    trimmed = (mpv(path, edit=(s["leading"], length))
               for path, s, length in zip(paths, segments, lengths, strict=True))
    results["mpv_trim"] = player_windows(trimmed, segments, lengths, continuous, exact=True, microphone_marker=marker)
    return results


def paired_marker(separate, continuous, sizes, frames, offset, channel, *, system_hz=660, edited=False):
    """Compare the same unpadded channel window, including partial overlaps with AAC starts."""
    end = frames+LEAD_IN
    if (not sizes or any(n <= 0 or (not edited and n % 1024) for n in sizes)
            or sum(sizes) != (end if edited else ((end+1023)//1024)*1024)
            or not 0 <= offset <= frames-SHORT
            or len(separate) != len(continuous) or len(separate) != 2048*((end+1023)//1024)):
        raise ValueError("invalid paired microphone window")
    index = ("left", "right").index(channel)
    start = LEAD_IN + offset
    end = start + SHORT
    overlap = sum(max(0, min(end, cut+1024)-max(start, cut)) for cut in accumulate(sizes[:-1]))
    window = slice(start*2+index, end*2, 2)
    return dict(frame=offset, channel=channel, restart_frames=overlap,
                same_pcm=separate[window] == continuous[window],
                levels=marker_context(separate, offset, index, frames, system_hz=system_hz),
                continuous_levels=marker_context(continuous, offset, index, frames, system_hz=system_hz))


def interrupted_pictures(text, files):
    """Count the single black lead once, even with multiple published files."""
    line, = re.findall(r"^Lite submitted audio: (\d+) stereo frames, (\d+) published, (\d+) outside$", text, re.M)
    submitted, published, outside = map(int, line)
    frames, rest = divmod(submitted, 1600)
    if (files not in (1, 2) or rest or not outside or submitted != published+outside
            or published != files*48000-LEAD_IN):
        raise ValueError("invalid interrupted submission coverage")
    return frames


def saved_return(text, edits):
    """Match the first stable 10 ms to the presented AAC tracks of this attempt."""
    bounds = [s for s in text.splitlines() if s.startswith("Lite return mix bounds")]
    counts = [s for s in text.splitlines() if s.startswith("Lite Stable 10 ms")]
    locations = [s for s in text.splitlines() if s.startswith("Lite Saved return")]
    if not (bounds or counts or locations):
        return None
    if len(bounds) != 1:
        raise ValueError("expected one saved return interval")
    match = re.fullmatch(r"Lite return mix bounds (\d+) (\d+)", bounds[0])
    starts = re.findall(r"^Lite Longest recovered wait .*?, stable from frame (\d+),", text, re.M)
    if not match or len(starts) != 1:
        raise ValueError("missing saved mix bounds or stable return")
    left, right = map(int, match.groups())
    first = int(starts[0])
    lengths = [e["frames"] for e in edits]
    if not lengths or min(lengths) <= 0 or right <= left or right-left+LEAD_IN != sum(lengths):
        raise ValueError("return timeline differs from MP4 edits")
    begin, end = max(first, left), min(first+480, right)
    inside = max(0, end-begin)
    expected = (f"Lite Stable 10 ms after longest recovered wait (stereo frames): "
                f"{inside} in published MP4s, {480-inside} outside")
    if counts != [expected]:
        raise ValueError("wrong saved return overlap")
    result = dict(inside=inside, preroll=left)
    expected_files = []
    if inside:
        # Locate the last included sample, keeping an exclusive end at a cut in the earlier file.
        def locate(position):
            offset = position-left+LEAD_IN
            for index, size in enumerate(lengths, 1):
                if offset < size:
                    return index, offset
                offset -= size
            raise ValueError("return outside MP4s")

        a, start = locate(begin)
        b, last = locate(end-1)
        expected_files.append(f"Lite Saved return at 48 kHz: {a:05}.mp4 frame {start} to "
                              f"{b:05}.mp4 frame {last+1} (end excluded)")
        result.update(first_file=a, start=start, last_file=b, end=last+1)
    if locations != expected_files:
        raise ValueError("saved return differs from MP4 sample locations")
    return result


def return_audio(window, sizes, separate, continuous):
    """Compare both decodes at the reported 10 ms return, without shifting either one."""
    from recording_content import tone_window, tone_level

    if (not window or window["inside"] != SHORT or len(sizes) != 2 or min(sizes) < SHORT
            or len(separate) != 2*sum(sizes) or len(continuous) != 2048*((sum(sizes)+1023)//1024)):
        raise ValueError("expected a complete stable return in two edited tracks")
    first, last = window["first_file"], window["last_file"]
    if (not 1 <= first <= last <= 2 or not 0 <= window["start"] < sizes[first-1]
            or not 0 < window["end"] <= sizes[last-1]):
        raise ValueError("invalid stable return location")
    start = sum(sizes[:first-1])+window["start"]
    end = sum(sizes[:last-1])+window["end"]
    if end-start != SHORT or start < LEAD_IN+2*SHORT or end+SHORT > sum(sizes):
        raise ValueError("missing stable return context")
    result = dict(cut_delta=start-sizes[0], crossing=first != last)
    for side, ch in enumerate(("left", "right")):
        samples = slice(2*start+side, 2*end, 2)
        peak = max(abs(a-b) for a, b in zip(separate[samples], continuous[samples], strict=True))
        if peak > .001:
            raise ValueError("stable return differs between edited MP4 and continuous AAC")
        channel = dict(peak=peak)
        for label, pcm in (("mp4", separate), ("aac", continuous)):
            values = []
            for shift in (-2, 0, 1):
                part = tone_window(pcm, start-LEAD_IN+shift*SHORT, side)
                values.append([tone_level(part, hz) for hz in (660, ORIGINAL_MIC)])
            channel[label] = values
        result[ch] = channel
    return result


def playout_delay(text, submitted, interrupted):
    """Check the final recording clock, including at most one rejected pass."""
    rows = [s for s in text.splitlines() if s.startswith(("Lite Playout after", "Lite Peak playout"))]
    match = re.fullmatch(
        r"Lite Playout after preview  ·  (\d+) slots checked, (\d+) more than 1/30 s late, (\d+) submitted\n"
        r"Lite Peak playout delay  ·  (\d+\.\d{3}) ms at slot (\d+) \(before final poll (\d+\.\d{3}) ms, "
        r"audio poll (\d+\.\d{3}) ms, video drain (\d+\.\d{3}) ms\)", "\n".join(rows))
    if not match:
        raise ValueError("missing playout delay")
    checked, over, actual = map(int, match.groups()[:3])
    peak, slot, before, audio, video = (int(v.replace(".", "")) for v in match.groups()[3:])
    if (actual != submitted or not actual or not 0 <= checked-actual <= int(interrupted)
            or over > checked or slot >= checked or abs(peak-before-audio-video) > 2
            or (over and peak < 33333) or (not over and peak > 33333)):
        raise ValueError("inconsistent playout delay")
    return dict(checked=checked, over=over, peak_us=peak, slot=slot,
                before_us=before, audio_us=audio, video_us=video)


def return_zeros(text, first):
    """Compare the finalized stereo report with independently retained fixture samples."""
    def counts(prefix, pattern):
        rows = [line for line in text.splitlines() if line.startswith(prefix)]
        match = re.fullmatch(pattern, rows[0]) if len(rows) == 1 else None
        if not match or max(map(int, match.groups())) > 480:
            raise ValueError("invalid stable return zeros")
        return list(map(int, match.groups()))

    report = counts("Lite Stable return leading zeros", (
        r"Lite Stable return leading zeros before gain \(first 480 frames\): "
        r"system left (\d+), right (\d+), microphone left (\d+), right (\d+)"))
    fixture = counts("Private return zeros", rf"Private return zeros: {first} (\d+) (\d+) (\d+) (\d+)")
    if report != fixture:
        raise ValueError("stable return zeros disagree with pre-gain samples")
    return [report[:2], report[2:]]


def received_silence(text, first, zeros):
    """Cross-check the copied report using the validated MP4 bounds and raw PCM."""
    bounds = re.findall(r"^Lite return mix bounds (\d+) (\d+)$", text, re.M)
    if len(bounds) != 1:
        raise ValueError("missing received silence bounds")
    start, end = map(int, bounds[0])
    if end <= start:
        raise ValueError("invalid received silence bounds")
    result = {}
    for name, pair in zip(("System audio", "Microphone"), zeros, strict=True):
        prefix = f"Lite {name} received silence before gain"
        lines = [s for s in text.splitlines() if s.startswith(prefix)]
        length = min(pair)
        expected = []
        if length:
            inside = sum(start <= n < end for n in range(first, first+length))
            expected.append(
                f"{prefix}  ·  Both channels zero at mix frames {first}..{first+length} "
                f"(end excluded, first 10 ms of stable return)  ·  "
                f"{inside} frames in published video, {length-inside} outside")
            result[name] = dict(start=first, frames=length, inside=inside)
        if lines != expected:
            raise ValueError("received silence disagrees with stereo samples or saved bounds")
    return result


def return_stages(text, first):
    """Require the exact unrounded recovery position, and both channels at each stage."""
    import math
    import itertools

    rows = [s for s in text.splitlines() if s.startswith("Private return tones")]
    expected = list(itertools.product((-2, 0, 1), range(2), range(2)))
    result = {key: {side: [[None, None] for _ in range(3)] for side in ("left", "right")}
              for key in ("input", "limited")}
    if len(rows) != len(expected):
        raise ValueError("missing or repeated private return tones")
    for row, (shift, route, ch) in zip(rows, expected, strict=True):
        prefix = f"Private return tones: {first} {shift} {route} {ch} "
        if not row.startswith(prefix):
            raise ValueError("misaligned private return tones")
        for stage, value in zip(result, row[len(prefix):].split(), strict=True):
            level = float(value)
            if not math.isfinite(level) or level < 0:
                raise ValueError("invalid private return amplitude")
            result[stage][("left", "right")[ch]][(-2, 0, 1).index(shift)][route] = level
    return result


def return_commands(order, spans):
    """Relative command times only. A link command cannot timestamp its first audio packet."""
    if order not in ("left", "right", "parallel") or set(spans) != {"FL", "FR"}:
        raise ValueError("unknown stereo return order")
    (a, b), (c, d) = spans["FL"], spans["FR"]
    if (a >= b or c >= d or order == "left" and b > c or order == "right" and d > a
            or order == "parallel" and min(b, d) <= max(a, c)):
        raise ValueError("unexpected return command intervals")
    start = min(a, c)
    return dict(left=[a-start, b-start], right=[c-start, d-start])


def replay_return_audio(folder, segments, lengths, reference, cut_delta):
    """Restart at the first unique AAC packet, without moving the reported return."""
    from aac_adts import packet_offsets
    from pipewire_retry_recording import decode_packets
    from segment_tools import joined_aac

    counts = [s["audio_packets"] for s in segments]
    with joined_aac(folder, segments, edited=True) as stream:
        offsets = list(packet_offsets(stream, sum(counts)))
        offsets.append(stream.tell())

        def decode(start, end):
            return decode_packets(stream, offsets, start, end)

        return compare_return_history(counts, lengths, reference, cut_delta, decode)


def compare_return_history(counts, lengths, reference, cut_delta, decode):
    """Keep edited presentation offsets and unique packet ownership separate."""
    from pipewire_retry_recording import replay_cuts
    from recording_content import tone_level, tone_window

    if (len(lengths) != 2 or len(counts) != 2 or min(counts) < 3 or min(lengths) <= 0
            or not 0 <= counts[0]*1024-lengths[0] < 1024):
        raise ValueError("invalid return packet cut")
    first = lengths[0]+cut_delta
    restart = counts[0]*1024
    frames = sum(lengths)-LEAD_IN
    if first < LEAD_IN or first+SHORT > sum(lengths) or decode(0, sum(counts)) != reference:
        raise ValueError("changed AAC reference or invalid return")
    overlap = max(0, min(first+SHORT, restart+1024)-max(first, restart))
    result = dict(packet_delta=first-restart, overlap=overlap, trials=[])
    for history in (0, 1, 3):
        pcm, (cut,) = replay_cuts(counts, frames, history, reference, decode)
        if history == 3 and max(cut["first_peak"], cut["rest_peak"] or 0) > .001:
            raise ValueError("three prior packets did not restore the presented samples")
        trial = dict(history=history, first_peak=cut["first_peak"])
        for side, name in enumerate(("left", "right")):
            samples = slice(2*first+side, 2*(first+SHORT), 2)
            errors = [abs(a-b) for a, b in zip(reference[samples], pcm[samples], strict=True)]
            part = tone_window(pcm, first-LEAD_IN, side)
            trial[name] = dict(peak=max(errors), changed=sum(d > .001 for d in errors),
                               levels=[tone_level(part, hz) for hz in (660, ORIGINAL_MIC)])
        result["trials"].append(trial)
    return result


def verify_repeats(trace, output, action, inputs):
    """Compare each take's counters with the corresponding clipboard, including absent rows."""
    prefix = "Lite retry repeats "
    counts = [line for line in trace.splitlines() if line.startswith(prefix)]
    total = f"Lite {action} Rejected repeated starts"
    first = f"Lite {action} First rejected repeat"
    rows = [line for line in output.splitlines() if line.startswith((total, first))]
    expected = []
    for (name, label), line in zip(LABELS.items(), counts, strict=True):
        if line == prefix+name+" unavailable":
            inputs[name]["rejected_repeats"] = None
            continue
        match = re.fullmatch(prefix+name+r" (\d+)(?: (\d+) (\d+) (\d+))?", line)
        if not match:
            raise ValueError("invalid retry repeat counts")
        count = int(match[1])
        if count > inputs[name]["gaps"] or bool(count) != (match[2] is not None):
            raise ValueError("inconsistent repeat count on retry")
        report = dict(packets=count)
        if count:
            equal, different, unavailable = map(int, match.groups()[1:])
            # A one-packet jump at or below the clock tolerance cannot
            # qualify for the repeat-after-gap counter.
            if not 96 < equal+different+unavailable <= 9600:
                raise ValueError("invalid first repeat length on retry")
            report["first"] = dict(equal=equal, different=different, unavailable=unavailable)
            expected.append(f"{total}  ·  {label}  ·  {count} immediately after a one-packet gap. "
                            "Each repeated the previous start and length. Counted separately from missing audio.")
            expected.append(f"{first}  ·  {label}  ·  Compared with buffered audio at rejection  ·  "
                            f"{equal} identical, {different} different, {unavailable} unavailable stereo frames")
        inputs[name]["rejected_repeats"] = report
    if rows != expected:
        raise ValueError("wrong repeated packet report on retry")
    verify_repeat_intervals(trace, output, action, inputs)


def verify_repeat_intervals(trace, output, action, inputs):
    """Match timing rows to the stopped worker, even for two devices with the same label."""
    from clock_rejections import check_first_timing
    prefix = f"Lite {action} Return to first rejected repeat"
    intervals = [s for s in trace.splitlines() if s.startswith("Lite stopped interval")]
    dispatches = [s for s in trace.splitlines() if s.startswith("Lite stopped dispatch")]
    dispatch_prefix = f"Lite {action} First repeat dispatch"
    decisions = []
    expected = []
    for name, label in LABELS.items():
        report = inputs[name]["rejected_repeats"]
        if not report or not report["packets"]:
            continue
        match = intervals and re.fullmatch(
            rf"Lite stopped interval {name} (\d{{1,20}}) (\d{{1,20}}) (-?\d{{1,20}}|none) (\d{{1,20}}|none)",
            intervals.pop(0))
        if not match:
            raise ValueError("missing stopped repeat interval")
        values = [None if v == "none" else int(v) for v in match.groups()]
        timing = dict(zip(("dequeue_ns", "delivery_ns", "graph_step", "stream_step"), values, strict=True))
        check_first_timing(timing)
        report["first_timing"] = timing
        if dispatches and dispatches[0].startswith(f"Lite stopped dispatch {name} "):
            sample = re.fullmatch(rf"Lite stopped dispatch {name} (true|false) (-?\d{{1,20}})", dispatches.pop(0))
            if not sample or timing["graph_step"] is None or abs(int(sample[2])) > 2*(2**64-1):
                raise ValueError("invalid stopped repeat dispatch")
            report["first_dispatch"] = dict(same_dispatch=sample[1] == "true", queue_change=int(sample[2]))
            decisions.append(f"{dispatch_prefix}  ·  {label}  ·  same dispatch {sample[1]}, "
                             f"queue change {sample[2]} frames")
        graph, stream = ("unavailable" if v is None else f"{v} frames" for v in values[2:])
        expected.append(f"{prefix}  ·  {label}  ·  dequeue {values[0]} ns, mixer delivery {values[1]} ns, "
                        f"graph clock {graph}, stream ticks {stream}")
    if dispatches or [s for s in output.splitlines() if s.startswith(dispatch_prefix)] != decisions:
        raise ValueError("wrong repeat dispatch for this attempt")
    if intervals or [s for s in output.splitlines() if s.startswith(prefix)] != expected:
        raise ValueError("wrong repeat interval for this attempt")


def verify_zero_returns(trace, output, action, inputs):
    """Match the original worker with its later clipboard rows, on each input."""
    from pipewire_audio import graph_markers

    prefix = "Lite return counts "
    counts = [line for line in trace.splitlines() if line.startswith(prefix)]
    marker = f"Lite {action} First all-zero return positions"
    clock_marker = f"Lite {action} First all-zero return clock"
    clocks = [line for line in output.splitlines() if line.startswith(clock_marker)]
    expected_clocks = []
    rows = [line for line in output.splitlines() if line.startswith(marker)]
    expected = []
    for (name, label), line in zip(LABELS.items(), counts, strict=True):
        match = re.fullmatch(prefix+name+r" (\d+) (\d+) (\d+) (\d+)"
                             r"(?: (\d+) (\d+) (\d+) (\d+)(?: (accepted|rejected))?)?", line)
        if not match:
            raise ValueError("missing input return snapshot")
        gaps, marked, packets, frames = map(int, match.groups()[:4])
        if (gaps != inputs[name]["gaps"] or not packets <= marked <= gaps
                or not packets <= frames <= 9600*packets or bool(packets) != (match[5] is not None)):
            raise ValueError("inconsistent EMPTY return snapshot")
        heading = f"Lite {action} Input timestamp gaps  ·  {label}  ·  "
        summary, = [s for s in output.splitlines() if s.startswith(heading)]
        field = (f"First packet entirely zero after {packets} of {marked} EMPTY-marked gaps "
                 f"({frames} raw frames before clock acceptance, separate from missing frames)")
        if [s for s in summary.split("  ·  ") if s.startswith("First packet entirely zero")] != ([field] if packets else []):
            raise ValueError("wrong EMPTY summary on retry")
        report = dict(marked=marked, packets=packets, frames=frames)
        if packets:
            zero, signal, missing, unchecked = map(int, match.groups()[4:8])
            length = zero+signal+missing+unchecked
            if (not 1 <= length <= 9600 or not packets-1 <= frames-length <= (packets-1)*9600
                    or "missing" in inputs[name] and missing > inputs[name]["missing"]):
                raise ValueError("impossible first zero read on retry")
            report["first_read"] = dict(zero=zero, signal=signal, missing=missing, unchecked=unchecked)
            if match[9]:
                report["first_clock"] = match[9]
                expected_clocks.append(f"{clock_marker}  ·  {label}  ·  {match[9]}")
            expected.append(f"{marker}  ·  {label}  ·  Before gain {zero} zero, {signal} with signal, "
                            f"{missing} missing, {unchecked} unchecked")
        if " gap trace:" in trace or " empty markers:" in trace:
            raw = graph_markers(trace, name, gaps)
            totals = dict(packets=packets, frames=frames) if marked else None
            if (raw.get("empty_marked") != marked or raw.get("empty_zero_returns") != totals
                    or raw.get("first_empty_zero_clock") != report.get("first_clock")
                    or raw.get("first_empty_zero_read") != report.get("first_read")):
                raise ValueError("worker and recorder disagree about EMPTY returns")
        inputs[name]["empty_returns"] = report
    if rows != expected:
        raise ValueError("wrong first zero read on retry")
    if clocks != expected_clocks:
        raise ValueError("wrong first zero clock on retry")


def review(row, text, first, saved, inspect):
    scenario, source, retry = CASES[row["lite_pause_retry"]]
    access = scenario == "lite-retry-source-hidden"
    switch = row["lite_pause_retry"].startswith("switch-")
    row["stage"] = "compare-reports"
    system_hz = row.get("system_hz", 660)
    edited = row.get("aac_edits", False)
    first_report, retry_report = text.split("Lite finished first attempt.")
    repeat = row.get("repeat")
    traced = any(row.get(key) for key in ("packet_edges", "repeat", "return_tones", "input_marker"))
    first_order = [source] * (2 if repeat in ("first", "both") else 1) if source else []
    retry_order = [retry] * (2 if repeat in ("retry", "both") else 1) if retry else []
    before = marker_counts(text, first_order, "archived", traced=traced)
    after = copied(text, retry_order, traced=traced)
    verify_repeats(first_report, retry_report, "archived", before)
    verify_repeats(retry_report, retry_report, "copied", after)
    verify_zero_returns(first_report, retry_report, "archived", before)
    verify_zero_returns(retry_report, retry_report, "copied", after)
    if access:
        from lite_pause_access import compare_reports
        compare_reports(text, before, after, switch)
        if repeat:
            for name in LABELS:
                verify_runs(retry_report, first_report, "archived", name, before[name])
                verify_runs(retry_report, retry_report, "copied", name, after[name])
    retained = 2 if row.get("two_files") else 1
    frames = interrupted_pictures(text, retained)
    pictures, = re.findall(r"^Lite saved (\d+) frames$", text, re.M)

    def verify(path, failed, count, report):
        result = dict(inputs=report, submitted=count)
        marker = None
        if switch:
            marker = ORIGINAL_MIC if failed else ALTERNATE_MIC
            result["microphone_hz"] = marker
            result["excluded_peak"] = {}
        row["stage"] = "inspect-first" if failed else "inspect-retry"

        def compare(segments, counts, separate, continuous):
            length = (sum(s["video_packets"] for s in segments)-1)*1600
            windows = length//SHORT
            if edited:
                if row.get("cut_delay_ms"):
                    text_part = first_report if failed else retry_report
                    window = saved_return(text_part, [dict(frames=n) for n in counts])
                    result["return_audio"] = return_audio(window, counts, separate, continuous)
                    if row.get("replay_return"):
                        result["return_history"] = replay_return_audio(
                            path, segments, counts, continuous, result["return_audio"]["cut_delta"])
                if row.get("players"):
                    result["players"] = players(path, segments, counts, continuous, marker)
                separate = edited_window_pcm(separate, continuous, length)
            if row.get("input_marker"):
                from lite_input_marker import check_input, marker_evidence, original_marker
                measured = original_marker(first_report if failed else retry_report, count*1600, length,
                                           separate, continuous)
                result["original_440"] = measured
                try:
                    check_input(measured, failed)
                except ValueError as error:
                    error.add_note("Original marker "+json.dumps(measured, separators=(",", ":")))
                    raise
            for label, pcm in (("mp4", separate), ("aac", continuous)):
                try:
                    weak = weak_stereo_windows(pcm, length, microphone_marker=marker, system_hz=system_hz)
                except MarkerExcess as error:
                    pair = paired_marker(separate, continuous, counts, length, error.offset, error.channel,
                                         system_hz=system_hz, edited=edited)
                    if "original_440" in result:
                        if not failed:
                            pair["original_440_window"] = marker_evidence(
                                retry_report, count*1600, length, separate, continuous, error.offset, error.channel)
                        error.add_note("Original marker "+json.dumps(result["original_440"], separators=(",", ":")))
                    error.add_note(f"Paired marker ({label}) {json.dumps(pair, separators=(',', ':'))}")
                    raise
                if switch:
                    result["excluded_peak"][label] = [
                        max(weak[key][side]["level"] for key in ("excluded_peak", "excluded_tail") if key in weak)
                        for side in ("left", "right")]
                    if not failed and label == "mp4":
                        peak, channel = max(
                            ((weak[key][side], i) for key in ("excluded_peak", "excluded_tail") if key in weak
                             for i, side in enumerate(("left", "right"))), key=lambda item: item[0]["level"])
                        result["marker_context"] = paired_marker(
                            separate, continuous, counts, length, peak["frame"], ("left", "right")[channel],
                            system_hz=system_hz, edited=edited)
                if failed and not access:
                    result[label] = interrupted(weak, windows, source)
                else:
                    order = first_order if failed else retry_order
                    try:
                        result[label] = decoded(weak, windows, order, report)
                    except ValueError as error:
                        error.add_note(f"Decoded interruptions ({label})")
                        raise
            if result["mp4"] != result["aac"]:
                raise ValueError(f"inconsistent decoded interruptions, MP4 {result['mp4']}, AAC {result['aac']}")

        checked = inspect(path, 30, count, interrupted=failed, on_decode=compare, microphone_marker=marker,
                          system_hz=system_hz, edited=edited)
        if edited:
            from retry_edits import presentation
            attempt = first_report if failed else retry_report
            result["presentation"] = presentation(attempt, checked["edits"])
            if window := saved_return(attempt, checked["edits"]):
                result["saved_return"] = window
        if "mp4" not in result or (checked["segments"] != retained if failed else checked["segments"] < 2):
            raise ValueError("unexpected number of verified MP4s")
        result.update(files=checked["segments"], pictures=checked["pictures"], windows=checked["windows"])
        return result

    row["archived"] = verify(first, True, frames, before)
    row["saved"] = verify(saved, False, int(pictures), after)
    if "Lite MP4 sync during" in text:
        from linux_encoder import finalization_report
        from rotation_timing import file_sync_timings
        for key, part in zip(("archived", "saved"), text.split("Lite finished first attempt."), strict=True):
            copied_timing = "\n".join(line[5:] for line in part.splitlines()
                                      if line.startswith(("Lite MP4 sync during", "Lite Slowest MP4 finalization")))
            peak = finalization_report(copied_timing)
            if not peak:
                raise ValueError("missing Lite finalization timing")
            row[key]["syncs"] = file_sync_timings(copied_timing, row[key]["files"], peak, complete=key == "saved")
            row[key]["finalization"] = peak
    if "Lite last packets ns" in text:
        offsets = re.findall(r"^Lite last packets ns (-?[0-9]{1,20}) (-?[0-9]{1,20})$", first_report, re.M)
        if len(offsets) != 1 or "Lite last packets ns" in retry_report:
            raise ValueError("expected last packet timings only on the interrupted attempt")
        row["archived"]["last_delivery_to_stop_ns"] = dict(zip(LABELS, map(int, offsets[0]), strict=True))
    if "Lite worker timing ns" in text:
        for key, part in (("archived", first_report), ("saved", retry_report)):
            if "Lite Playout after" in text or "Lite Peak playout" in text:
                row[key]["playout"] = playout_delay(part, row[key]["submitted"], key == "archived")
            if row.get("return_tones"):
                from lite_input_returns import verify as verify_inputs
                row[key]["coverage_wait"] = verify_inputs(part, row[key]["submitted"]*1600)
            locations = [s for s in part.splitlines() if s.startswith("Lite Longest recovered wait")]
            if locations:
                match = re.fullmatch(
                    r"Lite Longest recovered wait in full mix at 48 kHz: start frame (\d+), stable from frame (\d+), "
                    r"(\d+) missing, (\d+) briefly complete", locations[0])
                if not match or len(locations) != 1:
                    raise ValueError("invalid recovered wait location")
                start, end, missing, brief = map(int, match.groups())
                if not missing or end-start != missing+brief or brief > 479*(missing-1):
                    raise ValueError("invalid recovered wait duration")
                row[key]["recovered_wait"] = dict(start=start, end=end, missing=missing, brief=brief)
                if row.get("return_tones"):
                    if row[key]["saved_return"]["preroll"] != 0:
                        raise ValueError("pre-codec comparison requires aligned timelines")
                    row[key]["return_stages"] = return_stages(part, end)
                    row[key]["return_zeros"] = return_zeros(part, end)
                    row[key]["received_silence"] = received_silence(part, end, row[key]["return_zeros"])
            sources = [s for s in part.splitlines() if s.startswith("Lite Recovered wait loss")]
            if sources:
                match = re.fullmatch(
                    r"Lite Recovered wait loss at 48 kHz: (\d+) system only, (\d+) microphone only, (\d+) both missing",
                    sources[0])
                if not match or len(sources) != 1 or not locations:
                    raise ValueError("invalid recovered wait sources")
                counts = dict(zip(("system", "microphone", "both"), map(int, match.groups()), strict=True))
                if sum(counts.values()) != row[key]["recovered_wait"]["missing"]:
                    raise ValueError("inconsistent recovered wait sources")
                row[key]["wait_sources"] = counts
            if (timing := worker_timing(part)) is None:
                raise ValueError("missing worker timing for one attempt")
            row[key]["worker_timing_ns"] = timing


def run(lite, portal, case, *, profile=False, packet_edges=False, right_first=False, repeat=None,
        system_hz=660, retry_delay_ms=300, first_delay_ms=200, input_marker=False, aac_edits=False,
        players=False, two_files=False, cut_delay_ms=None, replay_return=False, cut_order=None,
        return_tones=False):
    from pipewire_retry_recording import trial
    row = dict(lite_pause_retry=case)
    if return_tones:
        if not cut_order:
            raise ValueError("private return tones require an explicit stereo order")
        row["return_tones"] = True
    if cut_order is not None:
        if cut_order not in ("left", "right", "parallel") or cut_delay_ms is None:
            raise ValueError("stereo order requires a timed cut")
        row.update(cut_order=cut_order, parallel_channels=cut_order == "parallel")
    if replay_return:
        if cut_delay_ms is None:
            raise ValueError("return replay requires a timed interruption")
        row["replay_return"] = True
    if cut_delay_ms is not None:
        if (case not in ("mic", "system") or not two_files or not aac_edits
                or type(cut_delay_ms) is not int or not 550 <= cut_delay_ms <= 720
                or retry_delay_ms != 300 or first_delay_ms != 200):
            raise ValueError("cut return needs two edited files on each attempt and a 550-720 ms delay")
        row.update(cut_delay_ms=cut_delay_ms, retry_delay_ms=cut_delay_ms)
    if two_files:
        if not aac_edits or case not in ("clean", "mic", "system"):
            raise ValueError("two published files require an edited link interruption")
        row["two_files"] = True
    if players:
        if not aac_edits:
            raise ValueError("players require --aac-edits")
        row["players"] = True
    # Only the marker verifier supports a separated playback tone.
    # Timed cuts and external players still analyze the 660 Hz fixture.
    separated = input_marker and system_hz == 2640 and not players and cut_delay_ms is None
    if aac_edits:
        if system_hz != 660 and not separated:
            raise ValueError("edited AAC retry analysis expects the 660 Hz system tone")
        row["aac_edits"] = True
    if input_marker:
        if case not in ("switch-clean", "switch-mic", "switch-system"):
            raise ValueError("input marker requires a microphone switch trial")
        row["input_marker"] = True
    if first_delay_ms != 200:
        if first_delay_ms != 100 or repeat not in ("first", "both"):
            raise ValueError("early first interruption requires repeated first-take outages")
        row["first_delay_ms"] = first_delay_ms
    if system_hz != 660 or retry_delay_ms != 300:
        if (not repeat and not (separated and retry_delay_ms == 300)
                or system_hz not in (660, 2640) or retry_delay_ms not in (140, 300)):
            raise ValueError("tone and timing controls require a repeated access trial")
        row.update(system_hz=system_hz, retry_delay_ms=retry_delay_ms)
    if repeat is not None:
        scenario, source, retry = CASES[case]
        if (scenario != "lite-retry-source-hidden" or not source or not retry
                or repeat not in ("first", "retry", "both")):
            raise ValueError("repeat requires an access or switch interruption pair")
        row["repeat"] = repeat
    if right_first and not packet_edges:
        raise ValueError("right-first requires packet edge tracing")
    if packet_edges:
        row["channel_order"] = ["FR", "FL"] if right_first else ["FL", "FR"]
        if CASES[case][0] != "lite-retry-source-hidden":
            raise ValueError("packet edges require an access or switch trial")
        row["packet_edges"] = True
    try:
        trial(lite.resolve(strict=True), portal.resolve(strict=True), 30, row, profile=profile or packet_edges)
    except Exception as error:
        error.add_note(row.get("stage", "setup"))
        raise
    if row["stage"] != "complete":
        raise ValueError("incomplete retry")
    return row


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lite", type=Path)
    parser.add_argument("portal", type=Path)
    parser.add_argument("case", choices=CASES)
    parser.add_argument("--profile", action="store_true", help="sample worker and xrun counters in access and switch cases")
    parser.add_argument("--packet-edges", action="store_true", help="profile and match both traced capture clocks")
    parser.add_argument("--right-first", action="store_true", help="reverse both stereo commands with --packet-edges")
    parser.add_argument("--repeat", choices=("first", "retry", "both"), help="repeat the selected temporary outage")
    parser.add_argument("--system-hz", type=int, choices=(660, 2640), default=660)
    parser.add_argument("--input-marker", action="store_true")
    parser.add_argument("--two-files", action="store_true", help="retain two edited MP4s before retry")
    parser.add_argument("--return-tones", action="store_true", help="measure pre-gain and limited recovery tones")
    parser.add_argument("--cut-order", choices=("left", "right", "parallel"), help="order of relink commands only")
    parser.add_argument("--replay-return", action="store_true", help="compare 0, 1 and 3 preceding AAC packets")
    parser.add_argument("--cut-delay-ms", type=int, help="time a relink near the first edit on both attempts")
    parser.add_argument("--players", action="store_true", help="compare edited audio in mpv and GStreamer")
    parser.add_argument("--aac-edits", action="store_true", help="check edited MP4s and both Lite reports")
    parser.add_argument("--first-delay-ms", type=int, choices=(100, 200), default=200)
    parser.add_argument("--retry-delay-ms", type=int, choices=(140, 300), default=300)
    args = parser.parse_args()
    print(json.dumps(run(args.lite, args.portal, args.case, profile=args.profile,
                         packet_edges=args.packet_edges, right_first=args.right_first, repeat=args.repeat,
                         system_hz=args.system_hz, retry_delay_ms=args.retry_delay_ms,
                         first_delay_ms=args.first_delay_ms, input_marker=args.input_marker,
                         aac_edits=args.aac_edits, players=args.players, two_files=args.two_files,
                         cut_delay_ms=args.cut_delay_ms, replay_return=args.replay_return, cut_order=args.cut_order,
                         return_tones=args.return_tones)))
