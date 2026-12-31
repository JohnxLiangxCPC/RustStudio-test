//! Only the unit-test build wraps segment files. All successful operations use
//! real temporary files. Faults are local to this test thread and one open file.
use super::*;
use std::{
    cell::Cell,
    fs::File,
    io::{ErrorKind, Seek, SeekFrom, Write},
};
use studio_media::frame::Timestamp;

#[derive(Clone, Copy)]
enum Fault {
    Write { remaining: usize, kind: ErrorKind },
    Sync(ErrorKind),
}

thread_local! {
    static NEXT_FILE: Cell<Option<Fault>> = const { Cell::new(None) };
}

pub(super) struct SegmentFile {
    file: File,
    fault: Option<Fault>,
}

impl SegmentFile {
    pub(super) fn create_new(path: &Path) -> io::Result<Self> {
        Ok(Self {
            file: File::create_new(path)?,
            fault: NEXT_FILE.take(),
        })
    }

    pub(super) fn into_file(self) -> File {
        self.file
    }

    pub(super) fn sync_all(&self) -> io::Result<()> {
        if let Some(Fault::Sync(kind)) = self.fault {
            return Err(kind.into());
        }
        self.file.sync_all()
    }
}

impl io::Read for SegmentFile {
    fn read(&mut self, bytes: &mut [u8]) -> io::Result<usize> {
        self.file.read(bytes)
    }
}

impl Seek for SegmentFile {
    fn seek(&mut self, from: SeekFrom) -> io::Result<u64> {
        self.file.seek(from)
    }
}

impl Write for SegmentFile {
    fn write(&mut self, bytes: &[u8]) -> io::Result<usize> {
        let Some(Fault::Write { remaining, kind }) = &mut self.fault else {
            return self.file.write(bytes);
        };
        if *remaining == 0 && !bytes.is_empty() {
            return Err((*kind).into());
        }
        let n = self.file.write(&bytes[..bytes.len().min(*remaining)])?;
        *remaining -= n;
        Ok(n)
    }

    fn flush(&mut self) -> io::Result<()> {
        self.file.flush()
    }
}

fn packet(track: Track, ticks: i64, duration: u32) -> EncodedPacket {
    EncodedPacket {
        stream_id: track as u32 + 1,
        track,
        pts: Timestamp {
            ticks,
            ticks_per_second: NonZeroU32::new(SAMPLE_RATE).unwrap(),
        },
        dts_ticks: ticks,
        duration: NonZeroU32::new(duration).unwrap(),
        keyframe: true,
        config_version: 1,
        payload: vec![0, 0, 0, 1, 0x65].into(),
    }
}

fn first_segment(path: &Path) -> Recording {
    let config = RecordingConfig {
        width: 320,
        height: 180,
        sps: vec![0x67, 0x42, 0, 0x1f],
        pps: vec![0x68, 0x80],
        segment_seconds: NonZeroU32::MIN,
    };
    let mut sink = Recording::create(path, config).unwrap();
    for track in [Track::Video, Track::Audio] {
        sink.write(&packet(track, 0, SAMPLE_RATE)).unwrap();
    }
    sink
}

fn verify_failure(path: &Path, error: io::Error, kind: ErrorKind, step: &str) {
    assert_eq!(error.kind(), kind);
    assert_eq!(
        StorageIssue::from_error(&error),
        Some(match kind {
            ErrorKind::StorageFull => StorageIssue::Space,
            ErrorKind::QuotaExceeded => StorageIssue::Quota,
            ErrorKind::FileTooLarge => StorageIssue::FileSize,
            ErrorKind::PermissionDenied => StorageIssue::Permission,
            ErrorKind::ReadOnlyFilesystem => StorageIssue::ReadOnly,
            ErrorKind::NotConnected => StorageIssue::Disconnected,
            _ => panic!("unexpected test case"),
        })
    );
    assert_eq!(
        RecordingProgress::directory_unverified(&error),
        kind == ErrorKind::NotConnected
    );
    assert!(StorageShortfall::from_error(&error).is_none());
    let text = error.to_string();
    assert_eq!(text.matches("Recording directory:").count(), 1);
    assert!(text.contains("Published MP4: 00001.mp4"));
    assert!(text.contains(&format!("segment 2 incomplete while {step} 00002.mp4")));
    assert!(text.contains("may be unplayable"));
    assert!(!text.contains("was finalized and synced"));
    assert!(text.contains("00002.partial.mp4"));
    assert!(path.join("00002.partial.mp4").is_file());
    assert!(!path.join("00002.mp4").exists());
    assert_eq!(fs::read_dir(path).unwrap().count(), 2);
    let mp4 = mp4::read_mp4(File::open(path.join("00001.mp4")).unwrap()).unwrap();
    for track in mp4.tracks().values() {
        assert_eq!(track.sample_count(), 1);
    }
    assert_eq!(mp4.tracks().len(), 2);
}

