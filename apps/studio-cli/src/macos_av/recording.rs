use super::{
    Encoded, Report, capture_controlled,
    clip::{Audio, Clip, Video},
};
use crate::RecordingProfile;
use std::{io, num::NonZeroU32, path::Path};
use studio_core::recording::RecordingSession;
use studio_platform::macos::{aac::AacEncoder, available_space, h264::H264Encoder};

impl Video for H264Encoder {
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
fn native_interrupted_cut_splits_a_microphone_gap_before_retry() {
    for preroll in [0, 120] {
        check_interrupted_cut(preroll);
    }
}

#[cfg(test)]
fn check_interrupted_cut(preroll: u64) {
    use super::{Driver, Input, STEP, worker::Writer};
    use std::fs;

    let dir = tempfile::tempdir().unwrap();
    let first = dir.path().join("first");
    let second = dir.path().join("second");
    let profile = RecordingProfile::Hd30;
    let control = crate::Control::with_profile(profile);
    let mut clip = open(&first, 60, NonZeroU32::MIN, profile, false).unwrap();
    control.track_publication(clip.job.progress()).unwrap();
    let mut image = vec![128; profile.nv12_bytes()];
    image[..profile.width() * profile.height()].fill(16);
    {
        let mut driver = Driver::controlled(&control, profile.nv12_bytes(), 60, |interval| {
            clip.write(interval.index, interval.nv12, interval.pcm)
        });
        driver.timeline.video(7000 + preroll, &image).unwrap();
        // With or without a host offset, the two missing blocks
        // bracket the one-second cut, with further data on both inputs.
        for block in 0..=112 {
            let time = 7000 + block * 480;
            driver
                .audio(Input::Playback, time, &[[0.25, 0.0]; 480])
                .unwrap();
            if !matches!(block, 99 | 100) {
                driver
                    .audio(Input::Microphone, time, &[[0.0, 0.25]; 480])
                    .unwrap();
            }
        }
        driver.mix.interrupted();
    }
    drop(clip);
    assert_eq!(control.frames(), 33);
    assert_eq!(
        control.published_mix_range(),
        Some(preroll..preroll + 48000)
    );
    assert_eq!(control.missing_audio_frames(), [0, 960]);
    let inside = 480 + preroll;
    assert_eq!(control.published_input_buffer_holes(), Some([0, inside]));
    let report = control.interrupted_mix().unwrap();
    assert!(
        report.contains(&format!(
            "Microphone buffer gaps (stereo frames): {inside} in published MP4s, {} outside",
            960 - inside
        )),
        "{report}"
    );

    let original =
        || ["00001.mp4", "00002.partial.mp4"].map(|name| fs::read(first.join(name)).unwrap());
    let saved = original();
    let retry = control.next_attempt();
    assert_eq!(retry.published_input_buffer_holes(), None);
    let mut clip = open(&second, 4, NonZeroU32::MIN, profile, false).unwrap();
    retry.track_publication(clip.job.progress()).unwrap();
    for index in 0..4 {
        clip.write(index, &image, &[[0.0; 2]; STEP]).unwrap();
    }
    assert_eq!(clip.finish(4).unwrap().segments, 1);
    assert!(second.join("00001.mp4").is_file());
    assert_eq!(original(), saved);
    assert_eq!(control.published_input_buffer_holes(), Some([0, inside]));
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
