use super::{
    Encoded, Report, capture_controlled,
    clip::{Audio, Clip, Video},
};
use crate::RecordingProfile;
use std::{io, num::NonZeroU32, path::Path};
use studio_core::recording::RecordingSession;
use studio_platform::macos::{aac::AacEncoder, available_space, h264::H264Encoder};

impl Video for H264Encoder {
    fn timing(&self) -> Option<studio_platform::macos::h264::EncodeTiming> {
        Some(H264Encoder::timing(self))
    }

    fn encode(&mut self, nv12: &[u8], idr: bool) -> io::Result<Vec<u8>> {
        H264Encoder::encode(self, nv12, idr)
    }
    fn finish(self) -> io::Result<u32> {
        H264Encoder::finish(self)
    }
}

impl Audio for AacEncoder {
    fn padding(&self) -> Option<u32> {
        self.padding_frames()
    }
}

fn open(
    path: &Path,
    frames: u32,
    segment_seconds: NonZeroU32,
    profile: RecordingProfile,
    require_hardware: bool,
) -> io::Result<Clip<AacEncoder, H264Encoder>> {
    let audio = AacEncoder::new()?;
    let leading = audio.leading_frames();
    let job = RecordingSession::with_aac_edits(path, profile, leading, segment_seconds)?;
    let job = job.prepare_live(frames, available_space)?;
    let video = H264Encoder::new(profile, require_hardware)?;
    Ok(Clip {
        job,
        audio,
        leading,
        hardware: video.hardware(),
        video,
        packets: 0,
    })
}

/// Exercise the live segment writer offline without a picker or audio devices.
pub fn synthetic_segments(
    path: &Path,
    profile: RecordingProfile,
    require_hardware: bool,
) -> io::Result<(u32, Encoded)> {
    use super::clip::{TRIAL_FRAMES, require_new, trial};
    require_new(path)?;
    let clip = open(
        path,
        TRIAL_FRAMES,
        NonZeroU32::MIN,
        profile,
        require_hardware,
    )?;
    let progress = clip.job.progress();
    trial(clip, profile)
        .map(|result| (TRIAL_FRAMES, result))
        .map_err(|cause| progress.failure(cause))
}

/// Call on the main thread. The picker runs after output and encoder setup.
/// A cancelled selection creates no recording. Each success is a single MP4.
pub fn record(
    path: &Path,
    seconds: u32,
    cursor: bool,
    profile: RecordingProfile,
    require_hardware: bool,
) -> io::Result<Option<(Report, Encoded)>> {
    record_with_control(
        path,
        seconds,
        cursor,
        &crate::Control::with_profile(profile),
        require_hardware,
    )
}

/// Use a fresh immediate or preview control for each run. A pre-start stop or
/// cancelled picker returns None. Only submitted frames advance the counter.
pub fn record_with_control(
    path: &Path,
    seconds: u32,
    cursor: bool,
    control: &crate::Control,
    require_hardware: bool,
) -> io::Result<Option<(Report, Encoded)>> {
    record_segmented(
        path,
        seconds,
        NonZeroU32::MAX,
        cursor,
        control,
        require_hardware,
    )
}

/// Record with one shared pair of encoders. A completed segment remains
/// playable if a later capture, encoder or disk operation fails.
/// Run immediate sessions on the main thread. Preview sessions run on a
/// worker with the main thread servicing AppKit until the worker exits.
pub fn record_segmented(
    path: &Path,
    seconds: u32,
    segment_seconds: NonZeroU32,
    cursor: bool,
    control: &crate::Control,
    require_hardware: bool,
) -> io::Result<Option<(Report, Encoded)>> {
    super::clip::run(
        path,
        seconds,
        control,
        || {
            open(
                path,
                seconds * 30,
                segment_seconds,
                control.profile(),
                require_hardware,
            )
        },
        |send| {
            if control.stop_requested() {
                return Ok(None);
            }
            // Lite explains that Select source opens both audio inputs.
            // Prompt only after storage and codec checks on a fresh preview.
            // Immediate CLI capture keeps its separate permission command.
            if control.waiting() {
                studio_platform::macos::check_microphone_access(true)?;
            }
            Ok(
                capture_controlled(seconds, cursor, control, send)?.map(|report| {
                    let frames = report.playout.frames;
                    (report, frames)
                }),
            )
        },
    )
}

