"""Check the counters emitted between the failed selection and the manual retry."""
import re


def copied_loss(text, source="system"):
    if source not in ("system", "microphone"):
        raise ValueError("unexpected preview source")
    prefix = f"Failed preview {source} loss (frames): "
    values = [line[len(prefix):] for line in text.splitlines() if line.startswith(prefix)]
    if len(values) != 1 or not re.fullmatch(r"[0-9]{1,20}( [0-9]{1,20}){2}", values[0]):
        raise ValueError("expected one failed preview copy")
    before, observed, copied = map(int, values[0].split())
    if not before + 480 <= observed <= copied < 2**64:
        raise ValueError("missing or stale failed preview loss")
    return dict(before_frames=before, observed_frames=observed, copied_frames=copied)
