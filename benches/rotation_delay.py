"""Calibrate one Linux worker cut using a separate, test-only release build."""
import argparse
import json
import os
from pathlib import Path

from native_external_load import run as capture
from rotation_timing import UnexpectedQueueTimeout


VARIABLE = "RUSTSTUDIO_TEST_CUT_PAUSE"
STAGES = ("trailer", "sync", "publication", "other_output")
DELAY_NS = 189_000_000


THREAD_CASES = ("sync1", "cpu-sync1", "sync3", "cpu-sync3")
SYNC_PAUSES = ("sync1", "sync2", "sync3")
SYNC_DELAY_US = 206_608


def plans(*, sync_phases=False, sync_thread=False):
    cases = SYNC_PAUSES if sync_phases else STAGES
    order = (None, *(THREAD_CASES if sync_thread else cases))
    for number, pause in enumerate(order + order[::-1], 1):
        yield dict(number=number, fps=30, nice=0, external_nice=0, worker_nice=0, period=256, pause=pause,
                   **(dict(sync_thread=True) if sync_thread else {}))


def timeout_plans(*, interrupt=False, edits=False):
    if edits and not interrupt:
        raise ValueError("edited timeout needs an input interruption")
    for number, load in enumerate((None, 0, 0, None), 1):
        yield dict(number=number, fps=60, nice=0, external_nice=load, worker_nice=0, period=256,
                   pause="timeout", sync_timeout=True, **(dict(timeout_edits=True) if edits else {}),
                   **(dict(timeout_cut="microphone" if number in (1, 3) else "system") if interrupt else {}))


def pressure_plans():
    # At 60 fps, 13 frame intervals cover about 217 ms. The producer has
    # 100 ms of lateness allowance while it waits for an open queue slot.
    order = ((30, "pressure"), (60, None), (60, "sync1"), (60, "pressure"))
    for number, (fps, pause) in enumerate(order + order[::-1], 1):
        yield dict(number=number, fps=fps, nice=0, external_nice=0, worker_nice=0, period=256,
                   pause=pause, sync_pressure=True)


def check(row):
    if row.get("sync_timeout"):
        if row.get("pause") != "timeout" or row.get("timeout", {}).get("slot") != 74:
            raise ValueError("missing controlled queue timeout")
        if cut := row.get("timeout_cut"):
            loss = row["mix"]["loss"]
            if not loss or loss["inputs"].get(cut, {}).get("saved", {}).get("minimum", 0) < 480:
                raise ValueError("missing published input interruption")
        return
    rotation = row["rotation"]
    if rotation["segment"] != 1 or rotation["next_queue_ns"] is None:
        raise ValueError("expected first cut and its successor")
    if sum(rotation[k + "_ns"] for k in STAGES) != rotation["output_ns"]:
        raise ValueError("incomplete output partition")
    pause = row["pause"]
    if pause is None:
        return
    sync = pause.removeprefix("cpu-") if row.get("sync_thread") else pause
    if row.get("sync_pressure") and pause == "pressure":
        if rotation["sync_ns"] < 260_000_000:
            raise ValueError("missing extended file sync")
        if row["fps"] == 60:
            retry = row["queue_recovery"]
            if not retry or retry["slot"] != rotation["frame"] + 13:
                raise ValueError("missing queue recovery on first blocked submission")
    elif sync in SYNC_PAUSES:
        target = SYNC_PAUSES.index(sync) + 1
        phases = row["syncs"]
        if phases["encoding"]["segments"] != 1 or phases["drain"]["segments"] != 2:
            raise ValueError("expected one encoding sync and two drain syncs")
        phase = phases["encoding" if target == 1 else "drain"]
        if phase["segment"] != target or phase["peak_us"] < SYNC_DELAY_US:
            raise ValueError("wrong sync phase, segment or duration")
        if row.get("sync_thread"):
            cost = phase["thread"]
            if cost["cpu_ns"] is None or cost["unexplained_ns"] is None:
                raise ValueError("missing sync counters")
            if pause.startswith("cpu-"):
                if cost["cpu_ns"] < 20_000_000:
                    raise ValueError("missing spin CPU")
            elif cost["unexplained_ns"] < 180_000_000:
                raise ValueError("sleep not visible in sync residual")
        if target > 1:
            return
        if rotation["sync_ns"] < SYNC_DELAY_US * 1000:
            raise ValueError("missing in-frame sync wait")
    elif pause not in STAGES or rotation[pause + "_ns"] < DELAY_NS:
        raise ValueError("pause not accounted for in selected stage")
    if row["over_budget"] < 1 or row["residence"]["over_100_ms"] < 1:
        raise ValueError("missing deadline or residence overrun")


def run(cli, portal, plan):
    if VARIABLE in os.environ:
        raise ValueError("unexpected inherited pause")
    pause = plan["pause"]
    if pause is not None:
        allowed = THREAD_CASES if plan.get("sync_thread") else STAGES + SYNC_PAUSES
        if plan.get("sync_pressure"):
            allowed = ("sync1", "pressure")
        if plan.get("sync_timeout"):
            allowed = ("timeout",)
        if pause not in allowed:
            raise ValueError("unknown pause")
        os.environ[VARIABLE] = pause
    try:
        row = capture(cli, portal, plan)
    finally:
        os.environ.pop(VARIABLE, None)
    check(row)
    return row


def run_cases(cli, portal, cases):
    failed = False
    for plan in cases:
        try:
            result = run(cli, portal, plan)
        except UnexpectedQueueTimeout as error:
            failed = True
            result = dict(plan, stage="failed", error="queue_timeout", prefix=error.prefix)
        print(json.dumps(result, allow_nan=False), flush=True)
    return int(failed)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cli", type=Path)
    parser.add_argument("portal", type=Path)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--timeout-edits", action="store_true", help="verify an input cut with MP4 audio edits")
    group.add_argument("--timeout-loss", action="store_true", help="interrupt one input before a sync timeout")
    group.add_argument("--sync-timeout", action="store_true", help="verify the accepted prefix at a queue timeout")
    group.add_argument("--sync-pressure", action="store_true", help="compare producer retries at 30 and 60 fps")
    group.add_argument("--sync-thread", action="store_true", help="compare sleep and CPU time in encoding and drain")
    group.add_argument("--sync-phases", action="store_true", help="delay sync in each of the three MP4 files")
    args = parser.parse_args()
    cases = pressure_plans() if args.sync_pressure else plans(sync_phases=args.sync_phases, sync_thread=args.sync_thread)
    if args.sync_timeout or args.timeout_loss or args.timeout_edits:
        cases = timeout_plans(interrupt=args.timeout_loss or args.timeout_edits, edits=args.timeout_edits)
    raise SystemExit(run_cases(args.cli.resolve(), args.portal.resolve(), cases))
