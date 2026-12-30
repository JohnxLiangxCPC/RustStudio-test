"""Compare raw timestamp gaps, capture dispatch and recovery reads on the same input."""
import re

from lite_gap_callbacks import mix_margin


def delivery_details(text, name, gaps, ranges):
    """Keep a row per raw gap, including gaps outside published mixer loss."""
    if name not in ("system", "microphone"):
        raise ValueError("unknown capture input")

    def rows(label):
        items = re.findall(rf"^{name} gap {label}: (.*)$", text, re.M)
        if len(items) != len(gaps):
            raise ValueError(f"missing or extra {name} {label} rows")
        return items

    columns = [rows(label) for label in ("buffer", "dispatch", "mix", "late")]
    details = []
    for index, (gap, buffer, dispatch, read, late) in enumerate(zip(gaps, *columns, strict=True)):
        match = re.fullmatch(rf"{index} prior (\d+) frames held (\d+) ns, next dequeue (\d+) ns after return", buffer)
        if not match or not int(match[1]):
            raise ValueError("invalid preceding buffer")
        prior, held, returned = map(int, match.groups())
        timing = None
        if dispatch != f"{index} unavailable":
            stamp = re.fullmatch(rf"{index} elapsed (\d+) ns, CPU (\d+) ns, runnable wait (\d+) ns, "
                                 r"timeslices (\d+)", dispatch)
            if not stamp:
                raise ValueError("invalid gap dispatch")
            elapsed, cpu, wait, slices = map(int, stamp.groups())
            timing = dict(elapsed_ns=elapsed, cpu_ns=cpu, wait_ns=wait, timeslices=slices,
                          wait_at_least_period=wait * 48000 >= prior * 1_000_000_000)
        if gap["wait_ns"] != (timing["wait_ns"] if timing else None):
            raise ValueError("inconsistent runnable wait")

        end = gap["start"] + gap["frames"]
        mix = mix_margin(index, end, read, late)
        # Mixer spans are split at every raw gap boundary by recording_xruns.
        # Do not give multiple overlapping timestamp jumps sole credit.
        unique = ambiguous = None if ranges is None else 0
        for span in ranges or ():
            if name not in span:
                continue
            owners = span[name]["gaps"]
            if owners is None:
                raise ValueError("incomplete raw gap coverage")
            if index not in owners:
                continue
            if not gap["start"] <= span["start"] < span["start"] + span["frames"] <= end:
                raise ValueError("mix loss outside owning gap")
            if len(owners) == 1:
                unique += span["frames"]
            else:
                ambiguous += span["frames"]
        details.append(dict(index=index, end=end, prior_frames=prior, held_ns=held, after_return_ns=returned,
                            dispatch=timing, mix=mix, unique_frames=unique, ambiguous_frames=ambiguous))
    return details
