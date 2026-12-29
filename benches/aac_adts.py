"""Validate one raw 48 kHz stereo AAC-LC diagnostic stream in bounded memory."""


def check_packets(stream, packets):
    for _ in packet_offsets(stream, packets):
        pass


def packet_offsets(stream, packets):
    """Yield byte positions relative to the first access unit while validating the stream."""
    offset = 0
    for _ in range(packets):
        header = stream.read(7)
        if (len(header) != 7 or header[:3] != b"\xff\xf1\x4c"
                or header[3] & 0xfc != 0x80 or header[6] & 3):
            raise ValueError("Expected single-unit 48 kHz stereo AAC-LC ADTS")
        size = ((header[3] & 3) << 11) | (header[4] << 3) | (header[5] >> 5)
        if size <= 7 or len(stream.read(size - 7)) != size - 7:
            raise ValueError("Truncated or empty access unit")
        yield offset
        offset += size
    if stream.read(1):
        raise ValueError("Unexpected trailing data after AAC drain")
