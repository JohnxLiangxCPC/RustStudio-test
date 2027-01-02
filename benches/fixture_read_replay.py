"""Verify the four deterministic Rust pre-gain replay reports independently."""
import re

from fixture_read_labels import compare, parse
from numbered_blocks import unpack


def verify(text):
    cases = {}
    for delayed, repeated, report in re.findall(
            r"^pre-gain replay (true|false) (true|false)\n(.*?)^end replay$", text, re.M | re.S):
        key = delayed, repeated
        if key in cases:
            raise ValueError("duplicate replay")
        # The fixed fixture always supplies eight 128-frame packets, including
        # one rejected at the same start as the first return after the hole.
        sizes = dict(packets=8, raw=1024, min_frames=128, max_frames=128, size_changes=0)
        _, blocks, _ = unpack(report+"system size changes: 0 retained, 0 omitted\n", sizes)
        raw = [b[0] for b in blocks]
        same = repeated == "true"
        if raw != [128*(i-int(same and i >= 3)) for i in range(8)]:
            raise ValueError("incorrect raw fixture order")
        gaps = [dict(start=256, end=384, before=255, after=256)]
        runs = parse(report, 960, gaps)
        trace = dict(rows=[dict(packet=3, start=384, frames=128, mix_overlap=0)], omitted=0)
        row, = compare(runs, raw, trace)
        expected = dict(distinct=128*same, occurrences=128*same)
        if (row["positions"] != dict(labelled=128) or row["aligned_prior"] != 128
                or row["aligned"] != 128*same or row["in_accepted"] != expected
                or row["in_mix"] != expected or row["around"] != ["missing", 256, 383, 384 if same else 512]):
            raise ValueError("unexpected pre-gain labels after rejection")
        cases[key] = row
    if len(cases) != 4:
        raise ValueError("incomplete pre-gain replay")
    return cases


if __name__ == "__main__":
    import sys
    from pathlib import Path

    for key, row in verify(Path(sys.argv[1]).read_text()).items():
        print(*key, row["aligned_prior"], row["aligned"], row["in_mix"]["distinct"])
