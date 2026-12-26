"""Structural checks for the two-second RustStudio MP4 and offline FLV writers.

These are intentionally specific to the diagnostic outputs. General purpose
demuxers can still decode all media after a final tag has been truncated.
"""


def uint(data):
    return int.from_bytes(data, "big")


def boxes(data):
    pos = 0
    while pos < len(data):
        length = uint(data[pos:pos + 4])
        if length <= 8 or pos + length > len(data):
            raise ValueError("unfinalized or truncated MP4 box")
        yield data[pos + 4:pos + 8], data[pos + 8:pos + length]
        pos += length


def check_mp4(data):
    # The short, nonfragmented writer backpatches mdat and appends moov.
    top = list(boxes(data))
    if [kind for kind, _ in top] != [b"ftyp", b"mdat", b"moov"]:
        raise ValueError("missing MP4 media or final movie box")
    kinds = [kind for kind, _ in boxes(top[-1][1])]
    if kinds.count(b"trak") != 2 or kinds.count(b"mvhd") != 1:
        raise ValueError("missing MP4 movie header or tracks")


def flv_tags(data):
    if not data.startswith(b"FLV\x01\x05\0\0\0\x09\0\0\0\0"):
        raise ValueError("invalid FLV header")
    pos = 13
    while pos < len(data):
        header = data[pos:pos + 11]
        if len(header) != 11 or header[8:] != bytes(3):
            raise ValueError("invalid FLV tag header")
        length = uint(header[1:4])
        end = pos + 11 + length
        if end + 4 > len(data) or uint(data[end:end + 4]) != length + 11:
            raise ValueError("invalid FLV previous tag size")
        yield header[0], uint(header[4:7]) + (header[7] << 24), data[pos + 11:end]
        pos = end + 4


def check_flv(data, counts, *, video_step=1600):
    tags = iter(flv_tags(data))
    for kind, prefix in [(9, b"\x17\x00"), (8, b"\xaf\x00")]:
        tag = next(tags, None)
        if tag is None or tag[:2] != (kind, 0) or not tag[2].startswith(prefix):
            raise ValueError("missing FLV codec configuration")

    # The diagnostic writes video first at a tie on its 48 kHz clock.
    schedule = sorted((i * step, track) for track, step in enumerate((video_step, 1024))
                      for i in range(counts[track]))
    for ticks, track in schedule:
        tag = next(tags, None)
        if (tag is None or tag[:2] != ((9, 8)[track], ticks // 48)
                or tag[2][1:2] != b"\x01"):
            raise ValueError("missing or mistimed FLV media tag")
    end = (9, schedule[-1][0] // 48, b"\x17\x02\x00\x00\x00")
    if next(tags, None) != end or next(tags, None) is not None:
        raise ValueError("missing or misplaced FLV AVC end marker")


def check_native_files(output, counts, *, video_step=1600):
    if {p.name for p in output.iterdir()} != {"00001.mp4", "shared.flv"}:
        raise ValueError("expected exactly one completed MP4 and one completed FLV")
    mp4, flv = output / "00001.mp4", output / "shared.flv"
    for path in (mp4, flv):
        if not 0 < path.stat().st_size <= 16 * 1024 * 1024:
            raise ValueError("unexpected diagnostic file size")
    check_mp4(mp4.read_bytes())
    check_flv(flv.read_bytes(), counts, video_step=video_step)
