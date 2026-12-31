"""Calibrate one Linux worker cut using a separate, test-only release build."""
import argparse
import json
import os
from pathlib import Path

from native_external_load import run as capture


VARIABLE = "RUSTSTUDIO_TEST_CUT_PAUSE"
STAGES = ("trailer", "sync", "publication", "other_output")
DELAY_NS = 189_000_000


def plans():
    order = (None, *STAGES)
    for number, pause in enumerate(order + order[::-1], 1):
        yield dict(number=number, fps=30, nice=0, external_nice=0, worker_nice=0, period=256, pause=pause)


def check(row):
    rotation = row["rotation"]
    if rotation["segment"] != 1 or rotation["next_queue_ns"] is None:
        raise ValueError("expected first cut and its successor")
    if sum(rotation[k + "_ns"] for k in STAGES) != rotation["output_ns"]:
        raise ValueError("incomplete output partition")
    pause = row["pause"]
    if pause is None:
        return
    if pause not in STAGES or rotation[pause + "_ns"] < DELAY_NS:
        raise ValueError("pause not accounted for in selected stage")
    if row["over_budget"] < 1 or row["residence"]["over_100_ms"] < 1:
        raise ValueError("missing deadline or residence overrun")


def run(cli, portal, plan):
    if VARIABLE in os.environ:
        raise ValueError("unexpected inherited pause")
    pause = plan["pause"]
    if pause is not None:
        if pause not in STAGES:
            raise ValueError("unknown pause")
        os.environ[VARIABLE] = pause
    try:
        row = capture(cli, portal, plan)
    finally:
        os.environ.pop(VARIABLE, None)
    check(row)
    return row


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cli", type=Path)
    parser.add_argument("portal", type=Path)
    args = parser.parse_args()
    for plan in plans():
        print(json.dumps(run(args.cli.resolve(), args.portal.resolve(), plan), allow_nan=False), flush=True)
