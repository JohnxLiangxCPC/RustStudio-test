//! Exercise both failures through the real Media Foundation worker. Each
//! attempt has a separate mixer, publication index and interrupted MP4.
use super::*;
use crate::{Control, RecordingProfile, segment_trial};
use std::{fs, io::Write, num::NonZeroU32, process::Command};
use studio_platform::DeliveryStall;

fn check_channels(path: &Path, first: bool) {
    let output = Command::new("ffmpeg")
        .args(["-nostdin", "-v", "error", "-xerror", "-i"])
        .arg(path.join("00001.mp4"))
        .args(["-map", "0:a:0", "-f", "f32le", "-"])
        .output()
        .unwrap();
    assert!(output.status.success());
    let (pcm, tail) = output.stdout.as_chunks::<8>();
    assert!(tail.is_empty() && (48000..49024).contains(&pcm.len()));
    let rms = |start: usize, side: usize| {
        let mut power = 0.0;
        for pair in &pcm[start..start + 1920] {
            let sample = f32::from_le_bytes(pair.as_chunks::<4>().0[side]);
            power += sample * sample;
        }
        (power / 1920.0).sqrt()
    };
    for side in 0..2 {
        assert!(rms(24000, side) > 0.1);
    }
    // Keep both windows away from AAC transients. Only the first
    // microphone interruption reaches the confirmed one-second segment.
    let left = rms(45120, 0);
    let right = rms(45120, 1);
    assert!(left > 0.1);
    assert!(if first { right < 0.02 } else { right > 0.1 });
    println!("Retry mix first={first} last_window_rms={left:.5},{right:.5}");
}

fn verify(path: &Path, current: &Control, error: &io::Error, first: bool) {
    let report = segment_trial::tests::failure_report(current, error);
    let mut file = fs::OpenOptions::new().append(true).open(&report).unwrap();
    writeln!(file, "{}", current.published_mix_report().unwrap()).unwrap();
    writeln!(file, "{}", current.interrupted_mix().unwrap()).unwrap();
    drop(file);
    let checked = segment_trial::tests::inspect_segments(
        "windows_segments.py",
        path,
        current.profile().name(),
        Some(&report),
    );
    assert_eq!(checked["frames"], 30);
    assert_eq!(checked["aac_leading_frames"], 1024);
    assert_eq!(checked["verified_seeks"], 4);
    assert_eq!(checked["partial"], "00002.partial.mp4");
    let mix = &checked["reported_mix_range"];
    let frames = if first { 94560 } else { 89760 };
    assert_eq!(mix["start"], 0);
    assert_eq!(mix["end"], 48000);
    assert_eq!(mix["mixed_frames"], frames);
    assert_eq!(mix["tail_frames"], frames - 48000);
    let gap = &checked["reported_interrupted_mix"]["longest_incomplete_gap"];
    assert_eq!(gap["start"], if first { 43200 } else { 52800 });
    assert_eq!(gap["frames"], 9600);
    assert_eq!(
        gap["outside_published_frames"],
        if first { 4800 } else { 9600 }
    );
    if first {
        assert_eq!(gap["files"][0]["file"], "00001.mp4");
        assert_eq!(gap["files"][0]["start"], 43200);
        assert_eq!(gap["files"][0]["frames"], 4800);
    } else {
        assert!(gap["files"].as_array().unwrap().is_empty());
    }
    check_channels(path, first);
}

#[test]
#[ignore = "requires Windows Media Foundation, Python, FFmpeg and ffprobe"]
fn windows_interrupted_retry_preserves_both_mix_ranges() {
    let root = tempfile::tempdir().unwrap();
    let path = root.path().join("first");
    let retry = root.path().join("retry");
    let profile = RecordingProfile::Hd30;
    let control = Control::with_profile(profile);
    let mut saved = None;
    let original =
        || ["00001.mp4", "00002.partial.mp4"].map(|name| fs::read(path.join(name)).unwrap());
    let error = crate::with_recovery(
        &path,
        Some(&retry),
        5,
        &control,
        |dest, seconds, current| {
            let first = dest == path;
            assert_eq!(seconds, if first { 5 } else { 3 });
            assert_eq!(current.published_mix_report(), None);
            let (limit, missing, blocks, stall) = if first {
                (59, 1, 90..110, DeliveryStall::Microphone)
            } else {
                (56, 0, 110..130, DeliveryStall::Playback)
            };
            let result = crate::record_with_progress(dest, NonZeroU32::MIN, current, |session| {
                run(session, seconds * 30, None, |queue| {
                    let mut audio = crate::playout::Audio::new(0);
                    let mut mix = crate::audio_probe::retry_mix_source(current, missing, blocks);
                    segment_trial::generate(profile, |index, image, _| {
                        if index == limit {
                            return Err(io::Error::new(io::ErrorKind::TimedOut, stall));
                        }
                        queue.offline(Input {
                            video: Arc::new(image.to_vec()),
                            audio: audio.read(&mut mix)?,
                        })?;
                        current.submitted(index + 1);
                        Ok(())
                    })
                })
            });
            let failure = result.unwrap_err();
            assert_eq!(DeliveryStall::from_error(&failure), Some(stall));
            assert_eq!(current.frames(), limit);
            assert_eq!(current.completed_segments(), 1);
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
    assert_eq!(control.frames(), 59);
    assert_eq!(control.missing_audio_frames(), [0, 9600]);
}
