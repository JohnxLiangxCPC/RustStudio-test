//! Preallocated batches swapped between native audio callbacks and the
//! capture driver. Never lend a framework buffer to the mixer.
use super::timeline::SampleTime;
use std::{io, num::NonZeroU32};
use studio_media::{SAMPLE_RATE, Stereo};

const MAX_FRAMES: usize = SAMPLE_RATE as usize / 10;
const MAX_PACKETS: usize = 128;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum InputKind {
    Playback,
    Microphone,
}

pub(super) type Consumer<'a> = dyn FnMut(InputKind, u64, &[Stereo]) -> io::Result<()> + 'a;

fn invalid(message: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

/// Convert absolute host time once. Use the same rounding for screen,
/// system playback and microphone packets, regardless of native timescale.
pub(super) fn host_position(host: SampleTime) -> io::Result<u64> {
    host.pts
        .rescale(NonZeroU32::new(SAMPLE_RATE).unwrap())
        .filter(|_| host.epoch == 0)
        .and_then(|t| u64::try_from(t.ticks).ok())
        .ok_or_else(|| invalid("Invalid macOS host timestamp."))
}

/// Reused scratch for a single system packet, including multi-chunk copies.
pub(super) struct Playback(Vec<Stereo>);

impl Playback {
    pub fn new() -> Self {
        Self(Vec::with_capacity(MAX_FRAMES))
    }

    pub fn clear(&mut self) {
        self.0.clear();
    }

    pub fn samples(&self) -> &[Stereo] {
        &self.0
    }

    /// The raw level meter has already checked these samples for finiteness.
    pub fn append(&mut self, data: &[f32], planar: bool) -> io::Result<()> {
        let count = data.len() / 2;
        if count == 0 || !data.len().is_multiple_of(2) || count > MAX_FRAMES - self.0.len() {
            return Err(invalid(
                "Expected up to 100 ms of stereo PCM per mix packet.",
            ));
        }
        for i in 0..count {
            let frame = if planar {
                [data[i], data[count + i]]
            } else {
                [data[2 * i], data[2 * i + 1]]
            };
            self.0.push(frame.map(|s| s.clamp(-1.0, 1.0)));
        }
        Ok(())
    }
}

struct Header {
    kind: InputKind,
    time: SampleTime,
    len: usize,
}

pub(super) struct Batch {
    frames: Vec<Stereo>,
    packets: Vec<Header>,
    used: [usize; 2],
}

impl Batch {
    pub fn new() -> Self {
        Self {
            frames: Vec::with_capacity(2 * MAX_FRAMES),
            packets: Vec::with_capacity(MAX_PACKETS),
            used: [0; 2],
        }
    }

    pub fn is_empty(&self) -> bool {
        self.packets.is_empty()
    }

    fn reserve(&mut self, kind: InputKind, time: SampleTime, len: usize) -> io::Result<()> {
        let used = &mut self.used[kind as usize];
        if len == 0 || len > MAX_FRAMES - *used || self.packets.len() == MAX_PACKETS {
            return Err(invalid(
                "The macOS mix input batch is empty or exceeded its capacity.",
            ));
        }
        *used += len;
        self.packets.push(Header { kind, time, len });
        Ok(())
    }

    pub fn playback(&mut self, time: SampleTime, pcm: &[Stereo]) -> io::Result<()> {
        self.reserve(InputKind::Playback, time, pcm.len())?;
        self.frames.extend_from_slice(pcm);
        Ok(())
    }

    pub fn microphone(&mut self, time: SampleTime, pcm: &[f32]) -> io::Result<()> {
        self.reserve(InputKind::Microphone, time, pcm.len())?;
        self.frames
            .extend(pcm.iter().map(|s| [s.clamp(-1.0, 1.0); 2]));
        Ok(())
    }

    /// Microphone timestamps are already on the host clock. Convert only
    /// playback PTS, while the stream synchronization clock remains live.
    pub fn drain(
        &mut self,
        playback_host: impl Fn(SampleTime) -> io::Result<SampleTime>,
        consumer: &mut Consumer<'_>,
    ) -> io::Result<()> {
        let mut start = 0;
        for header in &self.packets {
            let host = match header.kind {
                InputKind::Playback => playback_host(header.time)?,
                InputKind::Microphone => header.time,
            };
            let position = host_position(host)?;
            let end = start + header.len;
            consumer(header.kind, position, &self.frames[start..end])?;
            start = end;
        }
        self.frames.clear();
        self.packets.clear();
        self.used = [0; 2];
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn time(tick: i64) -> SampleTime {
        SampleTime::new(tick, 1000, 0).unwrap()
    }

    #[test]
    fn planar_and_interleaved_chunks_share_one_timestamp_and_mono_is_centered() {
        let mut packet = Playback::new();
        packet.append(&[1.2, -0.3, 0.8, 0.5], true).unwrap();
        packet.append(&[0.1, -1.5], false).unwrap();
        let mut batch = Batch::new();
        batch.playback(time(1), packet.samples()).unwrap();
        packet.clear();
        batch.microphone(time(5), &[0.1, -1.1]).unwrap();
        let mut seen = Vec::new();
        batch
            .drain(
                |stamp| Ok(time(stamp.pts.ticks + 3)),
                &mut |kind, start, pcm| {
                    seen.push((kind, start, pcm.to_vec()));
                    Ok(())
                },
            )
            .unwrap();
        assert_eq!(
            seen[0],
            (
                InputKind::Playback,
                192,
                vec![[1.0, 0.8], [-0.3, 0.5], [0.1, -1.0]]
            )
        );
        assert_eq!(
            seen[1],
            (InputKind::Microphone, 240, vec![[0.1; 2], [-1.0; 2]])
        );
        assert!(batch.is_empty());
    }

    #[test]
    fn capacity_limits_are_independent_and_storage_is_reused() {
        let mut batch = Batch::new();
        let storage = (batch.frames.as_ptr(), batch.packets.as_ptr());
        let mut packet = Playback::new();
        assert!(packet.append(&[1.0], false).is_err());
        packet.append(&[0.0; MAX_FRAMES * 2], true).unwrap();
        assert!(packet.append(&[0.0; 2], true).is_err());
        for _ in 0..3 {
            batch.playback(time(1), packet.samples()).unwrap();
            assert!(batch.playback(time(2), &[[0.0; 2]]).is_err());
            batch.microphone(time(2), &[0.0; MAX_FRAMES]).unwrap();
            batch.drain(Ok, &mut |_, _, _| Ok(())).unwrap();
            assert_eq!((batch.frames.as_ptr(), batch.packets.as_ptr()), storage);
        }
        for i in 0..MAX_PACKETS {
            batch.microphone(time(i as i64), &[0.0]).unwrap();
        }
        assert!(batch.microphone(time(200), &[0.0]).is_err());
    }

    #[test]
    fn reject_invalid_host_origins_and_propagate_consumer_errors() {
        let mut batch = Batch::new();
        batch.playback(time(0), &[[0.0; 2]]).unwrap();
        for stamp in [time(-1), SampleTime::new(0, 1, 1).unwrap(), time(i64::MAX)] {
            assert!(
                batch
                    .drain(|_| Ok(stamp), &mut |_, _, _| panic!("unexpected mix"))
                    .is_err()
            );
        }
        let error = batch
            .drain(Ok, &mut |_, _, _| Err(io::Error::other("mix failed")))
            .unwrap_err();
        assert_eq!(error.to_string(), "mix failed");
    }
}
