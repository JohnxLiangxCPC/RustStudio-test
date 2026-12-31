//! P0 MP4 sink for interleaved AVC (four-byte NAL lengths, no B frames)
//! and raw AAC-LC stereo. Encoders supply contiguous timestamps from zero
//! in 48 kHz ticks, with video first on ties. The edited mode retains
//! AAC priming and uses an edit list to define the presentation window.

mod edit;
mod progress;
mod session;
use progress::Phase;
pub use progress::{
    FileSyncProbe, FileSyncTiming, PublishedAudioSpan, RecordingProgress, SegmentTiming,
    StorageIssue, StorageShortfall, SyncAtTimeout, ThreadCounters,
};
pub use session::{RecordingSession, StorageEstimate};
pub use studio_media::codec::{RecordingMode, RecordingProfile};

use mp4::{AacConfig, AvcConfig, Mp4Config, Mp4Sample, Mp4Writer, TrackConfig};
use same_file::Handle;
use std::fs;
#[cfg(not(test))]
use std::fs::File as SegmentFile;
#[cfg(test)]
mod storage_tests;
use std::io;
use std::num::NonZeroU32;
use std::path::{Path, PathBuf};
#[cfg(test)]
use storage_tests::SegmentFile;
use studio_media::SAMPLE_RATE;
use studio_media::codec::{EncodedPacket, PacketSink, Track};

#[derive(Clone)]
pub struct RecordingConfig {
    pub width: u16,
    pub height: u16,
    pub sps: Vec<u8>,
    pub pps: Vec<u8>,
    pub segment_seconds: NonZeroU32,
}

impl RecordingConfig {
    pub const DEFAULT_SEGMENT_SECONDS: NonZeroU32 = NonZeroU32::new(300).unwrap();

    pub(crate) fn validate(&self) -> io::Result<()> {
        if self.width == 0
            || self.height == 0
            || !(4..=65535).contains(&self.sps.len())
            || self.sps[0] & 31 != 7
            || self.pps.is_empty()
            || self.pps.len() > 65535
            || self.pps[0] & 31 != 8
        {
            return Err(invalid("invalid AVC dimensions or parameter sets"));
        }
        Ok(())
    }

    fn tracks(self) -> io::Result<[TrackConfig; 2]> {
        self.validate()?;
        let mut video = TrackConfig::from(AvcConfig {
            width: self.width,
            height: self.height,
            seq_param_set: self.sps,
            pic_param_set: self.pps,
        });
        let mut audio = TrackConfig::from(AacConfig::default());
        video.timescale = SAMPLE_RATE;
        audio.timescale = SAMPLE_RATE;
        Ok([video, audio])
    }
}

fn invalid(message: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

pub(crate) fn contains_idr(mut payload: &[u8]) -> io::Result<bool> {
    let mut idr = false;
    while !payload.is_empty() {
        let (size, tail) = payload
            .split_first_chunk::<4>()
            .ok_or_else(|| invalid("missing NAL length"))?;
        let len = u32::from_be_bytes(*size) as usize;
        if len == 0 || len > tail.len() {
            return Err(invalid("invalid NAL length"));
        }
        idr |= tail[0] & 31 == 5;
        payload = &tail[len..];
    }
    Ok(idr)
}

fn mp4_error(error: mp4::Error) -> io::Error {
    match error {
        mp4::Error::IoError(cause) => cause,
        other => io::Error::other(other),
    }
}

// A successful sync only describes the open file. Its original pathname may
// have been removed or replaced while the encoder was still writing.
fn verify_media_file(path: &Path, expected: &Handle) -> io::Result<()> {
    if !path.symlink_metadata()?.is_file() || Handle::from_path(path)? != *expected {
        return Err(invalid("media path no longer identifies the open file"));
    }
    Ok(())
}

struct Mp4Publication<'a> {
    progress: &'a RecordingProgress,
    tracks: [u64; 2],
    leading: Option<u32>,
}

// Retain the directory handle through the last publication. Comparing only
// file names would allow a moved folder to split one take across two roots.
struct RecordingDirectory {
    path: PathBuf,
    original: Handle,
}

impl RecordingDirectory {
    fn create(path: &Path) -> io::Result<Self> {
        fs::create_dir(path)?;
        Ok(Self {
            path: path.to_owned(),
            original: Handle::from_path(path)?,
        })
    }

    fn verify(&self, progress: Option<&RecordingProgress>) -> io::Result<()> {
        self.check().inspect_err(|_| {
            if let Some(progress) = progress {
                progress.phase(Phase::Directory);
            }
        })
    }

