"""Validate bounded recording worker counters from a single Linux attempt."""

import re

from gst_trace import HARDWARE_TYPES


def verify_nice(stderr, requested, mode, frames):
    """Include the video lead, but never count a published prefix as the whole worker."""
    rows = [line for line in stderr.splitlines() if line.startswith("OpenH264 nice trial")]
    if requested is None and not rows:
        return None
    if type(requested) is not int or requested not in (0, 5) or type(frames) is not int or frames <= 0:
        raise ValueError("invalid OpenH264 nice trial")
    pictures = frames + mode.linux_lead
    if rows != [f"OpenH264 nice trial: target {requested}, pictures {pictures}, verified true"]:
        raise ValueError("unverified OpenH264 nice level or picture count")
    return dict(nice=requested, verified_pictures=pictures)


def codec_report(errors, require, *, fps=30):
    """Keep only known codec identities, version numbers and standard device identifiers."""
    if fps not in (30, 60):
        raise ValueError("unsupported preflight frame rate")
    if require is not None and require not in HARDWARE_TYPES:
        raise ValueError("unknown hardware encoder")
    factory = require or "openh264enc"
    kind = "Hardware" if require else "Software"
    checks = [line for line in errors.splitlines() if line.startswith(("Hardware preflight:", "Software preflight:"))]
    pattern = (rf"{kind} preflight: {50 * 1024 * fps // 48000} video frames and 50 AAC blocks in (\d+\.\d+) ms "
               rf"\({factory}, voaacenc\)")
    if len(checks) != 1 or not (check := re.fullmatch(pattern, checks[0])) or not 0 < float(check[1]) <= 1066.667:
        raise ValueError("missing, mismatched or late codec preflight")

    def runtime(label):
        rows = [line for line in errors.splitlines() if line.startswith(label)]
        version = r"(\d+(?:\.\d+){2,3})"
        device = ""
        if require:
            identifier = r"CUDA \d+" if require == "nvh264enc" else r"/dev/dri/(?:renderD|card)\d+"
            device = rf", device ({identifier}|unreported)"
        pattern = rf"{label} GStreamer {version}, {factory} {version}{device}, voaacenc {version}"
        if len(rows) != 1 or not (match := re.fullmatch(pattern, rows[0])):
            raise ValueError("missing or unexpected codec identity")
        core, video, *devices, audio = match.groups()
        reported = devices[0] if devices and devices[0] != "unreported" else None
        return dict(gstreamer=core, h264_plugin=video, aac_plugin=audio), reported

    versions, probe_device = runtime("Linux codecs:")
    result = dict(factory=factory, **versions)
    if require:
        active, device = runtime("Recording codecs:")
        if active != versions or (device and probe_device and device != probe_device):
            raise ValueError("runtime changed after hardware preflight")
        result.update(preflight_device=probe_device, device=device)
    elif re.search("^Recording codecs:", errors, re.M):
        raise ValueError("unexpected hardware session during software trial")
    return float(check[1]), result


def finalization_report(output):
    """One completed MP4, possibly finalized after the last frame was submitted."""
    rows = [line for line in output.splitlines() if line.startswith("Slowest MP4 finalization")]
    if not rows:
        return None
    match = re.fullmatch(
        r"Slowest MP4 finalization: segment ([1-9]\d{0,9}) took (\d{1,23}\.\d{3}) ms "
        r"\(trailer (\d{1,23}\.\d{3}), sync (\d{1,23}\.\d{3}), publication (\d{1,23}\.\d{3}) ms\)",
        rows[0])
    if len(rows) != 1 or not match:
        raise ValueError("invalid MP4 finalization report")
    segment = int(match[1])
    counts = re.findall(r"^Published video \S+ segments=(\d+) ", output, re.M)
    counts += re.findall(r"^.+: (\d+) completed MP4 segment\(s\) ", output, re.M)
    if segment > 0xffffffff or any(segment > int(count) for count in counts):
        raise ValueError("unknown finalized MP4 segment")
    # Independent rounding of the total and three components allows two microseconds.
    total, trailer, sync, publication = [int(value.replace(".", "")) for value in match.groups()[1:]]
    if abs(total - trailer - sync - publication) > 2:
        raise ValueError("inconsistent MP4 finalization timing")
    return dict(segment=segment, total_ms=total / 1000, trailer_ms=trailer / 1000,
                sync_ms=sync / 1000, publication_ms=publication / 1000)


