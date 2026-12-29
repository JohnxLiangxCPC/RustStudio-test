"""Pair synthetic MP4 cuts by input event, frame rate, AAC policy and capture CPU."""
import argparse
from itertools import product
import json
from math import sqrt
from pathlib import Path
from statistics import median


def parse(line):
    tag, rate, policy, edited, full, shared, *values = line.split()
    if (tag != "MATCH" or rate not in ("30", "60") or policy not in ("hide", "destroy")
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
    capture, external = counts["cpus"]
    if (capture == external) != bool(int(shared)):
        raise ValueError("incorrect external CPU")
    expected = (1 if policy == "hide" else 2)*48000 + 6*(48000//rate)
    system, mic, both = counts["missing"]
    if (counts["mix"] != (expected,) or both > min(system, mic) or system + mic - both > expected
            or counts["cycles"][0] < 2 or min(counts["packets"]) < 2
            or any(j >= p for j, p in zip(counts["jumps"], counts["packets"]))
            or any(counts[k][0] == 0 for k in ("wall_us", "slices", "load_us", "encoded"))):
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
                     wait=counts["wait_us"][0], encoded=counts["encoded"][0])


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


def recovered(rows):
    """Count only complete 10 ms returns and compare identical AAC positions."""
    if any(r["recovery"] is None for r in rows.values()):
        raise ValueError("recovery analysis needs measured recovery blocks")

    def timing(group):
        starts, closed, waits, maxima, near = zip(*(r["recovery"] for r in group))
        count = sum(closed)
        return dict(episodes=sum(starts), confirmed=count, open=sum(starts)-count,
                    near=sum(near), mean_ms=round(sum(waits)/(48*count), 4) if count else None,
                    maximum_ms=round(max(maxima)/48, 4) if count else None)

    def compare(group, region):
        # Pool energy across equal-length blocks. The seam control uses
        # every second file even when neither input had a loss.
        blocks = 0
        sums = [0]*6
        for key, row in group:
            _, complete, _, _, near = row["recovery"]
            blocks += (complete-near, near, int(key[1] == "destroy"))[region]
            for i in range(6):
                sums[i] += row["playback"][6*region+i]
        if not blocks:
            return None

        def ratio(a, b):
            return [round(sqrt(sums[a+i]/sums[b+i]), 6) if sums[b+i] else None for i in (0, 1)]

        return dict(blocks=blocks, continuous_to_mix=ratio(2, 0), split_to_continuous=ratio(4, 2))

    result = {}
    for flag, name in enumerate(("separate", "shared")):
        result[name] = timing(r for key, r in rows.items() if key[4] == flag)
    for flag, name in enumerate(("plain", "edited")):
        group = [(key, r) for key, r in rows.items() if key[2] == flag]
        result[name] = dict(away=compare(group, 0), near=compare(group, 1), seam=compare(group, 2))
    return result


def report(lines, *, publication=False, recovery=False):
    if publication and recovery:
        raise ValueError("choose one comparison")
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
    if recovery:
        result.update(recovered(rows))
        return result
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
    view.add_argument("--recovery", action="store_true",
                      help="compare stable returns with continuous and per-file AAC decodes")
    view.add_argument("--publication", action="store_true",
                      help="compare saved and later losses, and decoded levels in the same take")
    args = parser.parse_args()
    print(json.dumps(report(args.results.read_text().splitlines(), publication=args.publication,
                            recovery=args.recovery), indent=2))