    // Offline FLV shares the file and directory checks. Only MP4 publication
    // contributes to the recording segment count and its numbered diagnostics.
    fn publish(
        &self,
        file: fs::File,
        partial: &Path,
        destination: &Path,
        mp4: Option<Mp4Publication<'_>>,
    ) -> io::Result<()> {
        let progress = mp4.as_ref().map(|file| file.progress);
        let phase = |stage| {
            if let Some(progress) = progress {
                progress.phase(stage);
            }
        };
        self.verify(progress)?;
        phase(Phase::Verifying);
        let original = Handle::from_file(file)?;
        verify_media_file(partial, &original)?;
        phase(Phase::Publishing);
        fs::hard_link(partial, destination)?;
        phase(Phase::Confirming);
        verify_media_file(destination, &original)?;
        if let Some(file) = mp4 {
            file.progress.published(file.tracks, file.leading);
        }
        self.verify(progress)?;
        verify_media_file(partial, &original)?;
        fs::remove_file(partial)?;
        phase(Phase::Idle);
        Ok(())
    }

    fn check(&self) -> io::Result<()> {
        if !self.path.symlink_metadata()?.is_dir()
            || Handle::from_path(&self.path)? != self.original
        {
            return Err(invalid("recording directory changed"));
        }
        Ok(())
    }
}

struct Segment {
    writer: Mp4Writer<SegmentFile>,
    partial: PathBuf,
    destination: PathBuf,
    start: i64,
    samples: [u64; 2],
}

impl Segment {
    fn open(
        dir: &RecordingDirectory,
        number: u32,
        start: i64,
        tracks: &[TrackConfig; 2],
        progress: &RecordingProgress,
    ) -> io::Result<Self> {
        dir.verify(Some(progress))?;
        let destination = dir.path.join(format!("{number:05}.mp4"));
        let partial = dir.path.join(format!("{number:05}.partial.mp4"));
        let config = Mp4Config {
            major_brand: "isom".parse().unwrap(),
            minor_version: 512,
            compatible_brands: vec!["isom".parse().unwrap(), "avc1".parse().unwrap()],
            timescale: SAMPLE_RATE,
        };
        progress.phase(Phase::Creating);
        let file = SegmentFile::create_new(&partial)?;
        progress.phase(Phase::Writing);
        let mut writer = Mp4Writer::write_start(file, &config).map_err(mp4_error)?;
        for track in tracks {
            writer.add_track(track).map_err(mp4_error)?;
        }
        Ok(Self {
            writer,
            partial,
            destination,
            start,
            samples: [0; 2],
        })
    }

    fn write(&mut self, packet: &EncodedPacket) -> io::Result<()> {
        let index = packet.track as usize;
        let sample = Mp4Sample {
            start_time: self.samples[index],
            duration: packet.duration.get(),
            rendering_offset: 0,
            is_sync: packet.keyframe || packet.track == Track::Audio,
            bytes: packet.payload.clone(),
        };
        self.writer
            .write_sample(index as u32 + 1, &sample)
            .map_err(mp4_error)?;
        self.samples[index] += u64::from(sample.duration);
        Ok(())
    }

    fn finish(
        mut self,
        dir: &RecordingDirectory,
        progress: &RecordingProgress,
        priming: Option<u32>,
    ) -> io::Result<()> {
        let start = std::time::Instant::now();
        progress.phase(Phase::Finalizing);
        let [video, audio] = self.samples;
        if video == 0 || audio == 0 || (priming.is_none() && video.abs_diff(audio) > 2048) {
            return Err(invalid("missing or incomplete media track"));
        }
        self.writer.write_end().map_err(mp4_error)?;
        let mut file = self.writer.into_writer();
        if let Some(leading) = priming {
            edit::trim(&mut file, leading, video, audio)?;
        }
        progress.phase(Phase::Syncing);
        let ready = std::time::Instant::now();
        let before = progress.sync_sampler().map(|read| (read, read()));
        let syncing = if before.is_some() {
            std::time::Instant::now()
        } else {
            ready
        };
        file.sync_all()?;
        let synced = std::time::Instant::now();
        let delta = before.map(|(read, counters)| counters.until(read()));
        let publishing = if delta.is_some() {
            std::time::Instant::now()
        } else {
            synced
        };
        let probe = delta.map(|delta| FileSyncProbe {
            window: publishing - ready,
            delta,
        });
        #[cfg(test)]
        let file = file.into_file();
        dir.publish(
            file,
            &self.partial,
            &self.destination,
            Some(Mp4Publication {
                progress,
                tracks: [video, if priming.is_some() { video } else { audio }],
                leading: priming,
            }),
        )?;
        progress.finalized(ready - start, syncing..synced, publishing.elapsed(), probe);
        Ok(())
    }
}

// Keep two full AAC-LC packets before the packet spanning the cut.
// Replaying these bytes initializes the next decoder without re-encoding.
const PREROLL: usize = 3;

fn presentation(packet: &EncodedPacket, priming: Option<u32>) -> i64 {
    match (packet.track, priming) {
        (Track::Audio, Some(delay)) => (packet.pts.ticks - i64::from(delay)).max(0),
        _ => packet.pts.ticks,
    }
}

pub struct Recording {
    dir: RecordingDirectory,
    tracks: [TrackConfig; 2],
    interval: i64,
    priming: Option<u32>,
    segment_leading: Option<u32>,
    history: std::collections::VecDeque<EncodedPacket>,
    current: Option<Segment>,
    progress: RecordingProgress,
    expected: [i64; 2],
    streams: [Option<(u32, u32)>; 2],
    last_pts: Option<i64>,
    failed: bool,
}

