//! Publication history survives the encoder worker. A directory listing
//! cannot tell which numbered files this particular session published.
use std::{
    fmt, io,
    num::NonZeroU32,
    ops::Range,
    path::{Path, PathBuf},
    sync::{
        Arc, Mutex, MutexGuard, OnceLock,
        atomic::{AtomicU32, AtomicU64, Ordering},
    },
    time::{Duration, Instant},
};

#[derive(Clone, Copy, Debug, Default)]
pub(super) enum Phase {
    #[default]
    Idle,
    Preflight,
    Directory,
    Creating,
    Writing,
    Finalizing,
    Syncing,
    Verifying,
    Publishing,
    Confirming,
    Cleanup,
}

#[derive(Debug)]
struct Snapshot {
    directory: PathBuf,
    completed: u32,
    phase: Phase,
}

/// Wall time for one fully finalized segment. Publication includes path
/// checks, linking the completed MP4 and removing its partial name.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct SegmentTiming {
    pub segment: u32,
    /// Includes the optional AAC edit list.
    pub trailer: Duration,
    pub sync: Duration,
    pub publication: Duration,
}

impl SegmentTiming {
    pub fn total(self) -> Duration {
        self.trailer + self.sync + self.publication
    }
}

/// Intersection of a 48 kHz interval with published MP4 audio. The first
/// offset is inclusive in the first file, the last exclusive in the last file.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct PublishedAudioSpan {
    pub first: NonZeroU32,
    pub start: u64,
    pub last: NonZeroU32,
    pub end: u64,
    pub frames: u64,
}

// Enough for eight hours of one-second segments plus the Linux lead-in.
// Longer CLI recordings can keep publishing without growing this index.
const MAX_AUDIO_SEGMENTS: usize = 32_768;

#[derive(Default)]
struct Publication {
    phase: Phase,
    audio_ends: Vec<u64>,
    first_cut_audio_edit: Option<Range<u64>>,
    last_audio_edit: Option<Range<u64>>,
}

/// Cumulative counters of the thread performing file synchronization.
/// Either counter may be unavailable independently.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct ThreadCounters {
    pub cpu: Option<Duration>,
    pub runnable_wait: Option<Duration>,
}

/// The sampling window encloses sync_all and both counter reads.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct FileSyncProbe {
    pub window: Duration,
    pub delta: ThreadCounters,
}

impl ThreadCounters {
    pub(super) fn until(self, end: Self) -> Self {
        let difference = |a: Option<Duration>, b: Option<Duration>| b?.checked_sub(a?);
        Self {
            cpu: difference(self.cpu, end.cpu),
            runnable_wait: difference(self.runnable_wait, end.runnable_wait),
        }
    }
}

/// File synchronization for completed MP4s within one encoder phase.
/// Equal peak durations retain the first segment in publication order.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct FileSyncTiming {
    pub count: u32,
    pub total: Duration,
    pub peak: Duration,
    pub segment: u32,
    pub probe: Option<FileSyncProbe>,
}

/// A completed file sync that was in progress when a queue retry timed out.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct SyncAtTimeout {
    pub segment: u32,
    pub elapsed: Duration,
    pub total: Duration,
    pub retry_overlap: Duration,
}

#[derive(Default)]
struct Finalizations {
    timeout: Option<Range<Instant>>,
    last_sync: Option<(u32, Range<Instant>)>,
    slowest: Option<SegmentTiming>,
    draining: bool,
    syncs: [Option<FileSyncTiming>; 2],
}

impl Finalizations {
    fn observe(&mut self, timing: SegmentTiming, probe: Option<FileSyncProbe>) {
        if self.slowest.is_none_or(|old| timing.total() > old.total()) {
            self.slowest = Some(timing);
        }
        let phase = self.syncs[usize::from(self.draining)].get_or_insert(FileSyncTiming {
            count: 0,
            total: Duration::ZERO,
            peak: timing.sync,
            segment: timing.segment,
            probe,
        });
        phase.count += 1;
        phase.total += timing.sync;
        if timing.sync > phase.peak {
            phase.peak = timing.sync;
            phase.segment = timing.segment;
            phase.probe = probe;
        }
    }
}

struct Shared {
    directory: PathBuf,
    completed: AtomicU32,
    video_ticks: AtomicU64,
    publication: Mutex<Publication>,
    finalizations: Mutex<Finalizations>,
    sync_sampler: OnceLock<fn() -> ThreadCounters>,
    finished: OnceLock<Instant>,
}

