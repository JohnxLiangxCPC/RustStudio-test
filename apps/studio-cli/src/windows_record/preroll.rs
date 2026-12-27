//! Isolate MP4 presentation edits from the two-container cold-start control.
use super::*;
use crate::RecordingProfile;
use std::{num::NonZeroU32, process::Command};
use studio_platform::windows::encoder::AAC_FRAMES;

fn submit_audio(output: &mut RecordingSession, packets: Vec<Sample>) -> io::Result<()> {
    for packet in packets {
        // Feed one complete silent unit before picture zero, retaining it
        // for decoding. Reject unexpected native timestamps in this trial.
        output.push(Track::Audio, packet.ticks - AAC_FRAMES as i64, packet.bytes)?;
    }
    Ok(())
}

fn write_pair(directory: &Path, profile: RecordingProfile) -> io::Result<()> {
    let mut output =
        RecordingSession::with_aac_edits(directory, profile, AAC_FRAMES as u32, NonZeroU32::MIN)?
            .with_audio_bitrate(crate::AAC_BITRATE)?;
    output.preflight(60, studio_platform::windows::available_space)?;
    let mut codecs = SoftwareCodecs::open_for(profile)?;
    output.header(&codecs.sequence_header()?)?;
    submit_audio(&mut output, codecs.audio(&[[0.0; 2]; AAC_FRAMES])?)?;
    let mut pcm = AacInput::default();
    for index in 0..60 {
        if index == 30 {
            codecs.request_keyframe()?;
        }
        let (image, audio) = crate::test_signal::frame(index, profile);
        write_packets(&mut output, Track::Video, codecs.video(&image)?)?;
        pcm.push(&audio[..], |block| {
            submit_audio(&mut output, codecs.audio(block)?)
        })?;
    }
    pcm.finish(|block| submit_audio(&mut output, codecs.audio(block)?))?;
    let (video, audio) = codecs.finish()?;
    write_packets(&mut output, Track::Video, video)?;
    submit_audio(&mut output, audio)?;
    assert_eq!(output.finish(60)?, 2);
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
            "macos_segments.py",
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
    assert_eq!(verified["leading"], AAC_FRAMES);
    assert_eq!(verified["packets"], 95);
    assert_eq!(verified["padding"], 256);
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