#[test]
fn short_media_write_cannot_be_retried_or_published() {
    // Get the actual header length without relying on a particular mp4 crate layout.
    let tmp = tempfile::tempdir().unwrap();
    let reference = tmp.path().join("reference");
    let mut sample = first_segment(&reference);
    sample.write(&packet(Track::Video, 48000, 1600)).unwrap();
    let header = fs::metadata(reference.join("00002.partial.mp4"))
        .unwrap()
        .len();
    for kind in [
        ErrorKind::StorageFull,
        ErrorKind::QuotaExceeded,
        ErrorKind::FileTooLarge,
        ErrorKind::ReadOnlyFilesystem,
        ErrorKind::PermissionDenied,
        ErrorKind::NotConnected,
    ] {
        let path = tmp.path().join(format!("{kind:?}"));
        let mut sink = first_segment(&path);
        let limit = header as usize + 2;
        NEXT_FILE.set(Some(Fault::Write {
            remaining: limit,
            kind,
        }));
        let video = packet(Track::Video, 48000, SAMPLE_RATE);
        let error = sink.write(&video).unwrap_err();
        assert_eq!(sink.completed_segments(), 1);
        assert!(sink.write(&video).is_err());
        assert!(sink.finish().is_err());
        assert_eq!(
            fs::metadata(path.join("00002.partial.mp4")).unwrap().len(),
            limit as u64
        );
        verify_failure(&path, error, kind, "writing");
    }
}

#[test]
fn disk_full_in_trailer_or_sync_never_publishes_second_segment() {
    let tmp = tempfile::tempdir().unwrap();
    let second = |path: &Path, fault| {
        let mut sink = first_segment(path);
        NEXT_FILE.set(fault);
        for track in [Track::Video, Track::Audio] {
            sink.write(&packet(track, 48000, SAMPLE_RATE)).unwrap();
        }
        sink
    };
    let reference = tmp.path().join("reference");
    let sample = second(&reference, None);
    let media = fs::metadata(reference.join("00002.partial.mp4"))
        .unwrap()
        .len();
    let progress = sample.progress.clone();
    let stop = std::time::Instant::now();
    assert_eq!(progress.completed_segments(), 1);
    assert_eq!(progress.time_to_finish(stop), None);
    sample.finish().unwrap();
    let elapsed = progress.time_to_finish(stop).unwrap();
    assert!(elapsed <= stop.elapsed());
    assert_eq!(progress.time_to_finish(stop), Some(elapsed));
    assert_eq!(
        progress.time_to_finish(std::time::Instant::now() + std::time::Duration::from_secs(1)),
        None
    );
    let kind = ErrorKind::StorageFull;
    for (step, fault) in [
        (
            "finalizing",
            Fault::Write {
                remaining: media as usize + 8,
                kind,
            },
        ),
        ("syncing", Fault::Sync(kind)),
    ] {
        let path = tmp.path().join(step);
        let sink = second(&path, Some(fault));
        let progress = sink.progress.clone();
        let first = progress.slowest_finalization().unwrap();
        assert_eq!(first.segment, 1);
        progress.begin_encoder_drain();
        let error = sink.finish().unwrap_err();
        let [active, drain] = progress.file_sync_timings();
        assert_eq!(active.unwrap().count, 1);
        assert_eq!(drain, None);
        assert_eq!(progress.slowest_finalization(), Some(first));
        assert_eq!(progress.time_to_finish(stop), None);
        assert_eq!(progress.completed_segments(), 1);
        assert_eq!(
            progress.published_video_duration(),
            std::time::Duration::from_secs(1)
        );
        verify_failure(&path, progress.failure(error), kind, step);
        let len = fs::metadata(path.join("00002.partial.mp4")).unwrap().len();
        let complete = fs::metadata(reference.join("00002.mp4")).unwrap().len();
        if step == "syncing" {
            assert_eq!(len, complete);
        } else {
            assert!(len > media && len < complete);
        }
    }
}