/// A bounded record of the contiguous MP4 files this recording published.
/// Only opening, finishing and publishing a segment require synchronization.
#[derive(Clone)]
pub struct RecordingProgress(Arc<Shared>);

impl RecordingProgress {
    /// Encoders may already have accepted frames when the final destination
    /// check rejects a take. No recording directory has been opened yet.
    pub fn preflight_failed(error: &io::Error) -> bool {
        StorageShortfall::from_error(error).is_some()
            || error
                .get_ref()
                .and_then(|cause| cause.downcast_ref::<Failure>())
                .is_some_and(|failure| matches!(failure.snapshot.phase, Phase::Preflight))
    }

    pub(super) fn preflight_failure(&self, cause: io::Error) -> io::Error {
        self.phase(Phase::Preflight);
        self.storage_failure(cause)
    }

    pub(super) fn new(directory: &Path) -> Self {
        Self(Arc::new(Shared {
            directory: directory.to_owned(),
            completed: AtomicU32::new(0),
            video_ticks: AtomicU64::new(0),
            publication: Mutex::default(),
            finalizations: Mutex::default(),
            sync_sampler: OnceLock::new(),
            finished: OnceLock::new(),
        }))
    }

    /// A changed directory or a disconnected drive makes the original
    /// location unreliable even when earlier files were published.
    pub fn directory_unverified(error: &io::Error) -> bool {
        error
            .get_ref()
            .and_then(|cause| cause.downcast_ref::<Failure>())
            .is_some_and(|failure| {
                matches!(failure.snapshot.phase, Phase::Directory)
                    || failure.issue == Some(StorageIssue::Disconnected)
            })
    }

    fn publication(&self) -> MutexGuard<'_, Publication> {
        self.0.publication.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// Read the published prefix without waiting for the writer or touching disk.
    pub fn completed_segments(&self) -> u32 {
        self.0.completed.load(Ordering::Acquire)
    }

    /// Exact end of the published video on the 48 kHz presentation timeline.
    /// This remains available when a file lies beyond the audio location index.
    pub fn published_video_ticks(&self) -> u64 {
        self.0.video_ticks.load(Ordering::Acquire)
    }

    /// Combined video track duration of confirmed MP4s, including any black
    /// lead-in. Excludes open segments, audio padding and diagnostic FLV.
    /// Read after the worker joins for a final value paired with the count.
    pub fn published_video_duration(&self) -> Duration {
        let ticks = self.published_video_ticks();
        let rate = u64::from(studio_media::SAMPLE_RATE);
        Duration::from_secs(ticks / rate)
            + Duration::from_nanos((ticks % rate) * 1_000_000_000 / rate)
    }

    /// Exact combined duration of the confirmed audio tracks at 48 kHz,
    /// including any presented part of a packet beyond the video end.
    /// Read after join. An empty or incomplete index cannot establish it.
    pub fn published_audio_ticks(&self) -> Option<u64> {
        let publication = self.publication();
        if publication.audio_ends.len() != self.completed_segments() as usize {
            return None;
        }
        publication.audio_ends.last().copied()
    }

    /// Half-open range of stereo frames to keep in a full decode of
    /// 00002.mp4 with edits disabled. Later cuts leave this window intact.
    pub fn first_cut_audio_edit(&self) -> Option<Range<u64>> {
        self.publication().first_cut_audio_edit.clone()
    }

    /// Half-open 48 kHz stereo frame range in the last confirmed MP4 after
    /// decoding its full AAC track with edit lists disabled. Only available
    /// for an edited recording and the exact publication count requested.
    pub fn last_audio_edit(&self, segments: u32) -> Option<Range<u64>> {
        let publication = self.publication();
        if self.completed_segments() != segments {
            return None;
        }
        publication.last_audio_edit.clone()
    }

    /// Locate a half-open range on the concatenated, presented audio tracks.
    /// AAC packets can cross a video cut. Exclude audio beyond the last
    /// confirmed video frame, and never extrapolate past the index limit.
    pub fn published_audio_span(&self, range: Range<u64>) -> Option<PublishedAudioSpan> {
        let publication = self.publication();
        let ends = &publication.audio_ends;
        let limit = self.published_video_ticks();
        let end = range.end.min(limit);
        if range.start >= end || end > *ends.last()? {
            return None;
        }
        let first = ends.partition_point(|&cut| cut <= range.start);
        let last = ends.partition_point(|&cut| cut < end);
        let base = |i: usize| if i == 0 { 0 } else { ends[i - 1] };
        Some(PublishedAudioSpan {
            first: NonZeroU32::new(first as u32 + 1)?,
            start: range.start - base(first),
            last: NonZeroU32::new(last as u32 + 1)?,
            end: end - base(last),
            frames: end - range.start,
        })
    }

