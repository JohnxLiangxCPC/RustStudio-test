//! Convert VideoToolbox samples to the Annex B access units accepted by
//! the shared recording session. Parameter sets arrive out of band.
use std::{io, time::Duration};
#[cfg(all(target_os = "macos", feature = "macos-codecs"))]
mod native;
#[cfg(all(target_os = "macos", feature = "macos-codecs"))]
pub use native::H264Encoder;

/// Wall time for completed pictures only. No per-picture history is retained.
#[derive(Clone, Copy, Debug, Default)]
pub struct EncodeTiming {
    pub frames: u32,
    pub copied_bytes: u64,
    /// Borrowing, locking, copying both planes and unlocking the input.
    pub prepare: Duration,
    /// Submission through callback completion and Annex B conversion.
    pub encode: Duration,
    /// Maximum combined duration observed on one picture.
    pub peak: Duration,
    pub over_budget: u32,
}

#[cfg(any(test, all(target_os = "macos", feature = "macos-codecs")))]
impl EncodeTiming {
    fn complete(&mut self, bytes: usize, prepare: Duration, encode: Duration) {
        let elapsed = prepare + encode;
        self.frames += 1;
        self.copied_bytes += bytes as u64;
        self.prepare += prepare;
        self.encode += encode;
        self.peak = self.peak.max(elapsed);
        self.over_budget += u32::from(elapsed > Duration::from_secs(1) / 30);
    }
}

#[test]
fn picture_budget_uses_combined_time_and_one_copy_per_frame() {
    let mut timing = EncodeTiming::default();
    let limit = Duration::from_secs(1) / 30;
    timing.complete(
        12,
        Duration::from_millis(30),
        limit - Duration::from_millis(30),
    );
    assert_eq!(timing.over_budget, 0);
    timing.complete(12, Duration::from_nanos(1), limit);
    timing.complete(12, Duration::ZERO, Duration::from_millis(20));
    assert_eq!(timing.frames, 3);
    assert_eq!(timing.copied_bytes, 36);
    assert_eq!(timing.prepare.as_nanos(), 30_000_001);
    assert_eq!(timing.encode.as_nanos(), 56_666_666);
    assert_eq!(timing.peak.as_nanos(), 33_333_334);
    assert_eq!(timing.over_budget, 1);
}

const LIMIT: usize = 16 * 1024 * 1024;
const START: [u8; 4] = [0, 0, 0, 1];

