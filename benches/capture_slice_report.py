"""Compare two orders of the same four private 1080p30 audio trials."""
import argparse
from collections import Counter
import json
from pathlib import Path
import re

from capture_slice import SHORT_NS
from full_hd_one_packet_report import summarize


def measure(take):
    if take["stage"] != "complete" or "discontinuity" in take:
        raise ValueError("incomplete capture or broken clock")
    config = take["capture_slice"]
    mode = config["mode"]
    base = config["baseline_ns"]
    if (mode not in ("short", "inherited") or base <= SHORT_NS
            or config["active_ns"] != (base if mode == "inherited" else SHORT_NS)):
        raise ValueError("unverified capture time slice")
    worker = take["worker"]
    sampler = take["paired_workers"]["sampler"]
    priority = take["priority"]
    load = re.fullmatch(r"allowed=([1-9][0-9]*) encoded=([0-9]+) load_us=([0-9]+)", take["external"])
    if (not load or not take["extra_encoder"] or take["extra_encoder_fps"] != 30
            or priority["encoder_policy"] != "other" or priority["encoder_nice"] or priority["capture_nice"]
            or int(load[2]) != priority["frames"] or priority["frames"] <= 0
            or int(load[3]) != priority["cpu_ns"]//1000 or priority["cpu_ns"] <= 0
            or sampler["delay_us"] != 1000 or sampler["cpu_ns"] <= 0
            or take.get("temporary_player") is not None or take.get("audio_server_pause") is not None):
        raise ValueError("unmatched encoder or sampler load")
    if (take["first_input"] != "system" or take["quantum"] is not None or take["player_frames"] != 128
            or take["player_request"] != "128/48000"
            or take["requests"] != {"ruststudio-system": "960/48000", "ruststudio-mic": "960/48000"}
            or worker["periods"] != [dict(frames=128, cycles=worker["cycles"])]
            or worker["period_changes"] or worker["cycles"] <= 0 or not 56_000_000 <= worker["span_us"] <= 58_000_000):
        raise ValueError("unmatched audio settings or observation length")
    for i, name in enumerate(("system", "microphone")):
        sizes = take["input_sizes"][name]
        if (sizes["min_frames"] != 128 or sizes["max_frames"] != 128 or sizes["size_changes"]
                or worker["xruns"][i] != take["cycles"][name]["worker_xruns"]):
            raise ValueError("inconsistent observed packets or worker counters")
    audio = take["capture"]
    if (audio["frames"] != 1800 or not take["aac_cuts"]["edited"]
            or [s["video_packets"] for s in take["files"]] != [300]*6+[1]
            or [cut["file"] for cut in take["aac_cuts"]["cuts"]] != list(range(2, 8))):
        raise ValueError("incomplete sixty second recording")
    left, right, both = audio["system"], audio["microphone"], audio["both"]
    if not 0 <= both <= min(left, right) or left+right-both != audio["missing"]:
        raise ValueError("invalid input union")
    observed = summarize(take)
    if "packet_summary" in take and take["packet_summary"] != observed:
        raise ValueError("inconsistent saved packet summary")
    windows = observed.get("unmatched_windows", [])
    excluded = sum(w["frames"] for w in windows if w["returning"] == "outside")
    totals = dict(missing=audio["missing"], shared=both, system_only=left-both, mic_only=right-both,
                  paired=observed["matched"], unpaired=observed["unmatched"], return_outside=excluded,
                  system_xruns=worker["xruns"][0], mic_xruns=worker["xruns"][1],
                  span_us=worker["span_us"], wait_us=worker["wait_us"], cpu_us=worker["cpu_us"],
                  sampler_cpu_ns=sampler["cpu_ns"], load_frames=priority["frames"],
                  over_budget=audio["encoder"]["over_budget"],
                  drops=audio["drops"], late_slots=audio["late_slots"], repeats=audio["repeats"])
    if any(type(v) is not int or v < 0 for v in totals.values()):
        raise ValueError("invalid observation counters")
    return mode, (base, int(load[1]), take["cgroup"]["quota_us"]), totals


def compare(takes):
    if len(takes) != 4:
        raise ValueError("expected four captures")
    modes, settings, rows = zip(*(measure(t) for t in takes))
    if modes != modes[::-1] or modes[0] == modes[1]:
        raise ValueError("expected a balanced four-take order")
    if len(set(settings)) != 1:
        raise ValueError("inherited slice or CPU allocation changed")
    result = {}
    for mode in ("inherited", "short"):
        totals = Counter()
        for label, row in zip(modes, rows):
            if label == mode:
                totals.update(row)
        result[mode] = dict(totals, wait_ms_per_second=round(1000*totals["wait_us"]/totals["span_us"], 3),
                            cpu_ms_per_second=round(1000*totals["cpu_us"]/totals["span_us"], 3))
    return dict(first=modes[0], inherited_ns=settings[0][0], **result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    args = parser.parse_args()
    try:
        data = json.loads(args.report.read_bytes())
        print(json.dumps(compare(data["takes"]), indent=2))
    except (KeyError, TypeError, ValueError, IndexError, OSError) as exc:
        parser.error(str(exc))