#[test]
fn single_clip_edit_write_failure_never_reaches_publication() {
    let tmp = tempfile::tempdir().unwrap();
    let clip = |name: &str| {
        let path = tmp.path().join(name);
        let mut job = RecordingSession::single_clip(&path, RecordingProfile::Hd30, 2112).unwrap();
        job.header(&[0, 0, 1, 0x67, 66, 0, 31, 0, 0, 1, 0x68, 0x80])
            .unwrap();
        job.push(Track::Video, 0, vec![0, 0, 1, 0x65, 1]).unwrap();
        for i in 0..4 {
            job.push(Track::Audio, i * 1024 - 2112, vec![1, 2]).unwrap();
        }
        job.finish(1)
    };
    assert_eq!(clip("reference").unwrap(), 1);
    // The initial trailer is 36 bytes shorter than the edited file. The
    // writer also patches mdat's four-byte size. Fail within the new moov.
    let len = fs::metadata(tmp.path().join("reference/00001.mp4"))
        .unwrap()
        .len();
    NEXT_FILE.set(Some(Fault::Write {
        remaining: len as usize,
        kind: ErrorKind::StorageFull,
    }));
    let error = clip("limited").unwrap_err();
    assert_eq!(error.kind(), ErrorKind::StorageFull);
    assert!(tmp.path().join("limited/00001.partial.mp4").exists());
    assert!(!tmp.path().join("limited/00001.mp4").exists());
}

#[test]
fn edited_rotation_failure_keeps_first_file_and_never_opens_third() {
    let tmp = tempfile::tempdir().unwrap();
    let record = |path: &Path, fault: Option<Fault>| {
        let mut job =
            RecordingSession::with_aac_edits(path, RecordingProfile::Hd30, 2112, NonZeroU32::MIN)
                .unwrap();
        let progress = job.progress();
        job.header(&[0, 0, 1, 0x67, 66, 0, 31, 0, 0, 1, 0x68, 0x80])
            .unwrap();
        let mut next = 0;
        let mut first = None;
        let result = (0..65).try_for_each(|i| {
            if i == 30 {
                NEXT_FILE.set(fault);
            }
            if i == 40 {
                assert_eq!(progress.completed_segments(), 1);
                first = Some(fs::read(path.join("00001.mp4")).unwrap());
            }
            let nal = if i % 30 == 0 { 0x65 } else { 0x41 };
            job.push(Track::Video, i * 1600, vec![0, 0, 1, nal, 1])?;
            while next * 1024 < (i + 1) * 1600 + 2112 {
                job.push(Track::Audio, next * 1024 - 2112, vec![1, 2])?;
                next += 1;
            }
            Ok::<_, io::Error>(())
        });
        assert_eq!(fs::read(path.join("00001.mp4")).unwrap(), first.unwrap());
        if fault.is_none() {
            result.unwrap();
            assert_eq!(job.finish(65).unwrap(), 3);
            return;
        }
        let error = result.unwrap_err();
        assert_eq!(error.kind(), ErrorKind::StorageFull);
        let message = error.to_string();
        assert!(message.contains("Published MP4: 00001.mp4"));
        assert!(message.contains("00002.partial.mp4"));
        assert!(message.contains(match fault.unwrap() {
            Fault::Write { .. } => "finalizing",
            Fault::Sync(_) => "syncing",
        }));
        assert!(job.finish(65).is_err());
        assert_eq!(progress.completed_segments(), 1);
        assert!(path.join("00002.partial.mp4").exists());
        assert_eq!(fs::read_dir(path).unwrap().count(), 2);
    };
    let reference = tmp.path().join("reference");
    record(&reference, None);
    let remaining = fs::metadata(reference.join("00002.mp4")).unwrap().len() as usize;
    // Exhaust the write allowance after the original trailer but before
    // completing the replacement movie box containing the second audio edit.
    let kind = ErrorKind::StorageFull;
    record(
        &tmp.path().join("edit"),
        Some(Fault::Write { remaining, kind }),
    );
    record(&tmp.path().join("sync"), Some(Fault::Sync(kind)));
}