fn invalid(message: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

// A missing property does not establish that the encoder is software.
// Only a new session explicitly disabling hardware can provide that guarantee.
#[cfg(any(test, all(target_os = "macos", feature = "macos-codecs")))]
fn confirm_acceleration<T>(
    session: T,
    require_hardware: bool,
    hardware: Option<bool>,
    software: impl FnOnce() -> io::Result<T>,
) -> io::Result<(T, bool)> {
    match hardware {
        Some(true) => Ok((session, true)),
        Some(false) if !require_hardware => Ok((session, false)),
        Some(false) => Err(invalid("VideoToolbox did not use hardware acceleration.")),
        None if require_hardware => Err(io::Error::new(
            io::ErrorKind::Unsupported,
            "VideoToolbox cannot confirm required hardware acceleration (OSStatus -12900).",
        )),
        None => {
            drop(session);
            Ok((software()?, false))
        }
    }
}

#[test]
fn unreported_acceleration_requires_a_fresh_software_session_or_fails_closed() {
    for required in [false, true] {
        for reported in [true, false] {
            let result =
                confirm_acceleration(1, required, Some(reported), || panic!("unexpected retry"));
            if required && !reported {
                assert!(result.is_err());
            } else {
                assert_eq!(result.unwrap(), (1, reported));
            }
        }
    }
    let err = confirm_acceleration(1, true, None, || panic!("hardware required")).unwrap_err();
    assert_eq!(err.kind(), io::ErrorKind::Unsupported);
    let original = std::rc::Rc::new(1);
    let weak = std::rc::Rc::downgrade(&original);
    let (replacement, hardware) = confirm_acceleration(original, false, None, || {
        assert!(weak.upgrade().is_none());
        Ok(std::rc::Rc::new(2))
    })
    .unwrap();
    assert_eq!((*replacement, hardware), (2, false));
    let failed = confirm_acceleration(1, false, None, || {
        Err(io::Error::other("software unavailable"))
    });
    assert_eq!(failed.unwrap_err().to_string(), "software unavailable");
}

struct Sample {
    sps: Vec<u8>,
    pps: Vec<u8>,
    length_size: usize,
    data: Vec<u8>,
}

#[derive(Default)]
struct Stream {
    parameters: Option<(Vec<u8>, Vec<u8>)>,
}

fn kind(nal: &[u8]) -> io::Result<u8> {
    let Some(&header) = nal.first() else {
        return Err(invalid("Empty H.264 NAL unit."));
    };
    if header & 0x80 != 0 || nal.windows(3).any(|w| w == [0, 0, 1]) {
        return Err(invalid("Invalid H.264 NAL header or embedded start code."));
    }
    Ok(header & 31)
}

impl Stream {
    fn annex_b(&mut self, sample: Sample, force: bool) -> io::Result<Vec<u8>> {
        let Sample {
            sps,
            pps,
            length_size,
            data,
        } = sample;
        if !matches!(length_size, 1 | 2 | 4)
            || !(4..=65535).contains(&sps.len())
            || kind(&sps)? != 7
            || !(2..=65535).contains(&pps.len())
            || kind(&pps)? != 8
            || data.len() > LIMIT
        {
            return Err(invalid("Invalid AVC sample or parameter sets."));
        }
        if let Some((old_sps, old_pps)) = &self.parameters
            && (&sps != old_sps || &pps != old_pps)
        {
            return Err(invalid("VideoToolbox changed AVC configuration."));
        }
        let mut input = data.as_slice();
        let mut out = Vec::with_capacity(data.len());
        let mut picture = None;
        // Leave room for parameter sets. Only IDRs need this prefix.
        let prefix = 8 + sps.len() + pps.len();
        while !input.is_empty() {
            let (len, rest) = input
                .split_at_checked(length_size)
                .ok_or_else(|| invalid("Truncated AVC length."))?;
            let n = len.iter().fold(0usize, |v, &b| (v << 8) | usize::from(b));
            let (nal, rest) = rest
                .split_at_checked(n)
                .ok_or_else(|| invalid("Truncated AVC NAL unit."))?;
            input = rest;
            match kind(nal)? {
                k @ (1 | 5) => {
                    if picture.replace(k == 5).is_some_and(|idr| idr != (k == 5)) {
                        return Err(invalid("Mixed H.264 picture types."));
                    }
                }
                7 if nal == sps => continue,
                8 if nal == pps => continue,
                6 => (),
                9..=12 => continue,
                _ => return Err(invalid("Unsupported or inconsistent AVC NAL unit.")),
            }
            if prefix + out.len() + START.len() + n > LIMIT {
                return Err(invalid("H.264 picture exceeds the output limit."));
            }
            out.extend_from_slice(&START);
            out.extend_from_slice(nal);
        }
        let idr = picture.ok_or_else(|| invalid("AVC sample has no picture."))?;
        if !idr && (force || self.parameters.is_none()) {
            return Err(invalid("Expected an H.264 IDR picture."));
        }
        if idr {
            let mut framed = Vec::with_capacity(prefix + out.len());
            for nal in [&sps, &pps] {
                framed.extend_from_slice(&START);
                framed.extend_from_slice(nal);
            }
            framed.extend_from_slice(&out);
            out = framed;
        }
        self.parameters.get_or_insert((sps, pps));
        Ok(out)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use studio_media::avc::AvcStream;

    fn sample(length_size: usize, data: &[u8]) -> Sample {
        Sample {
            sps: vec![0x67, 66, 1, 31],
            pps: vec![0x68, 0x80],
            length_size,
            data: data.to_vec(),
        }
    }

    #[test]
    fn round_trip_multiple_slices_and_prefixes_through_recording_parser() {
        for size in [1, 2, 4] {
            let mut data = vec![];
            for nal in [&[6, 0x80][..], &[0x65, 0, 0, 3, 1], &[0x65, 2]] {
                data.extend_from_slice(&(nal.len() as u32).to_be_bytes()[4 - size..]);
                data.extend_from_slice(nal);
            }
            let mut stream = Stream::default();
            let mut parser = AvcStream::default();
            let frame = stream.annex_b(sample(size, &data), false).unwrap();
            let unit = parser.convert(&frame).unwrap().unwrap();
            assert!(unit.idr);
            assert_eq!(
                unit.bytes,
                [
                    0, 0, 0, 2, 6, 0x80, 0, 0, 0, 5, 0x65, 0, 0, 3, 1, 0, 0, 0, 2, 0x65, 2
                ]
            );
            assert_eq!(parser.parameters().unwrap().0, [0x67, 66, 1, 31]);
            let delta = stream.annex_b(sample(1, &[2, 0x41, 1]), false).unwrap();
            assert_eq!(delta, [0, 0, 0, 1, 0x41, 1]);
            assert!(!parser.convert(&delta).unwrap().unwrap().idr);
            assert_eq!(stream.annex_b(sample(size, &data), true).unwrap(), frame);
        }
    }

    #[test]
    fn reject_changed_configuration_or_missing_random_access() {
        let mut stream = Stream::default();
        let delta = || sample(1, &[2, 0x41, 1]);
        assert!(stream.annex_b(delta(), false).is_err());
        let idr = sample(1, &[4, 0x67, 66, 1, 31, 2, 0x68, 0x80, 2, 0x65, 1]);
        let first = stream.annex_b(idr, true).unwrap();
        assert_eq!(first.len(), 20);
        assert!(stream.annex_b(delta(), true).is_err());
        let mut idr = sample(1, &[2, 0x65, 1]);
        idr.pps[1] = 11;
        assert!(stream.annex_b(idr, false).is_err());
        assert!(
            stream
                .annex_b(sample(1, &[2, 0x68, 1, 2, 0x65, 1]), true)
                .is_err()
        );
    }

    #[test]
    fn reject_malformed_lengths_headers_and_mixed_pictures() {
        for s in [
            sample(0, &[1, 5]),
            sample(3, &[0, 0, 1, 5]),
            sample(4, &[0, 0]),
            sample(4, &[255; 4]),
            sample(1, &[0]),
            sample(1, &[1, 0x85]),
            sample(1, &[1, 6]),
            sample(1, &[1, 5, 1, 1]),
            sample(1, &[4, 5, 0, 0, 1]),
        ] {
            assert!(Stream::default().annex_b(s, false).is_err());
        }
    }
}
