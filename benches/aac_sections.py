"""Inspect the first coded channel of a raw 48 kHz stereo AAC-LC packet."""

import hashlib


def noise_bands(payload):
    """Count grouped NOISE_HCB bands. Do not infer the second channel's codebooks."""
    if not 0 < len(payload) <= 1536:  # 6144 bits/channel in an LC raw data block
        raise ValueError("Invalid stereo AAC size")
    bits = int.from_bytes(payload, "big")
    left = len(payload) * 8

    def read(width):
        nonlocal left
        if width > left:
            raise ValueError("Truncated AAC header")
        left -= width
        return (bits >> left) & ((1 << width) - 1)

    element = read(3)
    while element == 6:  # fill_element, sometimes present before the channel pair
        count = read(4)
        if count == 15:
            count += read(8) - 1
        read(8 * count)
        element = read(3)
    if element != 1:
        raise ValueError("Expected a channel pair")
    read(4)  # element_instance_tag
    common = read(1)
    if not common:
        read(8)  # global_gain precedes unshared ics_info
    if read(1):
        raise ValueError("Reserved ICS bit")
    short = read(2) == 2
    read(1)  # window_shape
    bands = read(4 if short else 6)
    if bands > (14 if short else 49):
        raise ValueError("Invalid 48 kHz scalefactor band limit")
    if short:
        groups = 8 - read(7).bit_count()
    else:
        groups = 1
        if read(1):
            raise ValueError("Unexpected LC predictor")
    if common:
        mask = read(2)
        if mask == 3:
            raise ValueError("Reserved mid/side mask")
        if mask == 1:
            read(groups * bands)
        read(8)  # first global_gain

    width = 3 if short else 5
    escape = (1 << width) - 1
    noise = 0
    for _ in range(groups):
        remaining = bands
        while remaining:
            book = read(4)
            if book in (12, 14, 15):
                raise ValueError("Invalid first-channel codebook")
            length = part = read(width)
            while part == escape:
                part = read(width)
                length += part
            if not 0 < length <= remaining:
                raise ValueError("Invalid AAC section length")
            remaining -= length
            if book == 13:
                noise += length
    return noise


def describe_noise(path, locations):
    """Read bounded packet slices only after ffprobe has identified their positions."""
    counts = []
    try:
        with open(path, "rb") as source:
            for fields in locations:
                size, pos = int(fields["size"]), int(fields["pos"])
                if not 0 < size <= 1536 or pos < 0:
                    raise ValueError("Invalid packet extent")
                source.seek(pos)
                data = source.read(size)
                if len(data) != size or "SHA256:" + hashlib.sha256(data).hexdigest() != fields["data_hash"]:
                    raise ValueError("Packet bytes changed")
                counts.append(str(noise_bands(data)))
    except (KeyError, OSError, OverflowError, ValueError):
        return "first-channel PNS unavailable"
    return "first-channel PNS bands " + "/".join(counts)
