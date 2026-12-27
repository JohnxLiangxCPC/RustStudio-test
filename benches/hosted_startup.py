"""Measure only disposable native test workers."""
import json
import os
import sys
import tempfile
from pathlib import Path
from lite_startup import measure

if os.getenv("GITHUB_ACTIONS") != "true" or os.getenv("RUNNER_ENVIRONMENT") != "github-hosted":
    raise SystemExit("Requires a disposable GitHub hosted test worker")
binary = os.environ["IDLE_LITE"] if sys.platform == "win32" else "target/release/desktop"
try:
    with tempfile.TemporaryDirectory() as folder:
        if sys.platform == "win32":
            os.environ["LOCALAPPDATA"] = folder
            base = Path(folder)
        else:
            os.environ["HOME"] = folder
            base = Path(folder) / "Library/Application Support"
        config = base / "RustStudio/lite.json"
        config.parent.mkdir(parents=True)
        preset = json.dumps(dict(version=1, folder=folder, cursor=True, minutes=10,
                                 segment_seconds=60, volume=[100, 100], muted=[True, False], quality="1080p30"))
        config.write_text(preset, encoding="utf-8")
        report = measure(binary, configured=True, stages=True)
        if config.read_text(encoding="utf-8") != preset:
            raise RuntimeError("Preset changed during interaction")
        print("::notice::Stages " + json.dumps(report, separators=(",", ":")), flush=True)
except Exception as error:
    print(f"::error::{type(error).__name__} {error}", flush=True)
    raise