    /// Time from a caller's request to the final MP4 publication, including
    /// partial-name cleanup. A rotation alone never closes the recording.
    /// Ignore requests made after completion, even if the UI has not polled.
    pub fn time_to_finish(&self, requested: Instant) -> Option<Duration> {
        self.0.finished.get()?.checked_duration_since(requested)
    }

    pub(super) fn finished(&self) {
        self.0.finished.get_or_init(Instant::now);
    }

    /// Read after the worker joins. Failed finalization or cleanup does
    /// not replace a completed measurement or change the publication count.
    pub fn slowest_finalization(&self) -> Option<SegmentTiming> {
        self.finalizations().slowest
    }

    fn finalizations(&self) -> std::sync::MutexGuard<'_, Finalizations> {
        self.0
            .finalizations
            .lock()
            .unwrap_or_else(|e| e.into_inner())
    }

    pub(super) fn begin_encoder_drain(&self) {
        self.finalizations().draining = true;
    }

    /// Encoding and drain, in that order. Only writers marking the start
    /// of the drain separate the two phases. Empty phases have no timing.
    pub fn file_sync_timings(&self) -> [Option<FileSyncTiming>; 2] {
        self.finalizations().syncs
    }

    /// Register once before recording. Sample only on the writer thread.
    pub fn enable_sync_sampling(&self, sample: fn() -> ThreadCounters) {
        self.0.sync_sampler.get_or_init(|| sample);
    }

    pub(super) fn sync_sampler(&self) -> Option<fn() -> ThreadCounters> {
        self.0.sync_sampler.get().copied()
    }

    /// Capture the original producer timestamps before the worker drains.
    /// A timeout is terminal for this attempt, so only the first one applies.
    pub fn record_queue_timeout(&self, at: Instant, waited: Duration) {
        if let Some(start) = at.checked_sub(waited) {
            self.finalizations().timeout.get_or_insert(start..at);
        }
    }

    /// Read after joining the worker. Failed syncs and subsequent drain
    /// segments cannot establish an overlap with the rejected submission.
    pub fn sync_at_queue_timeout(&self) -> Option<SyncAtTimeout> {
        let state = self.finalizations();
        let retry = state.timeout.as_ref()?;
        let (segment, sync) = state.last_sync.as_ref()?;
        sync.contains(&retry.end).then(|| SyncAtTimeout {
            segment: *segment,
            elapsed: retry.end - sync.start,
            total: sync.end - sync.start,
            retry_overlap: retry.end - retry.start.max(sync.start),
        })
    }

    pub(super) fn finalized(
        &self,
        trailer: Duration,
        sync: Range<Instant>,
        publication: Duration,
        probe: Option<FileSyncProbe>,
    ) {
        let timing = SegmentTiming {
            segment: self.completed_segments(),
            trailer,
            sync: sync.end - sync.start,
            publication,
        };
        let mut state = self.finalizations();
        // The producer can report the timeout before or after this file
        // completes. Retain the last sync starting at or before that instant.
        if state
            .timeout
            .as_ref()
            .is_none_or(|retry| sync.start <= retry.end)
        {
            state.last_sync = Some((timing.segment, sync));
        }
        state.observe(timing, probe);
    }

    pub(super) fn phase(&self, phase: Phase) {
        self.publication().phase = phase;
    }

    pub(super) fn published(&self, [video_ticks, audio_ticks]: [u64; 2], leading: Option<u32>) {
        // Keep the error snapshot consistent across the publication boundary.
        let mut publication = self.publication();
        publication.phase = Phase::Cleanup;
        // The writer validated this exact window before linking the file.
        // A failed later publication must not replace it.
        publication.last_audio_edit = leading.map(|frames| {
            let start = u64::from(frames);
            start..start + audio_ticks
        });
        if publication.audio_ends.len() == 1 {
            publication.first_cut_audio_edit = publication.last_audio_edit.clone();
        }
        let ends = &mut publication.audio_ends;
        if ends.len() < MAX_AUDIO_SEGMENTS {
            ends.push(ends.last().copied().unwrap_or(0) + audio_ticks);
        }
        // One writer, with a checked contiguous i64 timeline. Accumulate
        // original track ticks so fractional frames never lose time at cuts.
        self.0.video_ticks.fetch_add(video_ticks, Ordering::Release);
        self.0.completed.fetch_add(1, Ordering::Release);
    }

    /// Keep both independent errors but never retry capture after an output
    /// failure. Preserve the sink's original snapshot and storage advice.
    pub fn worker_failure(input: &io::Error, mut worker: io::Error) -> io::Error {
        let prefix = format!("{input}\nEncoder worker failed: ");
        if let Some(failure) = worker.get_mut().and_then(|e| e.downcast_mut::<Failure>()) {
            // Preserve typed storage data, including the actual capacity.
            failure.prefix.insert_str(0, &prefix);
            worker
        } else {
            io::Error::new(worker.kind(), format!("{prefix}{worker}"))
        }
    }

    /// Attach the final state after joining a failed worker. Sink errors
    /// already carry a snapshot taken at the failed operation.
    pub fn failure(&self, cause: io::Error) -> io::Error {
        let issue = StorageIssue::from_error(&cause);
        self.snapshot(cause, issue)
    }

    /// Only use at a destination operation. An input can fail with the same
    /// error kind while the MP4 writer is active or before it even opens.
    pub fn storage_failure(&self, cause: io::Error) -> io::Error {
        let issue = StorageIssue::for_destination(cause.kind());
        self.snapshot(cause, issue)
    }

    fn snapshot(&self, cause: io::Error, issue: Option<StorageIssue>) -> io::Error {
        if cause.get_ref().is_some_and(|e| e.is::<Failure>()) {
            return cause;
        }
        let publication = self.publication();
        io::Error::new(
            cause.kind(),
            Failure {
                prefix: String::new(),
                cause,
                issue,
                snapshot: Snapshot {
                    directory: self.0.directory.clone(),
                    completed: self.completed_segments(),
                    phase: publication.phase,
                },
            },
        )
    }
}

