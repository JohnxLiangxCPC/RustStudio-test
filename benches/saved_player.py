"""Two unforced Linux Lite saves with continuous playback and a competing encoder."""
import argparse
import json
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import time

from full_hd_lock import verify_locks
from lite_compare import check, verify_return, worker_rates
from lite_pause_retry import first_partial
from lite_preview_restart import EXTRA, verify_player
from preview_pressure import frame_deltas, period_cases
from preview_watch import timeline
from worker_trace_pair import NODES, REMOTE, sample, stop


def observe(graph, task, period, audio, load, *, seconds):
    """Sample the running graph. These timestamps do not locate decoded samples."""
    with tempfile.TemporaryFile() as raw, task.open("rb", buffering=0) as capture, \
            (load.server[0] / "schedstat").open("rb", buffering=0) as server:
        profiler = subprocess.Popen(["pw-profiler", "-J", "-r", REMOTE], env=audio,
                                    stdout=raw, stderr=subprocess.DEVNULL)
        try:
            time.sleep(.12)
            load.checkpoint(task)
            before = [sample(f) for f in (capture, server)]
            time.sleep(seconds)
            after = [sample(f) for f in (capture, server)]
            load.checkpoint(task)
            time.sleep(.10)
            profiler.send_signal(signal.SIGINT)
            if profiler.wait(timeout=2):
                raise ValueError("profiler did not finish")
            raw.seek(0)
            records = json.load(raw)
        finally:
            stop(profiler)
    left, right = before[-1][1], after[0][0]
    streams, cycles, repeated = timeline(records, graph, left, right, period, extra=EXTRA)
    xruns = {}
    for role, rows in streams.items():
        if rows is None:
            xruns[role] = None
            continue
        if rows[0][0] > left + 50_000_000 or rows[-1][0] < right - 50_000_000:
            raise ValueError("incomplete recording clock coverage")
        if any(a[2][0] > b[2][0] for a, b in zip(rows, rows[1:])):
            raise ValueError("recording xrun reset")
        xruns[role] = rows[-1][2][0] - rows[0][2][0]
    waits = [b[2][1] - a[2][1] for a, b in zip(before, after, strict=True)]
    if min(waits) < 0:
        raise ValueError("recording scheduling reset")
    return dict(observed_ns=right-left, cycles=cycles, repeated=repeated, xruns=xruns,
                capture_wait_ns=waits[0], server_wait_ns=waits[1])


def clean_pair(text, folders, inspect, period, cpus, hold_first, mode):
    """A pair without saved holes has per-take rates but no comparison button."""
    def lines(prefix):
        return re.findall(r"^Lite " + prefix + r" (.*)$", text, re.M)

    if (text.splitlines().count("Lite clean pair") != 1 or lines("comparison")
            or lines("saved holes") != ["0 0 0"] * 2
            or lines("saved packets") != [f"{period} {period}"] * 4
            or any(lines(k+" worker CPUs") != [str(cpus)] * 2 for k in ("opened", "saved"))):
        raise ValueError("inconsistent clean pair")
    counts = re.findall(r"^Lite saved (\d+) frames$", text, re.M)
    result = []
    for path, count, rate, saved, recording in zip(folders, counts, lines("rates"), lines("saved scheduling"),
                                                   lines("recording scheduling"), strict=True):
        decoded = inspect(path, 30, int(count))
        expected = (f"Saved buffer gaps  ·  {mode}  ·  {decoded['pictures']/30:.3f} s  ·  ms/min"
                    "  ·  System 0.00  ·  Mic 0.00  ·  Both 0.00  ·  Either input (overlap counted once) 0.00")
        if rate != expected:
            raise ValueError("clean rate disagrees with decoded duration")
        result.append(dict(holes=[0, 0, 0], packets=[str(period)] * 2, decoded=decoded, rates=rate,
                           worker=worker_rates(saved), recording_worker=worker_rates(recording, "after preview"),
                           worker_cpus_at_open=cpus, worker_cpus_at_stop=cpus, steady_requested=hold_first != bool(result)))
    return result


def review(text, folders, inspect, period, cpus, *, hold_first=False, mode="720p30"):
    requests = ["1", "0"] if hold_first else ["0", "1"]
    if len(folders) != 2 or re.findall(r"^Lite period request (.*)$", text, re.M) != requests:
        raise ValueError("expected ordinary and locked saves")
    if "Lite clean pair" in text:
        takes = clean_pair(text, folders, inspect, period, cpus, hold_first, mode)
    else:
        takes = check(text, folders, inspect, expected_cpus=cpus, hold_second=not hold_first,
                      hold_first=hold_first, require_first_gap=False, mode=mode)
        if not any(any(t["holes"]) for t in takes):
            raise ValueError("unexpected empty comparison")
    verify_return(text, period, period, takes)
    for take in takes:
        if take["recording_worker"] is None:
            raise ValueError("missing worker counters after preview")
    return takes


