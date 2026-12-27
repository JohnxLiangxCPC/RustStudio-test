//! Check delayed Media Foundation outputs, including packets returned at
//! drain. Keep only the AVC configuration and the next timestamp per track.
use super::{FRAMES, SIZE};
use std::io;
use studio_media::avc::AvcStream;

#[derive(Default)]
pub(crate) struct Output {
    stream: AvcStream,
    video_ticks: i64,
    audio: AacClock,
}

/// Track native transform output across buffered submissions and drain.
/// A negative priming packet can precede the first input block. Only the
/// block at native time zero contains the explicit Windows MP4 preroll.
#[derive(Default)]
pub(crate) struct AacClock {
    next: i64,
    primed: bool,
}

impl AacClock {
    pub(crate) fn presentation(
        &mut self,
        ticks: i64,
        data: &[u8],
        leading: u32,
    ) -> io::Result<Option<i64>> {
        if data.is_empty() {
            return Err(invalid("Empty AAC packet."));
        }
        if ticks == -(SIZE as i64) && self.next == 0 && !self.primed {
            self.primed = true;
            return Ok(None);
        }
        if ticks != self.next {
            return Err(invalid("Discontinuous AAC timestamps."));
        }
        self.next = ticks
            .checked_add(SIZE as i64)
            .ok_or_else(|| invalid("AAC timestamp overflow."))?;
        Ok(Some(ticks - i64::from(leading)))
    }
}

fn invalid(message: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

impl Output {
    fn header(&mut self, data: &[u8]) -> io::Result<()> {
        if !data.is_empty() && self.stream.inspect(data)?.is_some() {
            return Err(invalid("Unexpected picture in H.264 preflight header."));
        }
        Ok(())
    }

    pub(crate) fn video(&mut self, ticks: i64, data: &[u8]) -> io::Result<()> {
        let Some(unit) = self.stream.inspect(data)? else {
            return Ok(());
        };
        if self.video_ticks == 0 && (!unit.idr || self.stream.parameters().is_none()) {
            return Err(invalid(
                "H.264 preflight missing initial IDR or configuration.",
            ));
        }
        if ticks != self.video_ticks {
            return Err(invalid("Discontinuous H.264 preflight timestamps."));
        }
        self.video_ticks += 1600;
        Ok(())
    }

    pub(crate) fn audio(&mut self, ticks: i64, data: &[u8]) -> io::Result<()> {
        self.audio.presentation(ticks, data, 0).map(|_| ())
    }

    pub(crate) fn complete(&self) -> io::Result<()> {
        let end = i64::from(FRAMES) * 1600;
        if self.video_ticks != end || self.audio.next != end {
            return Err(invalid(
                "Media Foundation preflight did not drain the expected duration.",
            ));
        }
        Ok(())
    }
}

#[cfg(windows)]
pub(crate) fn run(control: &crate::Control) -> io::Result<Option<std::time::Duration>> {
    use studio_platform::windows::encoder::SoftwareCodecs;
    if control.stop_requested() {
        return Ok(None);
    }
    let profile = control.profile();
    let mut codecs = SoftwareCodecs::open_for(profile)?;
    let mut output = Output::default();
    output.header(&codecs.sequence_header()?)?;
    let mut pcm = crate::aac::AacInput::default();
    let Some(elapsed) = super::exercise(control, profile.mode(), None, |_, pixels, samples| {
        for sample in codecs.video(&pixels)? {
            output.video(sample.ticks, &sample.bytes)?;
        }
        pcm.push(samples, |block| {
            for sample in codecs.audio(block)? {
                output.audio(sample.ticks, &sample.bytes)?;
            }
            Ok(())
        })
    })?
    else {
        return Ok(None);
    };
    // Some transforms buffer several pictures. Include their final work in
    // the budget, so an encoder cannot pass by deferring all its output.
    let drain = std::time::Instant::now();
    let (video, audio) = codecs.finish()?;
    for sample in video {
        output.video(sample.ticks, &sample.bytes)?;
    }
    for sample in audio {
        output.audio(sample.ticks, &sample.bytes)?;
    }
    if control.stop_requested() {
        return Ok(None);
    }
    output.complete()?;
    let elapsed = elapsed + drain.elapsed();
    super::check_budget(control, elapsed)?;
    Ok(Some(elapsed))
}

#[cfg(test)]
mod tests {
    use super::*;
    const CONFIG: &[u8] = &[0, 0, 1, 0x67, 0x42, 0, 31, 0, 0, 1, 0x68, 0x80];
    const IDR: &[u8] = &[0, 0, 1, 0x65, 0x80];
    const DELTA: &[u8] = &[0, 0, 1, 0x41, 0x80];

    #[test]
    fn windows_aac_keeps_the_input_at_zero_with_or_without_native_priming() {
        for leading in [0, 1024] {
            for native in [false, true] {
                let mut clock = AacClock::default();
                if native {
                    assert_eq!(clock.presentation(-1024, &[1], leading).unwrap(), None);
                    assert!(clock.presentation(-1024, &[1], leading).is_err());
                }
                for ticks in [0, 1024, 2048] {
                    assert_eq!(
                        clock.presentation(ticks, &[2], leading).unwrap(),
                        Some(ticks - i64::from(leading))
                    );
                }
                for invalid in [-1024, i64::MIN, 2048, 4096] {
                    assert!(clock.presentation(invalid, &[3], leading).is_err());
                }
                assert!(clock.presentation(3072, &[], leading).is_err());
            }
        }
    }

    #[test]
    fn drain_requires_both_complete_tracks_with_optional_negative_priming() {
        for primed in [false, true] {
            let mut check = Output::default();
            check.header(&[]).unwrap();
            if primed {
                check.audio(-1024, &[1]).unwrap();
                check.video(0, CONFIG).unwrap();
            } else {
                check.header(CONFIG).unwrap();
            }
            check.video(0, IDR).unwrap();
            for i in 1..31 {
                check.video(i * 1600, DELTA).unwrap();
            }
            for i in 0..49 {
                check.audio(i * 1024, &[1]).unwrap();
            }
            assert!(check.complete().is_err());
            check.video(31 * 1600, DELTA).unwrap();
            assert!(check.complete().is_err());
            check.audio(49 * 1024, &[1]).unwrap();
            check.complete().unwrap();
            check.audio(50 * 1024, &[1]).unwrap();
            assert!(check.complete().is_err());
        }
    }

    #[test]
    fn reject_unusable_configuration_missing_keyframes_and_clock_faults() {
        let mut check = Output::default();
        assert!(check.header(IDR).is_err());
        assert!(check.video(0, IDR).is_err());
        check.header(CONFIG).unwrap();
        assert!(check.video(0, DELTA).is_err());
        check.video(0, IDR).unwrap();
        assert!(check.video(1601, DELTA).is_err());
        assert!(check.audio(0, &[]).is_err());
        check.audio(-1024, &[1]).unwrap();
        assert!(check.audio(-1024, &[1]).is_err());
        assert!(check.audio(1024, &[1]).is_err());
        check.audio(0, &[1]).unwrap();
        assert!(check.audio(0, &[1]).is_err());
    }
}
