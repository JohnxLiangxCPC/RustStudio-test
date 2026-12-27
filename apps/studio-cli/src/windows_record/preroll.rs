//! Isolate MP4 presentation edits from the two-container cold-start control.
use super::*;
use crate::RecordingProfile;
use std::{num::NonZeroU32, process::Command};

fn write_pair(directory: &Path, profile: RecordingProfile) -> io::Result<()> {
    let control = crate::Control::with_profile(profile);
    let count = crate::record_with_progress(directory, NonZeroU32::MIN, &control, |session| {
        session.preflight(60, studio_platform::windows::available_space)?;
        run(session, 60, None, |tx| {
            for index in 0..60 {
                let (image, audio) = crate::test_signal::frame(index, profile);
                tx.offline(Input {
                    video: Arc::new(image),
                    audio,
                })?;
            }
            Ok(())
        })
    })?;
    assert_eq!(count, 2);
    Ok(())
}

fn check_pair(profile: RecordingProfile) -> io::Result<()> {
    let root = tempfile::tempdir()?;
    let directory = root.path().join("edited");
    write_pair(&directory, profile)?;
    for index in 1..=2 {
        let decoded = Command::new("ffmpeg")
            .args(["-nostdin", "-v", "error", "-xerror", "-i"])
            .arg(directory.join(format!("{index:05}.mp4")))
            .args(["-map", "0:a:0", "-f", "f32le", "-"])
            .output()?;
        assert!(
            decoded.status.success(),
            "{}",
            String::from_utf8_lossy(&decoded.stderr)
        );
        let (frames, tail) = decoded.stdout.as_chunks::<8>();
        assert!(tail.is_empty() && (48000..49024).contains(&frames.len()));
        for channel in [0, 1] {
            let mut peak = 0.0_f32;
            let mut first = None;
            for (position, pair) in frames.iter().enumerate() {
                let sample = f32::from_le_bytes(pair.as_chunks::<4>().0[channel]).abs();
                assert!(sample.is_finite());
                if position < 480 {
                    peak = peak.max(sample);
                    if sample >= 0.1 {
                        first.get_or_insert(position);
                    }
                }
            }
            println!(
                "Edited {} part={index} channel={channel} peak={peak:.6} first={first:?}",
                profile.name()
            );
            assert_eq!(first, Some(0));
        }
    }
    // The existing verifier for edited MP4 checks exact track durations,
    // packet overlap at the cut, independent decodes and random seeks.
    let report = Command::new("python")
        .current_dir(Path::new(env!("CARGO_MANIFEST_DIR")).join("../../benches"))
        .args([
            "-B",
            "windows_segments.py",
            "--profile",
            profile.name(),
            "--segment-seconds",
            "1",
            "--expect-seconds",
            "2",
            "--check-seeks",
        ])
        .arg(directory)
        .output()?;
    assert!(
        report.status.success(),
        "{}",
        String::from_utf8_lossy(&report.stderr)
    );
    let verified: serde_json::Value = serde_json::from_slice(&report.stdout)?;
    println!("Edited {} verified={verified}", profile.name());
    assert_eq!(verified["segments"], 2);
    assert_eq!(verified["frames"], 60);
    assert_eq!(verified["aac_leading_frames"], AAC_FRAMES);
    assert_eq!(verified["audio_packets"], 95);
    assert_eq!(verified["audio_excess_frames"], 256);
    assert_eq!(verified["verified_seeks"], 8);
    Ok(())
}

#[test]
#[ignore = "requires Media Foundation, FFmpeg, ffprobe and Python on Windows"]
fn windows_edited_preroll_720p30() -> io::Result<()> {
    check_pair(RecordingProfile::Hd30)
}

#[test]
#[ignore = "requires Media Foundation, FFmpeg, ffprobe and Python on Windows"]
fn windows_edited_preroll_1080p30() -> io::Result<()> {
    check_pair(RecordingProfile::FullHd30)
}
