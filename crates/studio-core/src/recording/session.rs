//! Bridge independently delayed software encoder outputs to the MP4 sink.

use super::{
    AacBitrate, Recording, RecordingConfig, RecordingMode, RecordingProfile, RecordingProgress,
    invalid,
};
use crate::flv::Flv;
use same_file::Handle;
use std::{
    collections::VecDeque,
    fs::{self, File},
    io::{self, BufWriter},
    num::NonZeroU32,
    path::{Path, PathBuf},
    sync::OnceLock,
};
use studio_media::{
    SAMPLE_RATE,
    avc::AvcStream,
    codec::{EncodedPacket, PacketSink, Track},
    frame::Timestamp,
};

/// Preflight requirement for all MP4 segments together, with no disk access.
/// The frame count includes any platform-specific codec lead-in.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct StorageEstimate {
    pub bytes: u64,
    pub headroom_percent: u8,
}

impl StorageEstimate {
    pub fn for_mp4(profile: impl Into<RecordingMode>, frames: u32) -> Self {
        Self::for_mp4_with_audio(profile, frames, AacBitrate::default())
    }

    pub fn for_mp4_with_audio(
        profile: impl Into<RecordingMode>,
        frames: u32,
        audio: AacBitrate,
    ) -> Self {
        let profile = profile.into();
        // The native Full HD fixture exceeded the nominal combined rate by
        // 17.4% over a minute. See docs/measurements/native-video-linux.md.
        let headroom_percent = match profile {
            RecordingMode::Hd30 | RecordingMode::Hd60 => 10,
            RecordingMode::FullHd30 | RecordingMode::FullHd60 => 20,
        };
        let bits_per_second = u64::from(profile.video_bps()) + u64::from(audio.bps());
        let bytes = (u64::from(frames) * bits_per_second * (100 + u64::from(headroom_percent)))
            .div_ceil(u64::from(profile.fps()) * 8 * 100);
        Self {
            bytes,
            headroom_percent,
        }
    }
}

type CapacityReader = Box<dyn FnOnce(&Path) -> io::Result<u64> + Send + Sync>;

/// H.264, AAC-LC. Hold at most two seconds of either track while the other
/// catches up. Only a complete IDR and matching parameter sets can open a file.
pub struct RecordingSession {
    directory: PathBuf,
    checked_parent: OnceLock<Handle>,
    recheck: Option<(u32, CapacityReader)>,
    progress: RecordingProgress,
    segment_seconds: NonZeroU32,
    mode: RecordingMode,
    audio_bitrate: AacBitrate,
    avc: AvcStream,
    sink: Option<Recording>,
    diagnostic: bool,
    priming: Option<u32>,
    flv: Option<Flv<BufWriter<File>>>,
    queues: [VecDeque<EncodedPacket>; 2],
    expected: [i64; 2],
    bytes: usize,
    failed: bool,
}

impl RecordingSession {
    pub fn new(directory: &Path) -> io::Result<Self> {
        Self::segmented(directory, RecordingConfig::DEFAULT_SEGMENT_SECONDS)
    }

    /// The interval is a target. A new file must begin on an IDR.
    pub fn segmented(directory: &Path, segment_seconds: NonZeroU32) -> io::Result<Self> {
        Self::with_profile(directory, segment_seconds, RecordingProfile::default())
    }

    /// Encoders can force an IDR at each target without keeping a separate
    /// copy of the configured rotation period.
    pub fn segment_seconds(&self) -> NonZeroU32 {
        self.segment_seconds
    }

    /// Encoder request schedule, including the initial picture.
    /// Publication still requires an IDR at or after the target interval.
    pub fn keyframe_due(&self, index: u32) -> bool {
        u64::from(index)
            .is_multiple_of(u64::from(self.segment_seconds().get()) * u64::from(self.mode.fps()))
    }

    pub fn mode(&self) -> RecordingMode {
        self.mode
    }

    /// Guard fixed-rate encoders against an incompatible session clock.
    pub fn profile_30(&self) -> io::Result<RecordingProfile> {
        match self.mode {
            RecordingMode::Hd30 => Ok(RecordingProfile::Hd30),
            RecordingMode::FullHd30 => Ok(RecordingProfile::FullHd30),
            RecordingMode::Hd60 | RecordingMode::FullHd60 => {
                Err(invalid("expected a 30 fps session"))
            }
        }
    }

