"""Compare schedstat and profiler observations before the next connected Lite window."""
import argparse
from collections import Counter, defaultdict
import json

from lite_xrun_context import takes


def checked_windows(mix):
    # These traces predate persistent sample indexes. If a window was removed,
    # the two survivors on its sides cannot safely be considered consecutive.
    if mix["skipped"] != 0 or not mix["windows"]:
        raise ValueError("need every connected window of the take")
    end = 0
    for w in mix["windows"]:
        system, microphone, both = w["missing"]
        if (w["start"] < end or w["frames"] <= 0 or w["elapsed_ns"] <= 0 or w["wait_ns"] < 0
                or not 0 <= both <= min(system, microphone) or system+microphone-both > w["frames"]):
            raise ValueError("invalid connected time or loss")
        # A wait charged on rescheduling can exceed the sampled interval.
        # Zero driver edges means no observation, even for an intact mix.
        rises = w["xruns"]
        if (w["edges"] < 0 or (w["edges"] == 0) != (rises is None)
                or rises is not None and (len(rises) != 2 or min(rises) < 0)):
            raise ValueError("invalid connected xrun observation")
        end = w["start"]+w["frames"]
    return mix["windows"]


def summarize(rows):
    totals = defaultdict(Counter)
    for row in rows:
        for nice, mode, mix in takes(row):
            windows = checked_windows(mix)
            for i, source in enumerate(("system", "microphone")):
                counts = totals[nice, mode, source]
                counts["takes"] += 1
                counts["windows"] += len(windows)
                for j, w in enumerate(windows):
                    if w["missing"][i]:
                        counts["missing"] += 1
                        continue
                    if j+1 == len(windows):
                        counts["last_clean"] += 1
                        continue
                    # Only the outcome label comes from the following window.
                    label = "lead" if windows[j+1]["missing"][i] else "clear"
                    counts[label] += 1
                    counts[label+"_elapsed_ns"] += w["elapsed_ns"]
                    counts[label+"_wait_ns"] += w["wait_ns"]
                    if w["xruns"] is None:
                        counts[label+"_unobserved"] += 1
                    elif w["xruns"][i]:
                        counts[label+"_rising"] += 1
                        counts[label+"_xruns"] += w["xruns"][i]
                        if j and windows[j-1]["missing"][i]:
                            counts[label+"_rising_after_loss"] += 1
    return [dict(nice=nice, mode=mode, source=source, **counts)
            for (nice, mode, source), counts in sorted(totals.items())]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("observations", type=argparse.FileType("r", encoding="utf-8"))
    args = parser.parse_args()
    for result in summarize(json.loads(line.removeprefix("::notice::LITE "))
                            for line in args.observations if line.strip()):
        print(json.dumps(result, sort_keys=True))