#[derive(Debug)]
struct Failure {
    prefix: String,
    cause: io::Error,
    issue: Option<StorageIssue>,
    snapshot: Snapshot,
}

/// Recoverable destination failures, independent of the OS error text.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum StorageIssue {
    Space,
    Quota,
    FileSize,
    Permission,
    ReadOnly,
    Disconnected,
}

impl StorageIssue {
    fn for_destination(kind: io::ErrorKind) -> Option<Self> {
        use io::ErrorKind::*;
        match kind {
            StorageFull => Some(Self::Space),
            QuotaExceeded => Some(Self::Quota),
            FileTooLarge => Some(Self::FileSize),
            PermissionDenied => Some(Self::Permission),
            ReadOnlyFilesystem => Some(Self::ReadOnly),
            NotConnected => Some(Self::Disconnected),
            _ => None,
        }
    }

    pub fn from_error(error: &io::Error) -> Option<Self> {
        let cause = error.get_ref()?;
        if let Some(failure) = cause.downcast_ref::<Failure>() {
            return failure.issue;
        }
        cause.is::<StorageShortfall>().then_some(Self::Space)
    }
}

/// Exact capacity observed when the destination failed the preflight estimate.
/// No files have been opened for this take. Other disk failures (including
/// ENOSPC during publication) do not supply a reusable capacity reading.
#[derive(Clone, Debug)]
#[non_exhaustive]
pub struct StorageShortfall {
    pub parent: PathBuf,
    pub required: u64,
    pub available: u64,
}

impl StorageShortfall {
    /// Native setup can fail before or after the progress handle is attached.
    pub fn from_error(error: &io::Error) -> Option<&Self> {
        let cause = error.get_ref()?;
        if let Some(failure) = cause.downcast_ref::<Failure>() {
            if failure.snapshot.completed != 0
                || !matches!(failure.snapshot.phase, Phase::Idle | Phase::Preflight)
            {
                return None;
            }
            return failure.cause.get_ref()?.downcast_ref();
        }
        cause.downcast_ref()
    }
}

impl std::error::Error for StorageShortfall {}

impl fmt::Display for StorageShortfall {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(
            f,
            "{}: estimated {} bytes, only {} available",
            self.parent.display(),
            self.required,
            self.available
        )
    }
}

impl std::error::Error for Failure {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        // Combined failures must never arm a retry for one of their causes.
        if !self.prefix.is_empty() {
            return None;
        }
        Some(&self.cause)
    }
}

