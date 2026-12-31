"""Observe synchronized GStreamer handoffs near both ends of edited MP4s."""
from array import array
import json
from pathlib import Path
import sys
import time

from linux_edit_lengths import layout

RATE = 48_000
HEAD = 6*RATE


def ticks(ns):
    if ns < 0 or ns >= 2**63:
        raise ValueError("missing clock mapping")
    return (ns*RATE + 500_000_000)//1_000_000_000


def pulse(data):
    if not data or len(data) % 4:
        raise ValueError("invalid stereo buffer")
    samples = array("h", data)
    if sys.byteorder != "little":
        samples.byteswap()
    return next((index//2 for index, sample in enumerate(samples) if abs(sample) >= 3000), None)


class Track:
    def __init__(self, audio):
        self.audio = audio
        self.start = self.end = self.marker = None
        self.gap = self.overlap = 0
        self.late = []

    def add(self, pts, frames, data, delay):
        if frames <= 0 or (self.audio and len(data) != 4*frames):
            raise ValueError("invalid decoded buffer size")
        if self.start is None:
            self.start = pts
        else:
            self.gap = max(self.gap, pts-self.end)
            self.overlap = max(self.overlap, self.end-pts)
        self.end = pts+frames
        self.late.append(delay)
        if self.marker is None:
            if self.audio:
                offset = pulse(data)
                if offset is not None:
                    self.marker = pts+offset
            elif min(data) >= 200:
                self.marker = pts

    def report(self):
        if not self.late:
            raise ValueError("no synchronized buffers")
        return dict(first=self.start, end=self.end, marker=self.marker,
                    gap=self.gap, overlap=self.overlap, buffers=len(self.late),
                    delay_us=[min(self.late), max(self.late)])


def window(Gst, path, length, tail):
    pipeline = Gst.parse_launch(
        "filesrc name=source ! qtdemux name=q "
        "q.audio_0 ! queue ! avdec_aac ! audioconvert ! "
        "audio/x-raw,format=S16LE,layout=interleaved,rate=48000,channels=2 ! "
        "fakesink name=audio sync=true signal-handoffs=true "
        "q.video_0 ! queue ! avdec_h264 ! videoscale ! videoconvert ! "
        "video/x-raw,format=GRAY8,width=16,height=12 ! "
        "fakesink name=video sync=true signal-handoffs=true")
    pipeline.get_by_name("source").set_property("location", str(path))
    tracks = dict(audio=Track(True), video=Track(False))
    errors = []

    def handoff(sink, buf, pad, track):
        # Sink handoffs run on the streaming threads. Save exceptions so the
        # main thread never reports a successful but incomplete observation.
        try:
            now = pipeline.get_clock().get_time() - pipeline.get_base_time()
            segment = pad.get_sticky_event(Gst.EventType.SEGMENT, 0).parse_segment()
            pts = ticks(segment.to_stream_time(Gst.Format.TIME, buf.pts))
            running = segment.to_running_time(Gst.Format.TIME, buf.pts)
            ticks(running)
            size = buf.get_size()
            frames = size//4 if track.audio else ticks(buf.duration)
            track.add(pts, frames, buf.extract_dup(0, size), (now-running)//1000)
        except Exception as error:
            errors.append(error)

    for name, track in tracks.items():
        pipeline.get_by_name(name).connect("handoff", handoff, track)
    bus = pipeline.get_bus()
    try:
        pipeline.set_state(Gst.State.PAUSED)
        if pipeline.get_state(10*Gst.SECOND)[0] != Gst.StateChangeReturn.SUCCESS:
            raise ValueError("failed to preroll both streams")
        if tail and not pipeline.seek_simple(Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.ACCURATE,
                                              (length-RATE)*Gst.SECOND//RATE):
            raise ValueError("tail seek failed")
        pipeline.set_state(Gst.State.PLAYING)
        until = time.monotonic()+15
        while not errors:
            msg = bus.timed_pop_filtered(50*Gst.MSECOND, Gst.MessageType.ERROR | Gst.MessageType.EOS)
            if msg is not None:
                if msg.type == Gst.MessageType.ERROR:
                    raise ValueError(msg.parse_error()[0].message)
                if not tail:
                    raise ValueError("unexpected EOS in head")
                break
            if not tail and all((track.end or 0) >= HEAD for track in tracks.values()):
                break
            if time.monotonic() >= until:
                raise TimeoutError("synchronized playback stalled")
    finally:
        pipeline.set_state(Gst.State.NULL)
    if errors:
        raise errors[0]
    if not tail and any(track.marker is None for track in tracks.values()):
        raise ValueError("missing flash or pulse")
    return {key: track.report() for key, track in tracks.items()}


def verify(directory, seconds):
    import gi
    gi.require_version("Gst", "1.0")
    from gi.repository import Gst
    Gst.init(None)
    files, edits = layout(directory, seconds)
    results = []
    for path, edit in zip(files, edits, strict=True):
        length = edit["frames"]
        if length < HEAD+RATE:
            raise ValueError("need a separate first six and last one second")
        head = window(Gst, path, length, False)
        tail = window(Gst, path, length, True)
        results.append(dict(**edit, head=head, tail=tail))
    return dict(stage="complete", version=Gst.version_string(), files=results)


if __name__ == "__main__":
    print(json.dumps(verify(Path(sys.argv[1]), int(sys.argv[2]))))