def window_probes(output, extra, index, hardware):
    """Match OpenH264 counters to the peak work window, never a separate peak."""
    rows = [s for s in output.splitlines() if s.startswith("OpenH264 window")]
    waits = [s for s in output.splitlines() if s.startswith("OpenH264 runnable wait")]
    if not rows and not waits:
        return  # Older logs and hardware workers do not have pad measurements.
    window = extra.get("windows")
    if hardware is not None or not window or len(rows) != 1:
        raise ValueError("missing, repeated or misplaced OpenH264 window")
    first, last = window["first"], window["last"]
    inside = first <= index <= last
    bounds = f"{first}-{last}"
    row = re.fullmatch(
        rf"OpenH264 window {bounds}: (?:timing unavailable|(\d+\.\d{{3}}) ms elapsed, "
        r"(\d+\.\d{3}) ms streaming thread CPU)", rows[0])
    if not row:
        raise ValueError("invalid OpenH264 window")
    window["avc"] = None
    if row[1] is not None:
        elapsed, cpu = map(float, row.groups())
        if (elapsed > window["video_ms"] + 0.001
                or (inside and ("avc_elapsed_ms" not in extra
                                or elapsed < extra["avc_elapsed_ms"] or cpu < extra["avc_thread_ms"]))):
            raise ValueError("inconsistent OpenH264 window")
        window["avc"] = dict(elapsed_ms=elapsed, thread_ms=cpu)
    if not waits:
        return
    wait = r"(?:unavailable|(\d+) ns)"
    row = re.fullmatch(rf"OpenH264 runnable wait: frame {index} {wait}, window {bounds} {wait}", waits[0])
    if len(waits) != 1 or not row:
        raise ValueError("invalid OpenH264 runnable wait")
    single, total = (None if value is None else int(value) for value in row.groups())
    if ((single is not None and extra.get("probe_unavailable"))
            or (total is not None and (window["avc"] is None or (inside and (single is None or single > total))))):
        raise ValueError("inconsistent OpenH264 runnable wait")
    extra["runqueue_wait_ns"] = dict(slowest_frame=single, peak_window=total)


