from retry_edits import presentation

def verify_edits(text, takes):
    lines = [line for line in text.splitlines() if line.startswith("Linux AAC edits")]
    if len(lines) != 2:
        raise ValueError("expected two AAC reports")
    for line, take in zip(lines, takes, strict=True):
        report = presentation(line, take["decoded"]["edits"])
        if "last_window" not in report:
            raise ValueError("missing last AAC window")
        take["presentation"] = report