impl fmt::Display for Failure {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let Snapshot {
            directory,
            completed,
            phase,
        } = &self.snapshot;
        writeln!(f, "{}{}", self.prefix, self.cause)?;
        writeln!(f, "Recording directory: {}", directory.display())?;
        match completed {
            0 if matches!(phase, Phase::Confirming) => write!(f, "No MP4 confirmed.")?,
            0 => write!(f, "No MP4 published.")?,
            1 => write!(f, "Published MP4: 00001.mp4")?,
            count => write!(f, "Published MP4 files: 00001.mp4 through {count:05}.mp4")?,
        }
        let next = completed + 1;
        match phase {
            Phase::Idle | Phase::Preflight => Ok(()),
            Phase::Directory => write!(
                f,
                "\nCould not verify the recording directory. Check the original drive or moved folder for earlier files. Do not use a replacement folder with the same name."
            ),
            Phase::Creating => write!(
                f,
                "\nCould not create segment {next} at {next:05}.partial.mp4"
            ),
            Phase::Cleanup => write!(
                f,
                "\nCould not remove {completed:05}.partial.mp4 after publication."
            ),
            Phase::Verifying => write!(
                f,
                "\nCould not verify {next:05}.partial.mp4 after syncing. Check whether the file or folder moved. Do not rename a replacement file."
            ),
            Phase::Confirming => write!(
                f,
                "\nCould not confirm that {next:05}.mp4 is the file just recorded. Check both names before using either file."
            ),
            Phase::Publishing => write!(
                f,
                "\nMP4 segment {next} failed while publishing {next:05}.mp4. {next:05}.partial.mp4 was finalized and synced. Verify it before copying to a new filename."
            ),
            Phase::Writing | Phase::Finalizing | Phase::Syncing => {
                let step = match phase {
                    Phase::Writing => "writing",
                    Phase::Finalizing => "finalizing",
                    _ => "syncing",
                };
                write!(
                    f,
                    "\nMP4 segment {next} incomplete while {step} {next:05}.mp4. {next:05}.partial.mp4 may be unplayable."
                )
            }
        }?;
        let Some(issue) = self.issue else {
            return Ok(());
        };
        let advice = match issue {
            StorageIssue::Space => {
                "Free space or choose a drive with more available storage before retrying."
            }
            StorageIssue::Quota => {
                "Free space within your storage quota or choose a different drive."
            }
            StorageIssue::FileSize => {
                "Choose a drive that supports larger files or shorten the split interval."
            }
            StorageIssue::Permission => {
                "Check access to the recording folder or choose a writable folder."
            }
            StorageIssue::ReadOnly => "The recording drive is read-only. Choose a writable drive.",
            StorageIssue::Disconnected => "Reconnect the recording drive or choose another folder.",
        };
        write!(f, "\n{advice}")
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_live_writer_cannot_reuse_a_preflight_capacity_reading() {
        let fail = || {
            io::Error::new(
                io::ErrorKind::StorageFull,
                StorageShortfall {
                    parent: PathBuf::from("demo"),
                    required: 4096,
                    available: 1,
                },
            )
        };
        let progress = RecordingProgress::new(Path::new("demo/take"));
        assert!(StorageShortfall::from_error(&progress.failure(fail())).is_some());
        progress.phase(Phase::Writing);
        assert!(StorageShortfall::from_error(&progress.failure(fail())).is_none());
        progress.published([48_000; 2], None);
        progress.phase(Phase::Idle);
        assert!(StorageShortfall::from_error(&progress.failure(fail())).is_none());
    }

    #[test]
    fn timeout_matches_the_actual_sync_even_when_a_later_segment_is_slower() {
        let start = Instant::now();
        let ms = Duration::from_millis;
        for mark_first in [true, false] {
            for (at, overlap) in [
                (9, None),
                (10, Some(0)),
                (12, Some(2)),
                (19, Some(5)),
                (20, None),
            ] {
                let progress = RecordingProgress::new(Path::new("take"));
                let mark = || progress.record_queue_timeout(start + ms(at), ms(5));
                if mark_first {
                    mark();
                }
                assert_eq!(progress.sync_at_queue_timeout(), None);
                progress.published([48_000; 2], None);
                progress.finalized(ms(3), start + ms(10)..start + ms(20), ms(1), None);
                if !mark_first {
                    mark();
                }
                progress.begin_encoder_drain();
                progress.published([48_000; 2], None);
                progress.finalized(ms(2), start + ms(30)..start + ms(100), ms(2), None);
                progress.record_queue_timeout(start + ms(50), ms(8));
                assert_eq!(
                    progress.sync_at_queue_timeout(),
                    overlap.map(|n| SyncAtTimeout {
                        segment: 1,
                        elapsed: ms(at - 10),
                        total: ms(10),
                        retry_overlap: ms(n),
                    })
                );
            }
        }
    }

