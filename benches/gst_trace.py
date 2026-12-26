"""Check a single Linux synthetic recording with GStreamer's stats tracer."""

from collections import defaultdict
import os
import re
import subprocess
import sys

from video_modes import MODES


HARDWARE_TYPES = {
    "vah264enc": "GstVaH264Enc",
    "vah264lpenc": "GstVaH264LPEnc",
    "nvh264enc": "GstNvH264Enc",
}


# Use the numeric element indices, not the generated names or pipeline order.
# The stats tracer records each push with both ends of the link.
RECORD = re.compile(r"GST_TRACER\s+.*?:: (new-element|buffer|message|event), (.*)")
FIELD = re.compile(r"(?:^|, )([\w-]+)=\(\w+\)([\w-]+)")


def trace_records(lines):
    for line in lines:
        if "cmInitParaError" in line or ("[OpenH264]" in line and "Error:" in line):
            if not re.fullmatch(
                    r"\[OpenH264\] this = [0-9a-fA-Fx]+, Error:CWelsH264SVCEncoder::EncodeFrame\(\), cmInitParaError\.",
                    line.strip()):
                raise ValueError("unrecognized OpenH264 error")
            yield "drain-diagnostic", {}
            continue
        match = RECORD.search(line)
        if match:
            yield match[1], dict(FIELD.findall(match[2]))


def check_buffers(buffers, count, step, size=None, *, fixed_offset=False):
    if len(buffers) != count:
        raise ValueError(f"expected {count} encoder buffers, got {len(buffers)}")
    # Hardware output may start on a driver-selected epoch. The epoch
    # can shift only once, never on input or on either AAC pad.
    origin = int(buffers[0].get("buffer-pts", "-1")) if fixed_offset else 0
    for index, buf in enumerate(buffers):
        length = int(buf["buffer-size"])
        if length <= 0 or (size is not None and size != length):
            raise ValueError(f"invalid encoder buffer size at index {index}")
        expected = origin + index * step * 1_000_000_000 // 48000
        if (buf.get("have-buffer-pts") not in ("1", "true")
                or not buf.get("buffer-pts", "").isdigit()
                or abs(int(buf["buffer-pts"]) - expected) > 1
                or (fixed_offset and buf.get("have-buffer-dts") in ("1", "true")
                    and (not buf.get("buffer-dts", "").isdigit()
                         or abs(int(buf["buffer-pts"]) - int(buf["buffer-dts"])) > 1))):
            raise ValueError(f"invalid encoder timestamp at index {index}")


def verify_trace(lines, *, require_clean=False, profile="720p30", require=None):
    elements = defaultdict(list)
    inputs, outputs, messages = defaultdict(list), defaultdict(list), defaultdict(list)
    # Keep library diagnostics on the same stream as pad events. The
    # tracer logs a push on the upstream element, sometimes twice.
    eos = defaultdict(list)
    last_output = {}
    diagnostics = []
    for position, (kind, fields) in enumerate(trace_records(lines)):
        if kind == "new-element":
            elements[fields["type"]].append(fields["ix"])
        elif kind == "buffer":
            inputs[fields["peer-element-ix"]].append(fields)
            outputs[fields["element-ix"]].append(fields)
            last_output[fields["element-ix"]] = position
        elif kind == "event":
            if fields.get("name") == "eos":
                eos[fields["element-ix"]].append(position)
        elif kind == "drain-diagnostic":
            diagnostics.append(position)
        elif fields["name"] in ("stream-start", "eos", "error"):
            messages[fields["element-ix"]].append(fields["name"])

    video_type = HARDWARE_TYPES[require] if require else "GstOpenh264Enc"
    for other in {"GstOpenh264Enc", *HARDWARE_TYPES.values()} - {video_type}:
        if elements[other]:
            raise ValueError(f"unexpected video encoder {other}, required {video_type}")
    mode = MODES[profile]
    counts = []
    for name, count, step, size in [
        (video_type, 2 * mode.fps + mode.linux_lead, mode.step, mode.width * mode.height * 3 // 2),
        ("GstVoAacEnc", 96, 1024, 1024 * 2 * 2),
    ]:
        if len(elements[name]) != 1:
            raise ValueError(f"expected one {name} in the GStreamer stats trace")
        encoder = elements[name][0]
        check_buffers(inputs[encoder], count, step, size)
        check_buffers(outputs[encoder], count, step,
                      fixed_offset=require is not None and name == video_type)
        counts.append(len(outputs[encoder]))

    # Pad events can be logged twice for one push. Require the message
    # posted by each pipeline to its bus, excluding the child sink messages.
    pipelines = elements["GstPipeline"]
    if len(pipelines) != 2 or len(set(pipelines)) != 2:
        raise ValueError("expected two independent encoding pipelines")
    for pipeline in pipelines:
        if messages[pipeline] != ["stream-start", "eos"]:
            raise ValueError("expected one stream start and clean EOS per pipeline")
    if diagnostics:
        if require:
            raise ValueError("unexpected OpenH264 diagnostic during hardware trial")
        encoder = elements["GstOpenh264Enc"][0]
        upstream = {buf["element-ix"] for buf in inputs[encoder]}
        if len(upstream) != 1 or len(diagnostics) != 1:
            raise ValueError("ambiguous OpenH264 diagnostic")
        incoming, outgoing = eos[upstream.pop()], eos[encoder]
        if not (incoming and outgoing and last_output[encoder] < incoming[0]
                and incoming[-1] < diagnostics[0] < outgoing[0]):
            raise ValueError("OpenH264 diagnostic outside the verified drain interval")
        if require_clean:
            raise ValueError("OpenH264 emitted cmInitParaError during EOS")
        print("OpenH264 emitted one cmInitParaError during EOS after all video packets.",
              file=sys.stderr)
    return counts


def trace_environment():
    env = dict(os.environ, GST_TRACERS="stats", GST_DEBUG="GST_TRACER:7",
               GST_DEBUG_NO_COLOR="1")
    env.pop("GST_DEBUG_FILE", None)
    return env


def encode_linux(cli, output, trace, *, require_clean=False, profile="720p30", require=None):
    env = trace_environment()
    command = [cli, "test-encode-linux", output, "--profile", profile]
    if require:
        command.extend(["--require", require])
    with trace.open("xb") as log:
        process = subprocess.run(command, env=env, stderr=log, stdout=subprocess.PIPE,
                                 text=True, errors="replace", timeout=60)
        sys.stdout.write(process.stdout)
    return check_trace_file(trace, process.returncode, require_clean=require_clean,
                            profile=profile, require=require), process.stdout


def check_trace_file(trace, returncode, *, require_clean=False, profile="720p30", require=None):
    if not trace.is_file() or not 0 < trace.stat().st_size <= 8 * 1024 * 1024:
        raise ValueError("missing or oversized GStreamer stats trace")
    with trace.open(encoding="utf-8", errors="replace") as lines:
        for line in lines:
            if "GST_TRACER" not in line:
                sys.stderr.write(line)
        if returncode:
            raise ValueError(f"{require or 'openh264enc'} trial failed with exit {returncode}")
        lines.seek(0)
        return verify_trace(lines, require_clean=require_clean, profile=profile, require=require)
