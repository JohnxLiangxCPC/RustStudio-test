"""Measure only disposable native test workers."""
import json
import os
import sys
from lite_startup import measure

if os.getenv("GITHUB_ACTIONS") != "true" or os.getenv("RUNNER_ENVIRONMENT") != "github-hosted":
    raise SystemExit("Requires a disposable GitHub hosted test worker")
binary = os.environ["IDLE_LITE"] if sys.platform == "win32" else "target/release/desktop"
try:
    print("::notice::Startup " + json.dumps(measure(binary), separators=(",", ":")), flush=True)
except Exception as error:
    print(f"::error::{type(error).__name__} {error}", flush=True)
    raise