    #[test]
    fn slowest_finalization_keeps_one_complete_segment_and_first_tie() {
        let progress = RecordingProgress::new(Path::new("demo"));
        assert_eq!(progress.slowest_finalization(), None);
        let ms = Duration::from_millis;
        for (trailer, sync, publication) in [(9, 1, 1), (2, 8, 3), (1, 1, 10), (3, 1, 9)] {
            progress.published([48_000; 2], None);
            let start = Instant::now();
            progress.finalized(ms(trailer), start..start + ms(sync), ms(publication), None);
        }
        let peak = progress.slowest_finalization().unwrap();
        assert_eq!(peak.segment, 2);
        assert_eq!(peak.total(), ms(13));
        assert_eq!(
            (peak.trailer, peak.sync, peak.publication),
            (ms(2), ms(8), ms(3))
        );
        assert_eq!(progress.completed_segments(), 4);
    }

    #[test]
    fn file_sync_separates_encoding_and_drain_from_total_finalization() {
        let progress = RecordingProgress::new(Path::new("demo"));
        assert_eq!(progress.file_sync_timings(), [None, None]);
        let ms = Duration::from_millis;
        for (segment, trailer, sync) in [(1, 500, 1), (2, 0, 9), (3, 0, 9), (4, 0, 0), (5, 0, 207)]
        {
            if segment >= 4 {
                progress.begin_encoder_drain();
            }
            progress.published([48_000; 2], None);
            let start = Instant::now();
            progress.finalized(
                ms(trailer),
                start..start + ms(sync),
                ms(1),
                Some(FileSyncProbe {
                    window: ms(sync + segment),
                    delta: ThreadCounters::default(),
                }),
            );
            if segment == 4 {
                let drain = progress.file_sync_timings()[1].unwrap();
                assert_eq!((drain.count, drain.peak, drain.segment), (1, ms(0), 4));
            }
        }
        let [Some(active), Some(drain)] = progress.file_sync_timings() else {
            panic!("missing phase");
        };
        assert_eq!(
            (active.count, active.total, active.peak, active.segment),
            (3, ms(19), ms(9), 2)
        );
        assert_eq!(
            (drain.count, drain.total, drain.peak, drain.segment),
            (2, ms(207), ms(207), 5)
        );
        assert_eq!(active.probe.unwrap().window, ms(11));
        assert_eq!(drain.probe.unwrap().window, ms(212));
        assert_eq!(progress.slowest_finalization().unwrap().segment, 1);
    }

    #[test]
    fn sync_counters_keep_zero_separate_from_missing_or_reset() {
        let a = ThreadCounters {
            cpu: Some(Duration::from_secs(2)),
            runnable_wait: Some(Duration::ZERO),
        };
        let b = ThreadCounters {
            cpu: Some(Duration::ZERO),
            runnable_wait: Some(Duration::ZERO),
        };
        assert_eq!(
            a.until(b),
            ThreadCounters {
                cpu: None,
                runnable_wait: Some(Duration::ZERO)
            }
        );
        assert_eq!(b.until(a), a);
        assert_eq!(
            a.until(ThreadCounters::default()),
            ThreadCounters::default()
        );
        assert_eq!(
            ThreadCounters::default().until(b),
            ThreadCounters::default()
        );
    }

    #[test]
    fn simultaneous_errors_keep_one_original_publication_snapshot() {
        let progress = RecordingProgress::new(Path::new("demo"));
        progress.published([48_000; 2], None);
        for phase in [Phase::Directory, Phase::Syncing] {
            progress.phase(phase);
            let worker =
                progress.storage_failure(io::Error::new(io::ErrorKind::StorageFull, "disk full"));
            progress.phase(Phase::Idle);
            let both = progress.failure(RecordingProgress::worker_failure(
                &io::Error::other("source stopped"),
                worker,
            ));
            assert_eq!(both.kind(), io::ErrorKind::StorageFull);
            assert_eq!(StorageIssue::from_error(&both), Some(StorageIssue::Space));
            assert_eq!(
                RecordingProgress::directory_unverified(&both),
                matches!(phase, Phase::Directory)
            );
            let text = both.to_string();
            assert!(text.starts_with("source stopped\nEncoder worker failed: disk full"));
            assert_eq!(text.matches("Recording directory: demo").count(), 1);
            assert_eq!(text.matches("Published MP4: 00001.mp4").count(), 1);
            assert_eq!(text.matches("Free space").count(), 1);
            assert_eq!(
                text.contains("00002.partial.mp4"),
                matches!(phase, Phase::Syncing)
            );
        }
    }

