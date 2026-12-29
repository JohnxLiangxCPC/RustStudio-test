//! Exercise independent host-clock offsets through two native encoder jobs.
use super::*;
use crate::{
    Control,
    macos_av::{Driver, Input, clip},
    segment_trial,
};
use std::{fs, io::Write, sync::mpsc};
use studio_platform::DeliveryStall;

// Synthetic input can outrun the live queue. Wait for each encode to
// isolate the two injected interruptions from worker scheduling.
struct Paced(H264Encoder, mpsc::Sender<()>);

impl Video for Paced {
    fn encode(&mut self, image: &[u8], idr: bool) -> io::Result<Vec<u8>> {
        let encoded = self.0.encode(image, idr)?;
        self.1.send(()).unwrap();
        Ok(encoded)
    }

    fn finish(self) -> io::Result<u32> {
        self.0.finish()
    }
}

fn interrupt(path: &Path, seconds: u32, current: &Control, first: bool) -> io::Error {
    const ORIGIN: u64 = 7000;
    let profile = RecordingProfile::Hd30;
    let (preroll, last, stall) = if first {
        (120, 132, DeliveryStall::Microphone)
    } else {
        (360, 141, DeliveryStall::Playback)
    };
    let (ack, received) = mpsc::channel();
    let failure = clip::run(
        path,
        seconds,
        current,
        || {
            let clip = open(path, seconds * 30, NonZeroU32::MIN, profile, false)?;
            Ok(Clip {
                video: Paced(clip.video, ack),
                job: clip.job,
                audio: clip.audio,
                leading: clip.leading,
                hardware: clip.hardware,
                packets: clip.packets,
            })
        },
        |send| {
            let mut driver =
                Driver::controlled(current, profile.nv12_bytes(), seconds * 30, |interval| {
                    send(interval)?;
                    received.recv().map_err(io::Error::other)
                });
            let mut image = vec![128; profile.nv12_bytes()];
            let mut picture = 0;
            for block in 0..=last {
                let time = ORIGIN + block * 480;
                let next = ORIGIN + preroll + picture * 1600;
                if next <= time {
                    image[..profile.width() * profile.height()].fill(20 + picture as u8);
                    driver.timeline.video(next, &image)?;
                    picture += 1;
                }
                if first || block != 101 {
                    driver.audio(Input::Playback, time, &[[0.25, 0.0]; 480])?;
                }
                if !first || block != 100 {
                    driver.audio(Input::Microphone, time, &[[0.0, 0.25]; 480])?;
                }
            }
            driver.mix.interrupted();
            Err::<Option<((), u32)>, _>(io::Error::new(io::ErrorKind::TimedOut, stall))
        },
    )
    .unwrap_err();
    assert_eq!(DeliveryStall::from_error(&failure), Some(stall));
    assert_eq!(current.frames(), if first { 39 } else { 42 });
    assert_eq!(
        current.missing_audio_frames(),
        if first { [0, 480] } else { [480, 0] }
    );
    failure
}

fn verify(path: &Path, current: &Control, error: &io::Error, first: bool) {
    let report = segment_trial::tests::failure_report(current, error);
    let mut file = fs::OpenOptions::new().append(true).open(&report).unwrap();
    writeln!(file, "{}", current.published_mix_report().unwrap()).unwrap();
    writeln!(file, "{}", current.interrupted_mix().unwrap()).unwrap();
    drop(file);
    let checked = segment_trial::tests::inspect_segments(
        "macos_segments.py",
        path,
        current.profile().name(),
        Some(&report),
    );
    assert_eq!(checked["frames"], 30);
    assert_eq!(checked["verified_seeks"], 4);
    assert_eq!(checked["partial"], true);
    let mix = &checked["reported_mix_range"];
    let (start, mixed) = if first { (120, 63360) } else { (360, 67680) };
    assert_eq!(mix["start"], start);
    assert_eq!(mix["end"], start + 48000);
    assert_eq!(mix["mixed_frames"], mixed);
    assert_eq!(mix["tail_frames"], mixed - start - 48000);
    let gap = &checked["reported_interrupted_mix"]["longest_incomplete_gap"];
    assert_eq!(gap["start"], if first { 48000 } else { 48480 });
    assert_eq!(gap["frames"], 480);
    assert_eq!(
        gap["outside_published_frames"],
        if first { 360 } else { 480 }
    );
    if first {
        assert_eq!(gap["files"][0]["file"], "00001.mp4");
        assert_eq!(gap["files"][0]["start"], 47880);
        assert_eq!(gap["files"][0]["frames"], 120);
    } else {
        assert!(gap["files"].as_array().unwrap().is_empty());
    }
    println!(
        "Host clock first={first} range={start}..{} mixed={mixed}",
        start + 48000
    );
}

#[test]
#[ignore = "requires native macOS codecs, Python 3, FFmpeg and ffprobe"]
fn macos_interrupted_retry_preserves_both_host_offsets() {
    let root = tempfile::tempdir().unwrap();
    let path = root.path().join("first");
    let retry = root.path().join("retry");
    let control = Control::with_profile(RecordingProfile::Hd30);
    let original =
        || ["00001.mp4", "00002.partial.mp4"].map(|name| fs::read(path.join(name)).unwrap());
    let mut saved = None;
    let error = crate::with_recovery(
        &path,
        Some(&retry),
        5,
        &control,
        |dest, seconds, current| {
            let first = dest == path;
            assert_eq!(seconds, if first { 5 } else { 3 });
            assert_eq!(current.published_mix_report(), None);
            let failure = interrupt(dest, seconds, current, first);
            verify(dest, current, &failure, first);
            Err::<Option<()>, _>(failure)
        },
        |_, left| {
            assert_eq!(left, 3);
            assert!(!retry.exists());
            saved = Some(original());
        },
    )
    .unwrap_err();
    assert_eq!(
        DeliveryStall::from_error(&error),
        Some(DeliveryStall::Playback)
    );
    assert_eq!(original(), saved.unwrap());
    assert_eq!(control.published_mix_range(), Some(120..48120));
}
