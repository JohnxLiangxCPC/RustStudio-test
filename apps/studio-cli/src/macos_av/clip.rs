//! One encoder pair spans all files. Each IDR cut receives its own audio
//! edit. Publish the last file only after both encoders drain.
use super::{STEP, Stereo, invalid, worker::Writer};
use std::{io, num::NonZeroU32};
use studio_core::recording::RecordingSession;
use studio_media::{
    SAMPLE_RATE,
    codec::{AudioEncoder, EncoderOutput, Track},
    frame::{AudioBlock, Layout, Timestamp},
};

#[cfg(all(target_os = "macos", feature = "macos-codecs"))]
use studio_platform::macos::h264::EncodeTiming;

pub(super) trait Video {
    #[cfg(all(target_os = "macos", feature = "macos-codecs"))]
    fn timing(&self) -> Option<EncodeTiming> {
        None
    }
    fn encode(&mut self, nv12: &[u8], idr: bool) -> io::Result<Vec<u8>>;
    fn finish(self) -> io::Result<u32>;
}

pub(super) trait Audio: AudioEncoder<Error = io::Error> {
    fn padding(&self) -> Option<u32>;
}

pub(super) struct Clip<A, V> {
    pub job: RecordingSession,
    pub audio: A,
    pub video: V,
    pub leading: u32,
    pub hardware: bool,
    pub packets: u32,
}

#[derive(Debug)]
pub struct Encoded {
    #[cfg(all(target_os = "macos", feature = "macos-codecs"))]
    pub timing: Option<EncodeTiming>,
    pub segments: u32,
    pub hardware: bool,
    /// Distinct encoder outputs, excluding repeated decoder preroll.
    pub packets: u32,
    pub leading: u32,
    pub padding: u32,
}

impl<A: Audio, V> Clip<A, V> {
    fn poll(&mut self, draining: bool, submitted: i64) -> io::Result<()> {
        loop {
            match self.audio.poll_output()? {
                EncoderOutput::Pending if !draining => return Ok(()),
                EncoderOutput::Drained if draining => return Ok(()),
                EncoderOutput::Packet(packet) => {
                    let ticks = i64::from(self.packets) * 1024 - i64::from(self.leading);
                    if packet.track != Track::Audio
                        || packet.stream_id != 2
                        || packet.config_version != 1
                        || packet.pts.ticks_per_second.get() != SAMPLE_RATE
                        || packet.pts.ticks != ticks
                        || packet.dts_ticks != ticks
                        || packet.duration.get() != 1024
                        || ticks >= submitted
                    {
                        return Err(invalid("Unexpected live AAC packet."));
                    }
                    self.job.push(Track::Audio, ticks, packet.payload.into())?;
                    self.packets += 1;
                }
                _ => return Err(invalid("AAC stopped early or stalled during drain.")),
            }
        }
    }
}

impl<A: Audio, V: Video> Writer for Clip<A, V> {
    type Output = Encoded;
    fn write(&mut self, index: u32, nv12: &[u8], pcm: &[Stereo; STEP]) -> io::Result<()> {
        let mut first = i64::from(index) * STEP as i64;
        let image = self.video.encode(nv12, self.job.keyframe_due(index))?;
        self.job.push(Track::Video, first, image)?;
        let rate = NonZeroU32::new(SAMPLE_RATE).unwrap();
        // AudioToolbox accepts at most 1024 frames per input. Do not pad
        // the final 576 frames of each interval or shift the next timestamp.
        for chunk in pcm.chunks(1024) {
            let input = AudioBlock::new(
                first as u64,
                Timestamp {
                    ticks: first,
                    ticks_per_second: rate,
                },
                rate,
                Layout::Stereo,
                chunk.as_flattened(),
            )
            .ok_or_else(|| invalid("Invalid live stereo block."))?;
            self.audio.submit(input)?;
            first += chunk.len() as i64;
            self.poll(false, first)?;
        }
        Ok(())
    }

    fn finish(mut self, frames: u32) -> io::Result<Encoded> {
        let samples = i64::from(frames) * STEP as i64;
        self.audio.begin_drain()?;
        self.poll(true, samples)?;
        #[cfg(all(target_os = "macos", feature = "macos-codecs"))]
        let timing = self.video.timing();
        let pad = i64::from(self.packets) * 1024 - i64::from(self.leading) - samples;
        if !(0..1024).contains(&pad)
            || self.audio.padding() != Some(pad as u32)
            || self.video.finish()? != frames
        {
            return Err(invalid("Incomplete macOS encoder drain."));
        }
        let segments = self.job.finish(frames)?;
        Ok(Encoded {
            #[cfg(all(target_os = "macos", feature = "macos-codecs"))]
            timing,
            segments,
            hardware: self.hardware,
            packets: self.packets,
            leading: self.leading,
            padding: pad as u32,
        })
    }
}

pub(super) fn require_new(path: &std::path::Path) -> io::Result<()> {
    if path.try_exists()? {
        return Err(io::Error::new(
            io::ErrorKind::AlreadyExists,
            "Recording directory exists. Choose a new directory to preserve previous files.",
        ));
    }
    Ok(())
}

pub(super) use crate::segment_trial::TRIAL_FRAMES;

pub(super) fn trial<W: Writer>(
    mut writer: W,
    profile: crate::RecordingProfile,
) -> io::Result<W::Output> {
    crate::segment_trial::generate(profile, |index, image, pcm| writer.write(index, image, pcm))?;
    writer.finish(TRIAL_FRAMES)
}

/// Keep the progress handle on the caller thread until every writer has
/// exited. A failed session cannot lend its path or counters to the next one.
pub(super) fn run<A: Audio, V: Video, R>(
    path: &std::path::Path,
    seconds: u32,
    control: &crate::Control,
    open: impl FnOnce() -> io::Result<Clip<A, V>> + Send,
    capture: impl FnOnce(
        &mut dyn FnMut(super::Interval<'_>) -> io::Result<()>,
    ) -> io::Result<Option<(R, u32)>>,
) -> io::Result<Option<(R, Encoded)>> {
    if control.frames() != 0 {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "Expected a fresh recording control.",
        ));
    }
    if !(1..=28800).contains(&seconds) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "Expected 1 to 28800 seconds.",
        ));
    }
    require_new(path)?;
    if control.stop_requested() {
        return Ok(None);
    }
    let mut progress = None;
    let result = super::worker::run(
        || {
            let clip = open()?;
            let current = clip.job.progress();
            control.track_publication(current.clone())?;
            progress = Some(current);
            control.encoder_ready(crate::RecordingEncoder::VideoToolbox {
                hardware: clip.hardware,
            })?;
            Ok(clip)
        },
        capture,
    );
    result.map_err(|cause| match progress {
        Some(state) => state.failure(cause),
        None => cause,
    })
}

#[cfg(test)]
pub(super) mod tests;