    #[test]
    fn live_reader_only_sees_publications_even_while_the_writer_holds_the_phase_lock() {
        let progress = RecordingProgress::new(Path::new("demo"));
        let reader = progress.clone();
        for phase in [
            Phase::Writing,
            Phase::Finalizing,
            Phase::Syncing,
            Phase::Publishing,
        ] {
            progress.phase(phase);
            assert_eq!(reader.completed_segments(), 0);
            assert_eq!(reader.published_video_duration(), Duration::ZERO);
        }
        progress.published([48_000; 2], None);
        let (send, receive) = std::sync::mpsc::channel();
        let guard = progress.publication();
        let worker = std::thread::spawn(move || {
            send.send((
                reader.completed_segments(),
                reader.published_video_duration(),
            ))
        });
        let count = receive.recv_timeout(std::time::Duration::from_secs(2));
        drop(guard);
        worker.join().unwrap().unwrap();
        assert_eq!(count, Ok((1, Duration::from_secs(1))));
    }

    #[test]
    fn first_cut_audio_edit_stays_with_the_second_confirmed_file() {
        let progress = RecordingProgress::new(Path::new("demo"));
        progress.published([48_000; 2], Some(0));
        progress.phase(Phase::Publishing);
        assert_eq!(progress.first_cut_audio_edit(), None);
        progress.published([48_000; 2], Some(2944));
        assert_eq!(progress.first_cut_audio_edit(), Some(2944..50_944));
        progress.published([6400; 2], Some(2816));
        assert_eq!(progress.first_cut_audio_edit(), Some(2944..50_944));
        assert_eq!(progress.last_audio_edit(3), Some(2816..9216));

        let plain = RecordingProgress::new(Path::new("plain"));
        plain.published([48_000, 48_128], None);
        plain.published([48_000, 48_128], None);
        assert_eq!(plain.first_cut_audio_edit(), None);
    }

    #[test]
    fn last_audio_edit_requires_the_exact_publication_count() {
        let progress = RecordingProgress::new(Path::new("demo"));
        assert_eq!(progress.last_audio_edit(0), None);
        progress.published([14_401_600; 2], Some(0));
        assert_eq!(progress.last_audio_edit(1), Some(0..14_401_600));
        progress.published([14_400_000; 2], Some(2112));
        progress.phase(Phase::Publishing);
        assert_eq!(progress.last_audio_edit(1), None);
        assert_eq!(progress.last_audio_edit(2), Some(2112..14_402_112));
        assert_eq!(progress.last_audio_edit(3), None);
        let plain = RecordingProgress::new(Path::new("plain"));
        plain.published([48_000, 48_128], None);
        assert_eq!(plain.last_audio_edit(1), None);
    }

    #[test]
    fn audio_spans_follow_packet_ownership_and_never_point_to_a_partial_file() {
        let progress = RecordingProgress::new(Path::new("demo"));
        assert_eq!(progress.published_audio_ticks(), None);
        assert_eq!(progress.published_audio_span(0..1), None);
        progress.published([48_000, 47 * 1024], None);
        progress.phase(Phase::Writing);
        assert_eq!(progress.published_audio_ticks(), Some(48_128));
        assert_eq!(progress.published_audio_span(48_000..48_128), None);
        let partial = progress.published_audio_span(47_999..48_129).unwrap();
        assert_eq!(
            (partial.start, partial.end, partial.frames),
            (47_999, 48_000, 1)
        );
        progress.published([49_600, 49 * 1024], None);
        assert_eq!(progress.published_audio_ticks(), Some(96 * 1024));
        let gap = progress.published_audio_span(48_127..48_129).unwrap();
        assert_eq!((gap.first.get(), gap.last.get()), (1, 2));
        assert_eq!((gap.start, gap.end, gap.frames), (48_127, 1, 2));
        let left = progress.published_audio_span(0..48_128).unwrap();
        assert_eq!((left.last.get(), left.end), (1, 48_128));
        let right = progress.published_audio_span(48_128..u64::MAX).unwrap();
        assert_eq!((right.first.get(), right.start, right.end), (2, 0, 49_472));
        assert_eq!(progress.published_audio_span(48_128..48_128), None);
    }