impl Recording {
    /// Reserve a fresh directory. A failed or dropped job leaves its partial
    /// file for diagnosis and never reopens an already completed segment.
    pub fn create(dir: &Path, config: RecordingConfig) -> io::Result<Self> {
        Self::start(dir, config, RecordingProgress::new(dir), None)
    }

    fn start(
        dir: &Path,
        config: RecordingConfig,
        progress: RecordingProgress,
        priming: Option<u32>,
    ) -> io::Result<Self> {
        let interval = i64::from(config.segment_seconds.get()) * i64::from(SAMPLE_RATE);
        let tracks = config.tracks()?;
        Ok(Self {
            dir: RecordingDirectory::create(dir)
                .map_err(|cause| progress.storage_failure(cause))?,
            tracks,
            interval,
            priming,
            segment_leading: priming,
            history: Default::default(),
            current: None,
            progress,
            expected: [0; 2],
            streams: [None; 2],
            last_pts: None,
            failed: false,
        })
    }

    pub fn completed_segments(&self) -> u32 {
        self.progress.completed_segments()
    }

    fn finish_directory(mut self) -> io::Result<RecordingDirectory> {
        if self.failed {
            return Err(self.progress.failure(invalid("recording already failed")));
        }
        self.commit()
            .map_err(|cause| self.progress.storage_failure(cause))?;
        self.progress.finished();
        Ok(self.dir)
    }

    fn commit(&mut self) -> io::Result<()> {
        let segment = self
            .current
            .take()
            .ok_or_else(|| invalid("no recording data"))?;
        segment.finish(&self.dir, &self.progress, self.segment_leading)
    }

    fn write_packet(&mut self, packet: &EncodedPacket, allow_cut: bool) -> io::Result<()> {
        if self.failed {
            return Err(self.progress.failure(invalid("recording already failed")));
        }
        self.append(packet, allow_cut).map_err(|cause| {
            self.failed = true;
            self.progress.storage_failure(cause)
        })
    }

    fn append(&mut self, packet: &EncodedPacket, allow_cut: bool) -> io::Result<()> {
        let pts = packet.pts.ticks;
        let time = presentation(packet, self.priming);
        let index = match packet.track {
            Track::Video => 0,
            Track::Audio => 1,
        };
        let identity = (packet.stream_id, packet.config_version);
        if self.streams[index].is_some_and(|id| id != identity) {
            return Err(invalid("stream or codec changed"));
        }
        if packet.pts.ticks_per_second.get() != SAMPLE_RATE
            || packet.dts_ticks != pts
            || pts != self.expected[index]
            || self
                .last_pts
                .is_some_and(|last| time < last || (time == last && packet.track == Track::Video))
            || packet.duration.get() > SAMPLE_RATE
            || packet.payload.is_empty()
        {
            return Err(invalid("invalid packet or discontinuous timeline"));
        }
        let idr = packet.track == Track::Video && contains_idr(&packet.payload)?;
        if packet.track == Track::Video && idr != packet.keyframe {
            return Err(invalid("AVC keyframe flag does not match IDR"));
        }
        if idr
            && allow_cut
            && self
                .current
                .as_ref()
                .is_some_and(|s| pts - s.start >= self.interval)
        {
            let next_leading = if let Some(delay) = self.priming {
                // The previous segment includes all packets that start
                // before the IDR, even the one straddling its timestamp.
                let end = self.expected[1] - i64::from(delay);
                let overlap = end - pts;
                if self.history.len() != PREROLL || !(0..1024).contains(&overlap) {
                    return Err(invalid("incomplete AAC history at segment boundary"));
                }
                Some(PREROLL as u32 * 1024 - overlap as u32)
            } else {
                None
            };
            self.commit()?;
            self.segment_leading = next_leading;
        }
        if self.current.is_none() {
            if !idr {
                return Err(invalid("segment must start with an IDR"));
            }
            let mut segment = Segment::open(
                &self.dir,
                self.completed_segments() + 1,
                pts,
                &self.tracks,
                &self.progress,
            )?;
            // Local audio sample zero is the start of the retained history.
            // Do not advance the encoder timeline for these repeated packets.
            for previous in &self.history {
                segment.write(previous)?;
            }
            self.current = Some(segment);
        }
        self.current.as_mut().unwrap().write(packet)?;
        if packet.track == Track::Audio && self.priming.is_some() {
            if self.history.len() == PREROLL {
                self.history.pop_front();
            }
            self.history.push_back(packet.clone());
        }
        self.expected[index] = pts
            .checked_add(i64::from(packet.duration.get()))
            .ok_or_else(|| invalid("timestamp overflow"))?;
        self.streams[index] = Some(identity);
        self.last_pts = Some(time);
        Ok(())
    }
}

impl PacketSink for Recording {
    type Error = io::Error;

    fn write(&mut self, packet: &EncodedPacket) -> io::Result<()> {
        self.write_packet(packet, true)
    }

    fn finish(self) -> io::Result<()> {
        self.finish_directory().map(drop)
    }
}