#[test]
fn native_worker_writes_an_unaligned_clip_without_capture() {
    use super::{Interval, STEP, worker};
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("movie");
    let profile = RecordingProfile::Hd30;
    let mut nv12 = vec![128; profile.nv12_bytes()];
    nv12[..profile.width() * profile.height()].fill(16);
    let (_, encoded) = worker::run(
        || open(&path, 4, NonZeroU32::MAX, profile, false),
        |send| {
            for index in 0..4 {
                send(Interval {
                    index,
                    host: u64::from(index) * 1600,
                    nv12: &nv12,
                    pcm: &[[0.0; 2]; STEP],
                })?;
            }
            Ok(Some(((), 4)))
        },
    )
    .unwrap()
    .unwrap();
    assert_eq!(
        encoded.packets * 1024,
        6400 + encoded.leading + encoded.padding
    );
    assert!(path.join("00001.mp4").is_file());
    assert_eq!(std::fs::read_dir(path).unwrap().count(), 1);
}

#[test]
fn native_encoders_rotate_on_the_requested_second_without_capture() {
    use super::{STEP, worker::Writer};
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("parts");
    let profile = RecordingProfile::Hd30;
    let mut clip = open(&path, 33, NonZeroU32::MIN, profile, false).unwrap();
    let mut image = vec![128; profile.nv12_bytes()];
    for index in 0..33 {
        image[..profile.width() * profile.height()].fill(16 + index as u8);
        clip.write(index, &image, &[[0.0; 2]; STEP]).unwrap();
    }
    let encoded = clip.finish(33).unwrap();
    assert_eq!(encoded.segments, 2);
    let timing = encoded.timing.unwrap();
    assert_eq!(timing.frames, 33);
    assert_eq!(timing.copied_bytes, 33 * profile.nv12_bytes() as u64);
    assert!(timing.peak <= timing.prepare + timing.encode);
    assert!(timing.over_budget <= timing.frames);
    assert_eq!(
        encoded.packets * 1024,
        encoded.leading + 33 * 1600 + encoded.padding
    );
    for name in ["00001.mp4", "00002.mp4"] {
        assert!(path.join(name).is_file());
    }
}

#[test]
#[ignore = "requires native macOS codecs, FFmpeg, ffprobe and Python 3"]
fn native_worker_preserves_frames_on_queue_overflow() {
    for profile in [RecordingProfile::Hd30, RecordingProfile::FullHd30] {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("overflow");
        super::clip::tests::check_overflow(&path, profile, || {
            open(&path, 60, NonZeroU32::MIN, profile, false)
        });
    }
}

/// A minute of presentation time, fed without pacing or capture permissions.
#[test]
#[ignore = "requires release macOS codecs, FFmpeg, ffprobe and Python 3"]
fn native_minute_reports_completed_picture_times() {
    use super::worker::Writer;
    use std::{process::Command, time::Instant};

    const FRAMES: u32 = 60 * 30;
    for profile in [RecordingProfile::Hd30, RecordingProfile::FullHd30] {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("minute");
        let start = Instant::now();
        let mut clip = open(&path, FRAMES, NonZeroU32::new(30).unwrap(), profile, false).unwrap();
        let mut submitted = 0;
        while submitted < FRAMES {
            crate::segment_trial::generate(profile, |_, image, pcm| {
                if submitted < FRAMES {
                    clip.write(submitted, image, pcm)?;
                    submitted += 1;
                }
                Ok(())
            })
            .unwrap();
        }
        let encoded = clip.finish(submitted).unwrap();
        let elapsed = start.elapsed();
        let timing = encoded.timing.unwrap();
        assert_eq!(encoded.segments, 2);
        assert_eq!(timing.frames, FRAMES);
        assert_eq!(
            timing.copied_bytes,
            u64::from(FRAMES) * profile.nv12_bytes() as u64
        );
        assert!(timing.prepare + timing.encode <= elapsed);
        assert!(timing.peak <= timing.prepare + timing.encode);
        assert!(timing.over_budget <= FRAMES);
        let output = Command::new("python3")
            .current_dir(Path::new(env!("CARGO_MANIFEST_DIR")).join("../../benches"))
            .args([
                "-B",
                "macos_segments.py",
                "--profile",
                profile.name(),
                "--segment-seconds",
                "30",
                "--expect-seconds",
                "60",
                "--check-seeks",
            ])
            .arg(&path)
            .output()
            .unwrap();
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        let verified: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(verified["frames"], timing.frames);
        assert_eq!(verified["segments"], encoded.segments);
        assert_eq!(verified["leading"], encoded.leading);
        assert_eq!(verified["padding"], encoded.padding);
        assert_eq!(verified["packets"], encoded.packets);
        println!(
            "Minute {} hardware={} elapsed_ns={} nv12_bytes={} prepare_ns={} encode_ns={} peak_ns={} over_budget={} decoded={verified}",
            profile.name(),
            encoded.hardware,
            elapsed.as_nanos(),
            timing.copied_bytes,
            timing.prepare.as_nanos(),
            timing.encode.as_nanos(),
            timing.peak.as_nanos(),
            timing.over_budget,
        );
    }
}