    #[test]
    fn bounded_index_never_truncates_a_span_into_a_false_match() {
        let progress = RecordingProgress::new(Path::new("demo"));
        for _ in 0..=MAX_AUDIO_SEGMENTS {
            progress.published([48_000; 2], None);
        }
        let end = MAX_AUDIO_SEGMENTS as u64 * 48_000;
        assert_eq!(
            progress.completed_segments() as usize,
            MAX_AUDIO_SEGMENTS + 1
        );
        assert_eq!(progress.publication().audio_ends.len(), MAX_AUDIO_SEGMENTS);
        assert_eq!(progress.published_audio_ticks(), None);
        assert!(progress.published_audio_span(0..end).is_some());
        assert_eq!(progress.published_audio_span(0..end + 1), None);
        assert_eq!(progress.published_video_ticks(), end + 48_000);
    }

    #[test]
    fn duration_rounds_only_after_adding_the_confirmed_video_tracks() {
        let progress = RecordingProgress::new(Path::new("demo"));
        progress.published([48_800; 2], None);
        assert_eq!(
            progress.published_video_duration(),
            Duration::from_nanos(1_016_666_666)
        );
        progress.published([47_200; 2], None);
        assert_eq!(progress.published_video_duration(), Duration::from_secs(2));
        progress.published([48_000 * 60 * 60 * 1000; 2], None);
        assert_eq!(
            progress.published_video_duration(),
            Duration::from_secs(3_600_002)
        );
    }

    #[test]
    fn cleanup_failure_does_not_undo_publication_or_claim_another_segment() {
        let progress = RecordingProgress::new(Path::new("demo"));
        progress.published([48_000; 2], None);
        let error = progress.failure(io::ErrorKind::PermissionDenied.into());
        assert_eq!(error.kind(), io::ErrorKind::PermissionDenied);
        let text = error.to_string();
        assert!(text.contains("Published MP4: 00001.mp4"));
        assert!(text.contains("Could not remove 00001.partial.mp4"));
        assert!(!text.contains("incomplete"));
        assert!(!text.contains("00002"));
    }

    #[test]
    fn storage_advice_keeps_the_original_error_and_publication_state() {
        use io::ErrorKind::*;
        for (kind, advice) in [
            (StorageFull, "Free space"),
            (QuotaExceeded, "Free space"),
            (FileTooLarge, "shorten the split interval"),
            (PermissionDenied, "Check access"),
            (ReadOnlyFilesystem, "writable drive"),
            (NotConnected, "Reconnect the recording drive"),
        ] {
            let progress = RecordingProgress::new(Path::new("recordings"));
            progress.published([48_000; 2], None);
            progress.phase(Phase::Syncing);
            let error = progress.storage_failure(io::Error::new(kind, "original cause"));
            assert_eq!(error.kind(), kind);
            let text = error.to_string();
            assert!(text.starts_with("original cause\n"));
            assert!(text.contains("Published MP4: 00001.mp4"));
            assert!(text.contains("segment 2 incomplete while syncing 00002.mp4"));
            assert!(text.contains("00002.partial.mp4"));
            assert_eq!(text.matches(advice).count(), 1);
        }
    }

    #[test]
    fn source_denial_never_offers_storage_repair_even_with_an_open_mp4() {
        let progress = RecordingProgress::new(Path::new("take"));
        for phase in [Phase::Idle, Phase::Writing] {
            progress.phase(phase);
            let denied = || io::Error::new(io::ErrorKind::PermissionDenied, "access denied");
            let input = progress.failure(denied());
            assert_eq!(StorageIssue::from_error(&input), None);
            assert!(
                !input
                    .to_string()
                    .contains("Check access to the recording folder")
            );
            let disk = progress.failure(progress.storage_failure(denied()));
            assert_eq!(
                StorageIssue::from_error(&disk),
                Some(StorageIssue::Permission)
            );
            assert!(
                disk.to_string()
                    .contains("Check access to the recording folder")
            );
        }
    }

    #[test]
    fn formatting_a_sink_failure_twice_preserves_the_original_snapshot() {
        let progress = RecordingProgress::new(Path::new("demo"));
        progress.published([48_000; 2], None);
        progress.published([48_000; 2], None);
        progress.phase(Phase::Writing);
        let error = progress.failure(io::ErrorKind::StorageFull.into());
        progress.phase(Phase::Idle);
        let error = progress.failure(error);
        assert_eq!(error.kind(), io::ErrorKind::StorageFull);
        let text = error.to_string();
        assert_eq!(text.matches("Recording directory:").count(), 1);
        assert!(text.contains("00001.mp4 through 00002.mp4"));
        assert!(text.contains("segment 3 incomplete"));
        assert!(text.contains("00003.partial.mp4"));
    }
}
