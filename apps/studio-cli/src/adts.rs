//! Diagnostic framing for a single 48 kHz stereo AAC-LC access unit.
use std::io;

pub(crate) fn header(bytes: usize) -> io::Result<[u8; 7]> {
    if !(1..=8184).contains(&bytes) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "AAC payload does not fit one ADTS frame.",
        ));
    }
    let len = bytes + 7;
    // MPEG-4, no CRC, LC, frequency index 3, channel configuration 2,
    // 13-bit frame length, variable bit rate, one access unit.
    Ok([
        0xff,
        0xf1,
        0x4c,
        0x80 | (len >> 11) as u8,
        (len >> 3) as u8,
        (len << 5) as u8 | 0x1f,
        0xfc,
    ])
}
