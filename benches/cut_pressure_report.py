"""Pair synthetic MP4 cuts by input event, frame rate, AAC policy and capture CPU."""
import argparse
from itertools import product
import json
import re
from math import sqrt
from pathlib import Path
from statistics import median


def parse(line, *, unpinned=False):
    tag, rate, policy, edited, full, shared, *values = line.split()
    expected_tag = "UNPINNED" if unpinned else "MATCH"
    if (tag != expected_tag or rate not in ("30", "60") or policy not in ("hide", "destroy")
            or any(flag not in ("0", "1") for flag in (edited, full, shared))):
        raise ValueError("unexpected interruption condition")
    rate = int(rate)
    counts = {}
    for field in values:
        name, raw = field.split("=")
        if name in counts or not all(v.isascii() and v.isdecimal() for v in raw.split("/")):
            raise ValueError("invalid or repeated measurement")
        counts[name] = tuple(map(int, raw.split("/")))
    shapes = dict(cpus=2, encoded=1, load_us=1, mix=1, packets=2, jumps=2, missing=3,
                  cycles=1, xruns=2, wall_us=1, cpu_us=1, wait_us=1, slices=1)
    if unpinned:
        del shapes["cpus"]
        shapes["allowed"] = 1
    if "retained" in counts or "energy" in counts:
        shapes.update(retained=4, energy=16)
    if "recovery" in counts or "playback" in counts:
        shapes.update(recovery=5, playback=18, retained=4, energy=16)
    if "first" in counts:
        shapes["first"] = 8
    if "quantum" in counts:
        shapes["quantum"] = 1
        if counts["quantum"] not in ((128,), (256,), (512,)):
            raise ValueError("unrecognized graph period")
    if {k: len(v) for k, v in counts.items()} != shapes:
        raise ValueError("missing or unexpected measurement")
    if unpinned:
        capture = external = None
        if (counts["allowed"][0] < 2 or counts.get("quantum") not in ((128,), (256,))
                or not {"recovery", "retained", "first"} <= counts.keys()):
            raise ValueError("incomplete unpinned observations")
    else:
        capture, external = counts["cpus"]
        if (capture == external) != bool(int(shared)):
            raise ValueError("incorrect external CPU")
    loaded = not unpinned or shared == "1"
    if any(bool(counts[k][0]) != loaded for k in ("encoded", "load_us")):
        raise ValueError("unexpected encoder progress")
    expected = (1 if policy == "hide" else 2)*48000 + 6*(48000//rate)
    system, mic, both = counts["missing"]
    if (counts["mix"] != (expected,) or both > min(system, mic) or system + mic - both > expected
            or counts["cycles"][0] < 2 or min(counts["packets"]) < 2
            or any(j >= p for j, p in zip(counts["jumps"], counts["packets"]))
            or any(counts[k][0] == 0 for k in ("wall_us", "slices"))):
        raise ValueError("inconsistent mixed duration, coverage or load")
    if "retained" in counts:
        saved = (48000 if policy == "hide" else 96000) - 1600
        available = (expected-system-mic+both, system-both, mic-both, both)
        retained = counts["retained"]
        power = counts["energy"]
        if (sum(retained) != saved or any(a > b for a, b in zip(retained, available))
                or any(power[12:14])):
            raise ValueError("inconsistent confirmed mix")
        for i, length in enumerate(retained):
            signal = power[4*i:4*i+4]
            if (not length and any(signal)) or any(v > length*10**9 for v in signal[:2]):
                raise ValueError("inconsistent input energy")
    if "recovery" in counts:
        episodes, complete, wait, longest, near = counts["recovery"]
        losses = sum(counts["retained"][1:])
        if (bool(episodes) != bool(losses) or episodes > losses
                or episodes-complete not in (0, 1) or near > complete
                or complete*480 > counts["retained"][0]
                or wait + complete*480 + episodes-complete > saved
                or (complete and not 1 <= longest <= wait <= complete*longest)
                or (not complete and (longest or wait))
                or (complete == episodes and wait < losses)):
            raise ValueError("inconsistent recovery timing")
        if policy == "hide" and near:
            raise ValueError("unexpected recovery at a missing second file")
        for i, n in enumerate((complete-near, near, int(policy == "destroy"))):
            power = counts["playback"][6*i:6*i+6]
            if (not n and any(power)) or any(v > n*480*10**9 for v in power[:2]):
                raise ValueError("inconsistent recovery energy")
    if "first" in counts:
        saved = (48000 if policy == "hide" else 96000) - 1600
        for i, jumps in enumerate(counts["jumps"]):
            parts = counts["first"][4*i:4*i+4]
            if ((jumps == 0 and any(parts)) or (jumps > 0 and sum(parts) <= 96)
                    or parts[1] > saved or parts[2] > expected-saved
                    or (parts[0] and any(parts[2:]) and parts[1] != saved)
                    or (parts[3] and any(parts[:2]) and parts[2] != expected-saved)):
                raise ValueError("inconsistent first jump")
    key = (rate, policy, int(edited), int(full), int(shared))
    return key, dict(recovery=counts.get("recovery"), playback=counts.get("playback"),
                     retained=counts.get("retained"), energy=counts.get("energy"),
                     first=counts.get("first"), quantum=counts.get("quantum", (None,))[0], capture=capture, external=external, mixed=expected, both=both,
                     missing=system + mic - both, xruns=counts["xruns"], jumps=counts["jumps"],
                     wait=counts["wait_us"][0], encoded=counts["encoded"][0],
                     allowed=counts.get("allowed", (None,))[0], wall=counts["wall_us"][0],
                     cpu=counts["cpu_us"][0], load_us=counts["load_us"][0])


def unpinned_report(lines):
    """Use one inherited-affinity matrix and pair like-for-like MP4 cuts."""
    from cut_pressure import blocks
    plan = [(period, case[:-1]) for period, group in blocks(None, True) for case in group]
    batch = allowed = None
    rows = {}
    for line in lines:
        match = re.fullmatch(r"(.+) batch=([0-9a-f]{32}) index=([0-9]+)", line)
        if not match or (batch is not None and batch != match[2]):
            raise ValueError("expected one unpinned batch")
        batch = match[2]
        key, row = parse(match[1], unpinned=True)
        condition = row["quantum"], key
        index = int(match[3])
        if index >= len(plan) or plan[index] != condition or condition in rows:
            raise ValueError("duplicate or out-of-order unpinned condition")
        if allowed is not None and allowed != row["allowed"]:
            raise ValueError("allowed CPU count changed")
        allowed = row["allowed"]
        rows[condition] = row
    if len(rows) != len(plan):
        raise ValueError("expected all 64 unpinned recordings")

    def stats(group):
        saved = [sum(r["retained"][1:]) for r in group]
        missing = sum(r["missing"] for r in group)
        return dict(mixed=sum(r["mixed"] for r in group), missing=missing,
                    both=sum(r["both"] for r in group), affected=sum(r["missing"] > 0 for r in group),
                    saved_missing=sum(saved), saved_affected=sum(n > 0 for n in saved),
                    later_missing=missing-sum(saved),
                    xruns=[sum(r["xruns"][i] for r in group) for i in (0, 1)],
                    jumps=[sum(r["jumps"][i] for r in group) for i in (0, 1)],
                    median_cpu_us=median(r["cpu"] for r in group),
                    median_wait_us=median(r["wait"] for r in group),
                    median_wall_us=median(r["wall"] for r in group),
                    encoded=sum(r["encoded"] for r in group), load_us=sum(r["load_us"] for r in group))

    result = []
    for quantum, full in product((128, 256), (0, 1)):
        keys = list(product((30, 60), ("hide", "destroy"), (0, 1)))
        baseline, load = [[rows[quantum, k+(full, flag)] for k in keys] for flag in (0, 1)]
        delta = [b["wait"]-a["wait"] for a, b in zip(baseline, load, strict=True)]
        result.append(dict(quantum=quantum, queued=12*full, allowed=allowed,
                           baseline=stats(baseline), load=stats(load),
                           median_delta_us=median(delta), longer=sum(d > 0 for d in delta),
                           shorter=sum(d < 0 for d in delta)))
    return result


def published(group):
    """Separate saved losses from later mixer reads, once per sample position."""
    if any(r["retained"] is None for r in group):
        raise ValueError("publication analysis needs decoded audio coverage")
    saved = sum(sum(r["retained"]) for r in group)
    incomplete = sum(sum(r["retained"][1:]) for r in group)
    shared = sum(r["retained"][3] for r in group)
    ratios = [[], []]
    for row in group:
        present, _, _, absent = row["retained"]
        if not present or not absent:
            continue
        for side in (0, 1):
            # Compare the same decoded channel within this take. Keep a
            # measured zero in a gap distinct from an unusable reference.
            baseline = row["energy"][2+side]
            if baseline > 0:
                ratio = sqrt(row["energy"][14+side]*present/(baseline*absent))
                ratios[side].append(ratio)
    return dict(saved_frames=saved,
                with_saved_loss=sum(any(r["retained"][1:]) for r in group),
                only_later_loss=sum(r["missing"] > 0 and not any(r["retained"][1:]) for r in group),
                saved_missing=incomplete, saved_shared=shared,
                later_missing=sum(r["missing"] for r in group)-incomplete,
                later_shared=sum(r["both"] for r in group)-shared,
                compared=[len(r) for r in ratios],
                median_decoded_fraction=[round(median(r), 6) if r else None for r in ratios])


def report(lines, *, publication=False):
    rows = {}
    for line in lines:
        key, row = parse(line)
        if key in rows:
            raise ValueError("duplicate interruption")
        rows[key] = row
    if len(rows) != 32:
        raise ValueError("expected all 32 recordings")
    blocks = list(product((30, 60), ("hide", "destroy"), (0, 1)))
    cpus = {row["capture"] for row in rows.values()}
    if len(cpus) != 2:
        raise ValueError("expected two capture CPUs")
    for key in blocks:
        group = [rows[key + tail] for tail in product((0, 1), repeat=2)]
        if (len({r["capture"] for r in group}) != 1
                or {r["external"] for r in group} != cpus):
            raise ValueError("changed CPU placement inside quartet")
    if any(sum(r["capture"] == cpu for r in rows.values()) != 16 for cpu in cpus):
        raise ValueError("unbalanced capture CPUs")

    def levels(group):
        # Pool sample energy before taking a square root. Do not average
        # unequal-length RMS values or interpret an empty group as silence.
        result = {}
        for i, name in enumerate(("both_present", "system_missing", "mic_missing", "both_missing")):
            frames = sum(r["retained"][i] for r in group)
            if frames:
                sums = [sum(r["energy"][4*i+j] for r in group) for j in range(4)]
                result[name] = [frames, *(round(sqrt(x/(10**9*frames)), 6) for x in sums)]
        return result

    if len({row["retained"] is None for row in rows.values()}) != 1:
        raise ValueError("incomplete media observations")

    def aggregate(group):
        result = dict(mixed=sum(r["mixed"] for r in group),
                    missing=sum(r["missing"] for r in group),
                    both=sum(r["both"] for r in group),
                    affected=sum(r["missing"] > 0 for r in group),
                    xruns=[sum(r["xruns"][i] for r in group) for i in range(2)],
                    jumps=[sum(r["jumps"][i] for r in group) for i in range(2)],
                    median_wait_us=median(r["wait"] for r in group),
                    encoded=sum(r["encoded"] for r in group))

        if group[0]["retained"] is not None:
            result["levels"] = levels(group)
        return result

    periods = {row["quantum"] for row in rows.values()}
    if len(periods) != 1:
        raise ValueError("recordings have inconsistent graph periods")
    if len({row["first"] is None for row in rows.values()}) != 1:
        raise ValueError("incomplete first jump observations")
    if len({row["recovery"] is None for row in rows.values()}) != 1:
        raise ValueError("incomplete recovery observations")
    result = dict(quantum=periods.pop())
    if publication:
        for flag, name in enumerate(("separate", "shared")):
            group = [r for key, r in rows.items() if key[-1] == flag]
            result[name] = published(group)
            result[name]["levels"] = levels(group)
        return result
    if all(row["first"] is not None for row in rows.values()):
        result["first_jumps"] = [
            dict(observed=sum(bool(r["jumps"][side]) for r in rows.values()),
                 frames=[sum(r["first"][4*side+j] for r in rows.values()) for j in range(4)])
            for side in (0, 1)]
    for full in (0, 1):
        separate, shared = [[rows[key + (full, flag)] for key in blocks] for flag in (0, 1)]
        deltas = [b["wait"]-a["wait"] for a, b in zip(separate, shared)]
        result["full" if full else "empty"] = dict(
            separate=aggregate(separate), shared=aggregate(shared),
            longer_shared_wait=sum(d > 0 for d in deltas), median_delta_us=median(deltas))
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("results", type=Path)
    view = parser.add_mutually_exclusive_group()
    view.add_argument("--publication", action="store_true",
                        help="compare saved and later losses, and decoded levels in the same take")
    view.add_argument("--unpinned", action="store_true",
                      help="compare recording alone with additional unpinned x264 pressure")
    args = parser.parse_args()
    if args.unpinned:
        print(json.dumps(unpinned_report(args.results.read_text().splitlines()), indent=2))
        raise SystemExit(0)
    print(json.dumps(report(args.results.read_text().splitlines(), publication=args.publication), indent=2))