def verify_worker(output, seconds, hardware=None, *, fps=30, allow_missing_probe=False):
    if fps not in (30, 60):
        raise ValueError("unsupported encoder frame rate")
    window_ms = 12000 // fps
    # Compare the unrounded deadline to the reported nearest microsecond.
    floor_ms = (1_000_000 // fps) / 1000
    ceil_ms = (1_000_000 // fps + 1) / 1000
    row = re.search(
        rf"^Encoder worker: (\d+) frames, mean (\d+\.\d+) ms, (\d+) over 1/{fps} s, "
        r"max queue wait (\d+\.\d+) ms, slowest frame (\d+) took (\d+\.\d+) ms "
        r"\(H\.264 (\d+\.\d+), AAC (\d+\.\d+), output (\d+\.\d+) ms\)$",
        output, re.MULTILINE)
    if not row or len(re.findall(r"^Encoder worker:", output, re.M)) != 1:
        raise ValueError("missing encoder timing report")
    frames, mean, slow, wait, index, peak, video, audio, mux = map(float, row.groups())
    if (frames != seconds * fps or slow > frames or index >= frames or mean > peak
            or abs(video + audio + mux - peak) > 0.0021
            or (slow == 0 and peak > ceil_ms) or (slow > 0 and peak < floor_ms)):
        raise ValueError(f"inconsistent encoder timing: {row.group()}")
    details = re.findall(r"^\S+ on frame .*$", output, re.M)
    if len(details) != 1:
        raise ValueError("expected one encoder detail line")
    extra = {}
    if finalization := finalization_report(output):
        extra["finalization"] = finalization
    if hardware is None and allow_missing_probe and details[0] == f"OpenH264 on frame {int(index)}: timing unavailable":
        extra["probe_unavailable"] = True
    elif hardware is None:
        avc = re.fullmatch(
            r"OpenH264 on frame (\d+): (\d+\.\d+) ms elapsed, (\d+\.\d+) ms streaming thread CPU",
            details[0])
        if not avc or int(avc[1]) != index or float(avc[2]) > video + 0.001:
            raise ValueError("missing or inconsistent OpenH264 timing")
        extra.update(avc_elapsed_ms=float(avc[2]), avc_thread_ms=float(avc[3]))
    elif hardware not in HARDWARE_TYPES or details[0] != (
            f"{hardware} on frame {int(index)}: appsrc to appsink, including driver waits"):
        raise ValueError("hardware encoder or slowest frame disagrees with the worker report")
    # Older logs lack this same-frame measurement. Never sum independent maxima.
    residence = [line for line in output.splitlines() if line.startswith("Encoder residence:")]
    if residence:
        match = re.fullmatch(
            r"Encoder residence: (\d+) over 100 ms, peak (\d+\.\d+) ms on frame (\d+) "
            r"\(queue (\d+\.\d+), work (\d+\.\d+) ms\)", residence[0])
        if not match or len(residence) != 1:
            raise ValueError("invalid encoder residence report")
        count, total, at, queued, work = map(float, match.groups())
        if (count > frames or at >= frames or total < max(wait, peak) or queued > wait or work > peak
                or (at == index and work != peak) or abs(total - queued - work) > 0.0011
                or (count == 0 and total > 100) or (count > 0 and total < 100)):
            raise ValueError("inconsistent encoder residence")
        extra["residence"] = dict(over_100_ms=int(count), peak_ms=total, index=int(at),
                                  queue_ms=queued, work_ms=work)
    stages = [line for line in output.splitlines() if line.startswith("Residence stages")]
    if stages:
        match = re.fullmatch(
            r"Residence stages: frame (\d+) \(H\.264 (\d+\.\d{3}), AAC (\d+\.\d{3}), output (\d+\.\d{3}) ms\)",
            stages[0])
        if hardware is not None or len(stages) != 1 or not match or not residence or int(match[1]) != at:
            raise ValueError("invalid residence stages")
        parts = tuple(map(float, match.groups()[1:]))
        if abs(sum(parts) - work) > .0021 or (at == index and parts != (video, audio, mux)):
            raise ValueError("inconsistent residence stages")
        extra["residence"]["stages_ms"] = dict(zip(("video", "audio", "output"), parts, strict=True))
    # Older recordings predate the per-stage p95 bounds. Keep the four
    # measurements separate, since their ranks may refer to different frames.
    bounds = [line for line in output.splitlines() if line.startswith("Encoder p95")]
    if bounds:
        match = re.fullmatch(
            r"Encoder p95 upper bounds: queue (\d+\.\d{3}) ms, H\.264 (\d+\.\d{3}) ms, "
            r"work (\d+\.\d{3}) ms, residence (\d+\.\d{3}) ms", bounds[0])
        if len(bounds) != 1 or not match or "residence" not in extra:
            raise ValueError("invalid encoder p95 report")
        queue95, video95, work95, total95 = map(float, match.groups())
        peak_residence = extra["residence"]
        # Peaks round to nearest microsecond, bounds always round upward.
        if (queue95 > wait + 0.0011 or work95 > peak + 0.0011
                or total95 > peak_residence["peak_ms"] + 0.0011
                or video95 > work95 or total95 < max(queue95, work95)
                or (total95 > 100) != (peak_residence["over_100_ms"] > frames // 20)):
            raise ValueError("inconsistent encoder p95 bounds")
        extra["p95_upper_ms"] = dict(queue=queue95, video=video95, work=work95, residence=total95)
    windows = [line for line in output.splitlines() if line.startswith("Encoder windows:")]
    if windows:
        match = re.fullmatch(
            rf"Encoder windows: (\d+) of (\d+) over {window_ms} ms, frames (\d+)-(\d+) took (\d+\.\d+) ms "
            r"\(H\.264 (\d+\.\d+), AAC (\d+\.\d+), output (\d+\.\d+) ms\)", windows[0])
        if not match or len(windows) != 1:
            raise ValueError("invalid encoder windows report")
        count, length, first, last = map(int, match.groups()[:4])
        total, h264, aac, out = map(float, match.groups()[4:])
        # All durations are independently rounded to the nearest microsecond.
        if (frames < 12 or length != frames - 11 or count > length or count > slow * 12
                or last != first + 11 or last >= frames or total < peak
                or total > 12 * peak + 0.0061 or total > frames * (mean + 0.0005) + 0.0006
                or (count == 0 and total > window_ms) or (count > 0 and total < window_ms)
                or abs(total - h264 - aac - out) > 0.0021
                or (first <= index <= last and (h264 < video or aac < audio or out < mux))):
            raise ValueError("inconsistent encoder windows")
        extra["windows"] = dict(count=length, first=first, last=last,
                                peak_ms=total, video_ms=h264, audio_ms=aac, mux_ms=out)
        extra["windows"][f"over_{window_ms}_ms"] = count
    window_probes(output, extra, int(index), hardware)
    return dict(frames=int(frames), mean_ms=mean, over_budget=int(slow), max_queue_ms=wait,
                slowest_index=int(index), slowest_ms=peak, video_ms=video, audio_ms=audio,
                mux_ms=mux, **extra)


def verify_trial(output, fps, hardware=None):
    worker = verify_worker(output, 2, hardware, fps=fps)
    # No producer queue in the offline trial. Require all timing sections,
    # including the sliding window over the complete two seconds of content.
    if worker["max_queue_ms"] or "windows" not in worker or "residence" not in worker:
        raise ValueError("missing or inconsistent offline encoder counters")
    return worker


def _retry_unread(rows, phases, *, following=False):
    """Match optional snapshots to the exact attempt that polled the inputs."""
    counts = r"ready ([0-9]{1,3}) to ([0-9]{1,3}), gained ([0-9]{1,3}), expired ([0-9]{1,3}), invalidated ([0-9]{1,3})"
    prefix, key = ("next mix", "next_mix") if following else ("unread", "unread")
    pattern = rf"Encoder retry {prefix}: (recovered|timeout) slot ([0-9]{{1,10}}), system {counts}, microphone {counts}"
    for line in rows:
        match = re.fullmatch(pattern, line)
        if not match or match[1] not in phases:
            raise ValueError("malformed or orphaned retry snapshot")
        phase = phases[match[1]]
        if following and (match[1] != "recovered" or "unread" not in phase):
            raise ValueError("missing successful retry before mix snapshot")
        if key in phase or int(match[2]) != phase["slot"]:
            raise ValueError("repeated or mismatched retry snapshot")
        unread = {}
        for name, offset in (("system", 2), ("microphone", 7)):
            before, after, gained, expired, invalidated = map(int, match.groups()[offset:offset + 5])
            if (before + gained > 480 or expired + invalidated > before
                    or after != before + gained - expired - invalidated
                    or (following and phase["unread"][name]["after"] != before)
                    or (not following and not phase[name + "_packets"] and (gained or expired or invalidated))):
                raise ValueError("inconsistent unread coverage")
            unread[name] = dict(before=before, after=after, gained=gained, expired=expired, invalidated=invalidated)
        phase[key] = unread


def retry_phases(output, limit, *, interrupted=None):
    """Check producer wall time independently of overlapping encoder work."""
    rows = [line for line in output.splitlines() if line.startswith("Encoder retry phases")]
    counters = [line for line in output.splitlines() if line.startswith("Encoder retry thread")]
    if counters and len(counters) != len(rows):
        raise ValueError("incomplete retry thread readings")
    unread = [line for line in output.splitlines() if line.startswith("Encoder retry unread")]
    next_mix = [line for line in output.splitlines() if line.startswith("Encoder retry next mix")]
    if not rows:
        if unread or next_mix:
            raise ValueError("missing retry phases for unread coverage")
        return None
    number = r"([0-9]{1,29})"
    pattern = (rf"Encoder retry phases: (recovered|timeout) slot {number}, elapsed {number} ns, "
               rf"budget {number} ns, (?:{number} waits, )?{number} polls, {number} signals, vacancy {number} ns, "
               rf"audio {number} ns \(lock {number}, drain {number}\), system {number} packets "
               rf"{number} gaps, microphone {number} packets {number} gaps, crossed (none|retry|vacancy|audio)(, skipped expired poll)?")
    result = {}
    for line in rows:
        match = re.fullmatch(pattern, line)
        if not match or match[1] in result:
            raise ValueError("malformed or repeated retry phases")
        kind, slot, elapsed, budget, reported, *values, crossed, skipped = match.groups()
        slot, elapsed, budget = map(int, (slot, elapsed, budget))
        polls, signals, vacancy, audio, lock, drain, system, system_gaps, mic, mic_gaps = map(int, values)
        timeout = kind == "timeout"
        other = elapsed - vacancy - audio
        # Legacy traces always polled once per wait, even after a notification.
        waits = int(reported) if reported is not None else polls
        # The last wait can also end without a poll when the hard deadline
        # has already passed. Earlier notifications were all stale then.
        direct = waits == polls + 1 and not skipped
        if (not 12 <= slot < limit or budget > 100_000_000 or not 1 <= waits <= 0xffffffff
                or polls not in (waits, waits - 1) or signals > waits
                or (skipped and (not timeout or waits != polls + 1 or crossed == "audio"))
                or (direct and (not signals or crossed == "audio"))
                or (reported is not None and not direct and crossed == "vacancy" and signals == waits)
                or (not polls and (audio or system or mic))
                or system_gaps > system or mic_gaps > mic
                or max(system, mic) >= 1 << 64 or lock + drain > audio or other < 0
                or timeout != (elapsed > budget) or timeout != (crossed != "none")
                or (crossed == "audio" and not audio) or (crossed == "vacancy" and not vacancy)
                or (crossed == "retry" and not other)):
            raise ValueError("inconsistent retry phases")
        result[kind] = dict(slot=slot, elapsed_ns=elapsed, budget_ns=budget, polls=polls, signals=signals,
                            vacancy_ns=vacancy, audio_ns=audio, lock_ns=lock, drain_ns=drain, other_ns=other,
                            system_packets=system, system_gaps=system_gaps, microphone_packets=mic,
                            microphone_gaps=mic_gaps, crossed=crossed, overrun_ns=max(0, elapsed - budget))
        if reported is not None:
            result[kind].update(waits=waits, direct_retry=direct, stale_signals=signals - int(direct))
            if skipped:
                result[kind]["skipped_expired_poll"] = True

    if counters:
        for (kind, row), line in zip(result.items(), counters, strict=True):
            prefix = f"Encoder retry thread: {kind} slot {row['slot']}, vacancy "
            sample = r"CPU (unavailable|\d{1,20}) ns, runnable wait (unavailable|\d{1,20}) ns"
            reading = re.fullmatch(re.escape(prefix) + sample + rf", audio (?:skipped|{sample})", line)
            if not reading or (reading[3] is None) != (row["polls"] == 0):
                raise ValueError("invalid retry thread phase")
            values = [None if field in (None, "unavailable") else int(field) for field in reading.groups()]
            if any(n is not None and n >= 2**64 for n in values):
                raise ValueError("out-of-range retry thread cost")
            row["thread"] = dict(vacancy=dict(cpu_ns=values[0], runnable_wait_ns=values[1]),
                                 audio=dict(cpu_ns=values[2], runnable_wait_ns=values[3]) if row["polls"] else None)
    _retry_unread(unread, result)
    _retry_unread(next_mix, result, following=True)
    failure = interrupted or {}
    slots = failure.get("wake", {}).get("slots", limit)
    recovered, timeout = result.get("recovered"), result.get("timeout")
    submitted = timeout["slot"] if timeout else slots
    if recovered and recovered["slot"] >= submitted:
        raise ValueError("recovery outside submitted slots")
    summaries = [line for line in output.splitlines() if line.startswith("Encoder queue recovered")]
    if summaries:
        summary = re.fullmatch(r"Encoder queue recovered on ([1-9]\d{0,9}) intervals, longest retry "
                               r"(\d{1,3}\.\d{3}) ms", summaries[0])
        if (len(summaries) != 1 or not summary or not recovered or int(summary[1]) > submitted - 12
                or abs(int(summary[2].replace(".", "")) * 1000 - recovered["elapsed_ns"]) > 500):
            raise ValueError("retry phases disagree with recovery summary")
    if timeout:
        retry = failure.get("encoder_retry")
        excess = re.findall(r"missed the 100 ms playout limit by (\d{1,23}\.\d{3}) ms\.", output)
        if (failure.get("reason") != "encoder_queue" or len(excess) != 1
                or abs(int(excess[0].replace(".", "")) * 1000 - timeout["overrun_ns"]) > 500
                or ("wake" in failure and slots != timeout["slot"] + 1)
                or failure.get("encoder", {}).get("frames", 0) > timeout["slot"]
                or (retry and (timeout["slot"] != retry["slot"]
                               or abs(round(retry["waited_ms"] * 1e6) - timeout["elapsed_ns"]) > 500))):
            raise ValueError("retry phases disagree with encoder timeout")
    elif failure.get("reason") == "encoder_queue":
        raise ValueError("missing terminal retry phases")
    return result