    pub fn with_profile(
        directory: &Path,
        segment_seconds: NonZeroU32,
        profile: impl Into<RecordingMode>,
    ) -> io::Result<Self> {
        if directory.try_exists()? {
            return Err(io::Error::new(
                io::ErrorKind::AlreadyExists,
                "recording directory exists",
            ));
        }
        Ok(Self {
            directory: directory.to_owned(),
            checked_parent: OnceLock::new(),
            recheck: None,
            progress: RecordingProgress::new(directory),
            segment_seconds,
            mode: profile.into(),
            audio_bitrate: AacBitrate::default(),
            avc: AvcStream::default(),
            sink: None,
            diagnostic: false,
            priming: None,
            flv: None,
            queues: Default::default(),
            expected: [0; 2],
            bytes: 0,
            failed: false,
        })
    }

    /// Set the encoder target before the first capacity check. The first
    /// write must recheck the same rate, even after a long preview.
    pub fn with_audio_bitrate(mut self, bitrate: AacBitrate) -> io::Result<Self> {
        if self.checked_parent.get().is_some() || self.failed || self.expected != [0; 2] {
            return Err(invalid(
                "cannot change audio rate after preflight or submission",
            ));
        }
        self.audio_bitrate = bitrate;
        Ok(self)
    }

    /// One MP4 with an exact audio presentation window. Supply the first raw
    /// AAC packet at -leading ticks, including every priming and padding packet.
    /// This constructor never rotates the output.
    pub fn single_clip(
        directory: &Path,
        profile: RecordingProfile,
        leading: u32,
    ) -> io::Result<Self> {
        Self::with_aac_edits(directory, profile, leading, NonZeroU32::MAX)
    }

    /// Preserve one continuous AAC encoder timeline. Each IDR at or after
    /// the interval opens an independent file with its own audio edit.
    pub fn with_aac_edits(
        directory: &Path,
        profile: RecordingProfile,
        leading: u32,
        segment_seconds: NonZeroU32,
    ) -> io::Result<Self> {
        if leading > 8192 {
            return Err(invalid("excessive AAC priming"));
        }
        let mut session = Self::with_profile(directory, segment_seconds, profile)?;
        session.priming = Some(leading);
        Ok(session)
    }

    /// Audio frames excluded from presentation at the beginning of this
    /// recording. Unedited output (including shared MP4/FLV) returns None.
    pub fn aac_leading_frames(&self) -> Option<u32> {
        self.priming
    }

    /// Keep a handle on the capture thread to report the last published
    /// segment even if the encode worker exits before finish.
    pub fn progress(&self) -> RecordingProgress {
        self.progress.clone()
    }

    /// Only for offline tests. A single job must complete both files and
    /// uses one encoder pair. Live outputs require independent workers.
    pub fn diagnostic(directory: &Path) -> io::Result<Self> {
        Self::diagnostic_for(directory, RecordingProfile::default())
    }

    /// Use the requested recording dimensions for both offline containers.
    pub fn diagnostic_for(directory: &Path, profile: impl Into<RecordingMode>) -> io::Result<Self> {
        let mut session =
            Self::with_profile(directory, RecordingConfig::DEFAULT_SEGMENT_SECONDS, profile)?;
        session.diagnostic = true;
        Ok(session)
    }

    fn parent(&self) -> &Path {
        self.directory
            .parent()
            .filter(|dir| !dir.as_os_str().is_empty())
            .unwrap_or_else(|| Path::new("."))
    }

    fn check_parent(&self, expected: &Handle) -> io::Result<()> {
        let parent = self.parent();
        let current = parent.metadata().and_then(|info| {
            if !info.is_dir() {
                return Err(io::ErrorKind::NotADirectory.into());
            }
            Handle::from_path(parent)
        });
        match current {
            Ok(current) if current == *expected => Ok(()),
            other => {
                let cause = other
                    .err()
                    .unwrap_or_else(|| invalid("folder identity changed"));
                Err(io::Error::new(
                    cause.kind(),
                    format!(
                        "Save folder changed or became unavailable after the storage check: {} ({cause}). Check the drive and choose the folder again.",
                        parent.display()
                    ),
                ))
            }
        }
    }

    /// Check publication before capture and refresh capacity once at the
    /// first write. Source selection and preview can take arbitrarily long.
    pub fn prepare_live(
        mut self,
        frames: u32,
        mut available: impl FnMut(&Path) -> io::Result<u64> + Send + Sync + 'static,
    ) -> io::Result<Self> {
        if self.failed || self.expected != [0; 2] || self.recheck.is_some() {
            return Err(invalid("recording session already prepared or started"));
        }
        self.preflight(frames, &mut available)
            .map_err(|cause| self.progress.preflight_failure(cause))?;
        self.recheck = Some((frames, Box::new(available)));
        Ok(self)
    }

