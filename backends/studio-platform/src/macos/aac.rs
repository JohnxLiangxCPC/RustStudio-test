//! Bounded input and packet timing for the AudioToolbox AAC-LC encoder.
use std::{io, num::NonZeroU32};
use studio_media::{
    SAMPLE_RATE,
    codec::{EncodedPacket, Track},
    frame::{AudioBlock, Layout, Timestamp},
};

#[cfg(all(target_os = "macos", feature = "macos-codecs"))]
mod converter;
#[cfg(all(target_os = "macos", feature = "macos-codecs"))]
pub use converter::AacEncoder;

pub const FRAMES: u32 = 1024;
pub const AUDIO_SPECIFIC_CONFIG: [u8; 2] = [0x11, 0x90]; // AAC-LC, 48 kHz stereo
const SAMPLES: usize = FRAMES as usize * 2;

fn invalid(message: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

// AudioConverter may keep reading the most recently supplied data until
// the next input callback. Keep its storage stable across output polls.
struct Input {
    active: Box<[f32; SAMPLES]>,
    pending: Box<[f32; SAMPLES]>,
    frames: usize,
    draining: bool,
    eof: bool,
}

impl Input {
    fn pull(&mut self) -> Option<&mut [f32]> {
        if self.frames == 0 {
            self.eof = self.draining;
            return None;
        }
        std::mem::swap(&mut self.active, &mut self.pending);
        let len = std::mem::take(&mut self.frames) * 2;
        Some(&mut self.active[..len])
    }
}

struct State {
    input: Input,
    submitted: i64,
    next_pts: i64,
    drained: bool,
}

impl State {
    fn new(leading: u32) -> io::Result<Self> {
        if leading > 8 * FRAMES {
            return Err(invalid("Unexpected AAC encoder priming duration."));
        }
        Ok(Self {
            input: Input {
                active: Box::new([0.0; SAMPLES]),
                pending: Box::new([0.0; SAMPLES]),
                frames: 0,
                draining: false,
                eof: false,
            },
            submitted: 0,
            next_pts: -i64::from(leading),
            drained: false,
        })
    }

    fn submit(&mut self, block: AudioBlock<'_>) -> io::Result<()> {
        if self.input.draining {
            return Err(invalid("AAC input is already draining."));
        }
        if self.input.frames != 0 {
            return Err(io::Error::new(
                io::ErrorKind::WouldBlock,
                "Poll AAC output before submitting another block.",
            ));
        }
        if block.layout() != Layout::Stereo
            || block.sample_rate.get() != SAMPLE_RATE
            || block.pts.ticks_per_second.get() != SAMPLE_RATE
            || block.pts.ticks != self.submitted
            || block.first_sample != self.submitted as u64
            || block.frames() > FRAMES as usize
            || block
                .samples()
                .iter()
                .any(|s| !s.is_finite() || s.abs() > 1.0)
        {
            return Err(invalid(
                "Expected contiguous normalized 48 kHz stereo AAC input of at most 1024 frames.",
            ));
        }
        self.submitted = self
            .submitted
            .checked_add(block.frames() as i64)
            .ok_or_else(|| invalid("AAC input duration overflow."))?;
        self.input.pending[..block.samples().len()].copy_from_slice(block.samples());
        self.input.frames = block.frames();
        Ok(())
    }

    fn begin_drain(&mut self) -> io::Result<()> {
        if self.submitted == 0 || self.input.draining {
            return Err(invalid(
                "AAC drain needs nonempty input and may only start once.",
            ));
        }
        self.input.draining = true;
        Ok(())
    }

    fn packet(&mut self, data: &[u8]) -> io::Result<EncodedPacket> {
        if self.drained || data.is_empty() || self.submitted == 0 || self.next_pts >= self.submitted
        {
            return Err(invalid("Unexpected AAC access unit."));
        }
        let ticks = self.next_pts;
        self.next_pts = ticks
            .checked_add(i64::from(FRAMES))
            .ok_or_else(|| invalid("AAC output duration overflow."))?;
        Ok(EncodedPacket {
            stream_id: 2,
            track: Track::Audio,
            pts: Timestamp {
                ticks,
                ticks_per_second: NonZeroU32::new(SAMPLE_RATE).unwrap(),
            },
            dts_ticks: ticks,
            duration: NonZeroU32::new(FRAMES).unwrap(),
            keyframe: true,
            config_version: 1,
            payload: data.to_vec().into(),
        })
    }

    fn complete(&mut self) -> io::Result<()> {
        if !self.input.eof || self.next_pts < self.submitted {
            return Err(invalid(
                "AAC encoder stopped before consuming and covering all input.",
            ));
        }
        self.drained = true;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn pcm(first: u64, samples: &[f32]) -> AudioBlock<'_> {
        let rate = NonZeroU32::new(SAMPLE_RATE).unwrap();
        AudioBlock::new(
            first,
            Timestamp {
                ticks: first as i64,
                ticks_per_second: rate,
            },
            rate,
            Layout::Stereo,
            samples,
        )
        .unwrap()
    }

    #[test]
    fn input_storage_survives_submit_until_the_next_pull() {
        let mut state = State::new(0).unwrap();
        let mut data = [0.25; 960];
        state.submit(pcm(0, &data)).unwrap();
        data.fill(-0.5);
        assert_eq!(
            state.submit(pcm(480, &data)).unwrap_err().kind(),
            io::ErrorKind::WouldBlock
        );
        assert_eq!(state.input.pull().unwrap(), &[0.25; 960]);
        state.submit(pcm(480, &data)).unwrap();
        assert_eq!(state.input.active[0], 0.25);
        assert_eq!(state.input.pull().unwrap(), &data);
        assert!(state.input.pull().is_none());
        assert!(!state.input.eof);
    }

    #[test]
    fn timestamps_preserve_non_packet_aligned_priming_and_padding() {
        let mut state = State::new(2112).unwrap();
        state.submit(pcm(0, &[0.0; 2048])).unwrap();
        state.begin_drain().unwrap();
        assert!(state.input.pull().is_some());
        assert!(state.input.pull().is_none());
        for tick in [-2112, -1088, -64, 960] {
            let packet = state.packet(&[0xa1, 0x20]).unwrap();
            assert_eq!((packet.pts.ticks, packet.dts_ticks), (tick, tick));
            assert_eq!(packet.pts.ticks_per_second.get(), 48000);
            assert_eq!(packet.duration.get(), 1024);
            assert_eq!(packet.track, Track::Audio);
            assert_eq!(&*packet.payload, &[0xa1, 0x20]);
        }
        assert!(state.packet(&[0]).is_err());
        state.complete().unwrap();
        assert_eq!(state.next_pts - state.submitted, 960);
        assert_eq!(AUDIO_SPECIFIC_CONFIG, [0x11, 0x90]);
    }

    #[test]
    fn malformed_and_discontinuous_blocks_cannot_advance_the_clock() {
        let mut state = State::new(0).unwrap();
        assert!(State::new(8193).is_err());
        assert!(state.begin_drain().is_err());
        for samples in [&[0.0; 2050][..], &[0.0, f32::NAN], &[1.2, -0.7]] {
            assert!(state.submit(pcm(0, samples)).is_err());
        }
        let mut wrong = pcm(0, &[0.0; 2]);
        wrong.pts.ticks = 1;
        assert!(state.submit(wrong).is_err());
        assert!(state.submit(pcm(1, &[0.0; 2])).is_err());
        state.submit(pcm(0, &[0.0; 2])).unwrap();
        assert!(state.packet(&[]).is_err());
        state.begin_drain().unwrap();
        assert!(state.begin_drain().is_err());
        assert!(state.submit(pcm(1, &[0.0; 2])).is_err());
        assert!(state.complete().is_err());
        state.input.pull().unwrap();
        assert!(state.input.pull().is_none());
        assert!(state.complete().is_err());
    }
}
