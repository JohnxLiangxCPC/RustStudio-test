//! Offline FLV reference sink for the same AVC and AAC packets as the MP4 sink.
//! One audio and one video track, 48 kHz clock, no B frames or format changes.

use crate::recording::{RecordingConfig, contains_idr};
use std::io::{self, Write};
use studio_media::{
    SAMPLE_RATE,
    codec::{EncodedPacket, PacketSink, Track},
};

const VIDEO: u8 = 9;
const AUDIO: u8 = 8;

pub struct Flv<W> {
    output: W,
    streams: [Option<(u32, u32)>; 2],
    last: i64,
    expected: [i64; 2],
    failed: bool,
}

fn invalid(reason: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, reason)
}

/// FLV stores the low 24 bits of the timestamp before its high byte.
fn tag(output: &mut impl Write, kind: u8, ms: u32, header: &[u8], data: &[u8]) -> io::Result<()> {
    let length = data
        .len()
        .checked_add(header.len())
        .filter(|&n| n <= 0xff_ffff)
        .ok_or_else(|| invalid("FLV tag exceeds 24-bit size"))? as u32;
    let [_, a, b, c] = length.to_be_bytes();
    let [high, x, y, z] = ms.to_be_bytes();
    output.write_all(&[kind, a, b, c, x, y, z, high, 0, 0, 0])?;
    output.write_all(header)?;
    output.write_all(data)?;
    output.write_all(&(11 + length).to_be_bytes())
}

impl<W: Write> Flv<W> {
    pub fn new(mut output: W, config: &RecordingConfig) -> io::Result<Self> {
        config.validate()?;
        output.write_all(b"FLV\x01\x05\0\0\0\x09\0\0\0\0")?;
        // AVCDecoderConfigurationRecord, four-byte NAL lengths, one SPS and PPS.
        let mut avcc = vec![1, config.sps[1], config.sps[2], config.sps[3], 0xff, 0xe1];
        avcc.extend_from_slice(&(config.sps.len() as u16).to_be_bytes());
        avcc.extend_from_slice(&config.sps);
        avcc.push(1);
        avcc.extend_from_slice(&(config.pps.len() as u16).to_be_bytes());
        avcc.extend_from_slice(&config.pps);
        tag(&mut output, VIDEO, 0, &[0x17, 0, 0, 0, 0], &avcc)?;
        // AudioSpecificConfig for AAC-LC, 48 kHz, stereo.
        tag(&mut output, AUDIO, 0, &[0xaf, 0], &[0x11, 0x90])?;
        Ok(Self {
            output,
            streams: [None; 2],
            last: 0,
            expected: [0; 2],
            failed: false,
        })
    }

    pub(crate) fn finish_into(mut self) -> io::Result<W> {
        if self.failed
            || self.streams.contains(&None)
            || self.expected[0].abs_diff(self.expected[1]) > 2048
        {
            return Err(invalid("incomplete FLV output"));
        }
        let end = (self.last / 48) as u32;
        tag(&mut self.output, VIDEO, end, &[0x17, 2, 0, 0, 0], &[])?;
        self.output.flush()?;
        Ok(self.output)
    }

    fn append(&mut self, packet: &EncodedPacket) -> io::Result<()> {
        let ticks = packet.pts.ticks;
        let index = packet.track as usize;
        let stream = (packet.stream_id, packet.config_version);
        if self.streams[index].is_some_and(|v| v != stream)
            || packet.pts.ticks_per_second.get() != SAMPLE_RATE
            || packet.dts_ticks != ticks
            || ticks < self.last
            || ticks != self.expected[index]
            || packet.payload.is_empty()
        {
            return Err(invalid("incompatible or discontinuous FLV packet"));
        }
        let ms = u32::try_from(ticks / 48).map_err(|_| invalid("FLV timestamp overflow"))?;
        match packet.track {
            Track::Video => {
                let idr = contains_idr(&packet.payload)?;
                if idr != packet.keyframe || (ticks == 0 && !idr) {
                    return Err(invalid("invalid FLV keyframe"));
                }
                let kind = if idr { 0x17 } else { 0x27 };
                tag(
                    &mut self.output,
                    VIDEO,
                    ms,
                    &[kind, 1, 0, 0, 0],
                    &packet.payload,
                )?;
            }
            Track::Audio => tag(&mut self.output, AUDIO, ms, &[0xaf, 1], &packet.payload)?,
        }
        self.streams[index] = Some(stream);
        self.expected[index] = ticks + i64::from(packet.duration.get());
        self.last = ticks;
        Ok(())
    }
}

impl<W: Write> PacketSink for Flv<W> {
    type Error = io::Error;

    fn write(&mut self, packet: &EncodedPacket) -> io::Result<()> {
        if self.failed {
            return Err(invalid("previous FLV write failed"));
        }
        self.append(packet).inspect_err(|_| self.failed = true)
    }

    fn finish(self) -> io::Result<()> {
        self.finish_into().map(drop)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn tag_uses_extended_timestamp_and_excludes_previous_size_from_length() {
        let mut output = Vec::new();
        tag(&mut output, AUDIO, 0x12345678, &[0xaf, 1], &[10, 20]).unwrap();
        assert_eq!(
            output,
            [
                8, 0, 0, 4, 0x34, 0x56, 0x78, 0x12, 0, 0, 0, 0xaf, 1, 10, 20, 0, 0, 0, 15
            ]
        );
    }
}