    fn check_capacity(
        &self,
        expected: &Handle,
        frames: u32,
        available: impl FnOnce(&Path) -> io::Result<u64>,
    ) -> io::Result<()> {
        let parent = self.parent();
        let reading = available(parent);
        self.check_parent(expected)?;
        let free = reading?;
        let mp4 = StorageEstimate::for_mp4_with_audio(self.mode, frames, self.audio_bitrate);
        // Offline diagnostics write the same packets to a second container.
        let required = if self.diagnostic {
            mp4.bytes * 2
        } else {
            mp4.bytes
        };
        if free < required {
            return Err(io::Error::new(
                io::ErrorKind::StorageFull,
                super::StorageShortfall {
                    parent: parent.to_owned(),
                    required,
                    available: free,
                },
            ));
        }
        Ok(())
    }

    /// Exercise publication on the same filesystem before opening a device.
    /// Include headroom for rate variation and container overhead. No space
    /// is reserved, so writes must still report failures.
    pub fn preflight(
        &self,
        frames: u32,
        available: impl FnOnce(&Path) -> io::Result<u64>,
    ) -> io::Result<()> {
        use std::io::Write;

        if frames == 0 || self.directory.file_name().is_none() {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "invalid destination or duration",
            ));
        }
        let parent = self.parent();
        let original = Handle::from_path(parent)?;
        self.check_capacity(&original, frames, available)?;
        let probe = tempfile::Builder::new()
            .prefix(".ruststudio-check-")
            .tempdir_in(parent)?;
        let partial = probe.path().join("probe.partial");
        {
            let mut file = File::create_new(&partial)?;
            file.write_all(b"RustStudio")?;
            file.sync_all()?;
        }
        fs::hard_link(&partial, probe.path().join("probe.mp4")).map_err(|e| {
            io::Error::new(
                e.kind(),
                format!("{}: recording requires hard links: {e}", parent.display()),
            )
        })?;
        fs::remove_file(partial)?;
        probe.close()?;
        self.check_parent(self.checked_parent.get_or_init(|| original))
    }

    /// Supply an optional Annex B sequence header before the first picture.
    pub fn header(&mut self, data: &[u8]) -> io::Result<()> {
        if !data.is_empty() && self.avc.inspect(data)?.is_some() {
            return Err(invalid("unexpected picture in sequence header"));
        }
        Ok(())
    }

    /// Signed PTS in 48 kHz ticks. The AAC encoder may emit a negative
    /// priming packet. All actual media must start at zero on each track.
    pub fn push(&mut self, track: Track, ticks: i64, data: Vec<u8>) -> io::Result<()> {
        if self.failed {
            return Err(invalid("session already failed"));
        }
        self.enqueue(track, ticks, data)
            .inspect_err(|_| self.failed = true)
    }

    fn enqueue(&mut self, track: Track, ticks: i64, data: Vec<u8>) -> io::Result<()> {
        // Keep coded audio ticks nonnegative. Order packets by presentation
        // time below so that AAC coverage reaches each video cut.
        let ticks = match (track, self.priming) {
            (Track::Audio, Some(leading)) => ticks
                .checked_add(i64::from(leading))
                .ok_or_else(|| invalid("AAC timestamp overflow"))?,
            _ => ticks,
        };
        let index = track as usize;
        let (payload, keyframe, duration) = match track {
            Track::Video => {
                let Some(unit) = self.avc.convert_owned(data)? else {
                    return Ok(());
                };
                (unit.bytes, unit.idr, self.mode.ticks_per_frame())
            }
            Track::Audio
                if self.priming.is_none() && ticks == -1024 && self.expected[index] == 0 =>
            {
                return Ok(());
            }
            Track::Audio => (data, true, 1024),
        };
        if ticks != self.expected[index] || payload.is_empty() {
            return Err(invalid("empty or discontinuous encoder output"));
        }
        self.bytes += payload.len();
        if self.bytes > 16 * 1024 * 1024
            || (self.queues[index].len() + 1) * duration as usize > 2 * SAMPLE_RATE as usize
        {
            return Err(invalid("encoder interleave queue full"));
        }
        self.expected[index] += i64::from(duration);
        self.queues[index].push_back(EncodedPacket {
            stream_id: index as u32 + 1,
            track,
            pts: Timestamp {
                ticks,
                ticks_per_second: NonZeroU32::new(SAMPLE_RATE).unwrap(),
            },
            dts_ticks: ticks,
            duration: NonZeroU32::new(duration).unwrap(),
            keyframe,
            config_version: 1,
            // Release spare capacity before charging the queue for only the
            // logical length. Exact-sized encoder buffers keep their allocation.
            payload: payload.into_boxed_slice().into(),
        });
        self.flush(false)
    }

    fn flush(&mut self, draining: bool) -> io::Result<()> {
        loop {
            let index = match (self.queues[0].front(), self.queues[1].front()) {
                (Some(video), Some(audio)) => {
                    usize::from(video.pts.ticks > super::presentation(audio, self.priming))
                }
                (Some(_), None) if draining => 0,
                (None, Some(_)) if draining => 1,
                _ => return Ok(()),
            };
            let packet = self.queues[index].pop_front().unwrap();
            self.bytes -= packet.payload.len();
            if self.sink.is_none() {
                let (sps, pps) = self
                    .avc
                    .parameters()
                    .ok_or_else(|| invalid("missing SPS/PPS"))?;
                let config = RecordingConfig {
                    width: self.mode.width() as u16,
                    height: self.mode.height() as u16,
                    sps: sps.to_vec(),
                    pps: pps.to_vec(),
                    segment_seconds: self.segment_seconds,
                };
                // Drop the parent handle once the output directory takes over.
                let checked = self.checked_parent.take();
                if let Some(expected) = &checked {
                    self.check_parent(expected)
                        .map_err(|cause| self.progress.preflight_failure(cause))?;
                    if let Some((frames, available)) = self.recheck.take() {
                        self.check_capacity(expected, frames, available)
                            .map_err(|cause| self.progress.preflight_failure(cause))?;
                    }
                }
                self.sink = Some(Recording::start(
                    &self.directory,
                    config.clone(),
                    self.progress(),
                    self.priming,
                )?);
                if self.diagnostic {
                    self.sink.as_ref().unwrap().dir.check()?;
                    let file = File::create_new(self.directory.join("shared.partial.flv"))?;
                    self.flv = Some(Flv::new(BufWriter::new(file), &config)?);
                }
            }
            // A final 60 fps IDR may be covered entirely by the previous
            // 1024-tick AAC packet. Keep it with that audio instead of opening
            // a video-only segment. Edited segments carry their own preroll.
            let allow_cut = !draining || self.priming.is_some() || !self.queues[1].is_empty();
            self.sink
                .as_mut()
                .unwrap()
                .write_packet(&packet, allow_cut)?;
            if let Some(flv) = &mut self.flv {
                flv.write(&packet)?;
            }
        }
    }

    /// Check that draining returned every requested picture and enough AAC
    /// for the entire clip. The last AAC block can include padding.
    pub fn finish(mut self, video_frames: u32) -> io::Result<u32> {
        let ticks = i64::from(video_frames) * i64::from(self.mode.ticks_per_frame());
        let audio_end = ticks + i64::from(self.priming.unwrap_or(0));
        if self.failed
            || video_frames == 0
            || self.expected[0] != ticks
            || !(audio_end..audio_end + 1024).contains(&self.expected[1])
        {
            return Err(invalid(
                "encoder drain did not cover the requested duration",
            ));
        }
        self.flush(true)?;
        let sink = self.sink.ok_or_else(|| invalid("missing media"))?;
        let count = sink.completed_segments() + 1;
        if let Some(flv) = self.flv {
            let file = flv
                .finish_into()?
                .into_inner()
                .map_err(|e| e.into_error())?;
            file.sync_all()?;
            let dir = sink.finish_directory()?;
            dir.publish(
                file,
                &self.directory.join("shared.partial.flv"),
                &self.directory.join("shared.flv"),
                None,
            )
            .map_err(|cause| {
                io::Error::new(
                    cause.kind(),
                    format!("Could not publish shared.flv: {cause}"),
                )
            })?;
        } else {
            sink.finish()?;
        }
        Ok(count)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn queued_packets_keep_exact_sized_encoder_buffers() {
        let root = tempfile::tempdir().unwrap();
        for (track, input, expected) in [
            (
                Track::Video,
                vec![0, 0, 0, 1, 0x65, 0x80],
                vec![0, 0, 0, 2, 0x65, 0x80],
            ),
            (Track::Audio, vec![0x11, 0x22], vec![0x11, 0x22]),
        ] {
            let mut session = RecordingSession::new(&root.path().join("output")).unwrap();
            let original = input.as_ptr();
            session.push(track, 0, input).unwrap();
            let packet = session.queues[track as usize].front().unwrap();
            assert_eq!(packet.payload.as_ptr(), original);
            assert_eq!(packet.payload, expected);
            assert_eq!(session.bytes, expected.len());
            let shared = packet.clone();
            drop(session);
            assert_eq!(shared.payload.as_ptr(), original);
            assert_eq!(shared.payload, expected);
        }
    }
}