def exercise(row, folder, proc, log, connect, wait, dump, audio, load, player, extra, inspect):
    from pipewire_retry_recording import capture_task

    period = row["save_player"]
    owners, folders, samples = [], [], []
    previous = None
    try:
        extended = "hold_first" in row
        full_hd = row.get("full_hd_pair", False)
        seconds = 27.36 if full_hd else 3.36 if extended else .36
        hold_first = row.get("hold_first", False)
        for locked in (hold_first, not hold_first):
            graph = connect(previous[NODES[1]][1] if previous else None)
            if previous and (any(previous[k][1] == graph[k][1] for k in NODES)
                             or any(previous[k] != graph[k] for k in ("tone-mic", "pw-play", EXTRA))):
                raise ValueError("unexpected source replacement or stream reuse")
            previous = graph
            take = first_partial(folder, wait)
            if take in folders:
                raise ValueError("saved folder reused")
            folders.append(take)
            objects = dump()
            verify_player(objects, graph, period)
            owners.append(verify_locks(objects, locked))
            samples.append(observe(graph, capture_task(objects, graph), period, audio, load, seconds=seconds))
            segments = range(28, 31) if full_hd else [4 if extended else 1]
            if not any((take / f"{segment:05d}.partial.mp4").exists() for segment in segments):
                raise ValueError("clock observation ended in the wrong segment")
        if proc.wait(timeout=12) or set(folder.iterdir()) != set(folders):
            raise ValueError("incomplete pair of saves")
        objects = dump()
        owners.append(verify_locks(objects, False))
        verify_player(objects, graph, period)
        if player.poll() is not None or extra.poll() is not None:
            raise ValueError("playback exited during recording")
    except Exception:
        log.seek(0)
        panic = re.search(r"panicked at ([a-zA-Z0-9/_.:-]+)", log.read())
        if panic:
            raise ValueError(f"save failed at {panic[1]}") from None
        raise

    edited = row.get("aac_edits", False)

    def decode(path, fps, count):
        if edited:
            from saved_aac_history import inspect_edited
            return inspect_edited(inspect, path, fps, count)
        return inspect(path, fps, count, expected_size=(1920, 1080) if full_hd else (1280, 720),
                       on_audio=lambda audio, _: {m: audio[m] for m in ("independent", "continuous")})

    log.seek(0)
    text = log.read()
    takes = review(text, folders, decode, period, len(load.allowed), hold_first=hold_first,
                   mode="1080p30" if full_hd else "720p30")
    if edited:
        from saved_aac_history import verify_edits
        verify_edits(text, takes)
    for take, point, progress in zip(takes, samples, frame_deltas(load.frames), strict=True):
        if extended and (take["decoded"]["segments"] != (31 if full_hd else 5)
                         or take["decoded"]["pictures"] < (903 if full_hd else 123)
                         or point["observed_ns"] < (27_300_000_000 if full_hd else 3_300_000_000)):
            raise ValueError("incomplete extended save")
        take.update(sample=point, encoder_progress=progress)
    if full_hd:
        from saved_player_compare import measure
        for item, locked in zip(takes, (hold_first, not hold_first), strict=True):
            item["metrics"] = measure(item, period, locked, full_hd=True)
    row.update(owners=owners, takes=takes)


def order_cases():
    """Interleave opposite orders on the same worker and reverse precedence on CPU one."""
    pairs = []
    for index, (period, _) in enumerate(period_cases(), 1):
        if period in (256, 512):
            first = index % 2 == 0
            pairs.extend(((index, first), (index, not first)))
    return pairs


def run(lite, portal, index, *, hold_first=None, full_hd=False, aac_edits=False):
    from pipewire_retry_recording import trial

    if type(index) is not int or not 1 <= index <= len(period_cases()):
        raise ValueError("invalid recording load case")
    row = dict(save_player=period_cases()[index-1][0], load_case=index)
    if type(aac_edits) is not bool or (aac_edits and full_hd is not True):
        raise ValueError("AAC history needs a Full HD pair")
    if aac_edits:
        row["aac_edits"] = True
    if hold_first is not None:
        if type(hold_first) is not bool or (index, hold_first) not in order_cases():
            raise ValueError("unexpected period order case")
        row["hold_first"] = hold_first
    if full_hd:
        if hold_first is None or period_cases()[index-1] != (512, 10):
            raise ValueError("expected Full HD on a 512-frame graph with encoder nice 10")
        row["full_hd_pair"] = True
    trial(lite.resolve(strict=True), portal.resolve(strict=True), 30, row, profile=True)
    return row


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("lite", type=Path)
    parser.add_argument("portal", type=Path)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--both-orders", action="store_true", help="compare four cuts in both toggle orders")
    group.add_argument("--full-hd", action="store_true", help="verify thirty cuts per 1080p30 take")
    parser.add_argument("--aac-edits", action="store_true", help="compare AAC history with fresh packet starts")
    args = parser.parse_args()
    if args.aac_edits and not args.full_hd:
        parser.error("--aac-edits requires --full-hd")
    cases = order_cases() if args.both_orders else [(i, None) for i in range(1, len(period_cases())+1)]
    if args.full_hd:
        cases = [(4, False), (4, True)]
    for index, first in cases:
        result = run(args.lite, args.portal, index, hold_first=first, full_hd=args.full_hd, aac_edits=args.aac_edits)
        print(json.dumps(result), flush=True)
