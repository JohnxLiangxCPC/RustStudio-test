//! Verify actual MP4 audio and video after a microphone-only start.
use super::*;
use std::{num::NonZeroU32, process::Command};

fn decode(path: &Path, args: &[&str]) -> Vec<u8> {
    let output = Command::new("ffmpeg")
        .args(["-nostdin", "-v", "error", "-xerror", "-i"])
        .arg(path)
        .args(args)
        .arg("-")
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    output.stdout
}

fn verify(path: &Path, index: usize, late: bool) {
    let video = decode(
        path,
        &[
            "-map",
            "0:v:0",
            "-vf",
            "scale=1:1",
            "-pix_fmt",
            "gray",
            "-fps_mode",
            "passthrough",
            "-f",
            "rawvideo",
        ],
    );
    assert_eq!(video.len(), 120);
    let audio = decode(path, &["-map", "0:a:0", "-f", "f32le"]);
    let (pairs, rest) = audio.as_chunks::<8>();
    assert!(
        rest.is_empty() && (192_000..193_024).contains(&pairs.len()),
        "late={late} file={index} decoded_frames={} extra_bytes={}",
        pairs.len(),
        rest.len()
    );
    // Ten checks per second. Avoid the AAC transition at the file start
    // and the exact 6.25 s and 7.25 s playback boundaries.
    let mut audible = [0; 2];
    for window in 1..40 {
        let start = window * 4800;
        let expected = late && index == 1 && (23..33).contains(&window);
        for (side, count) in audible.iter_mut().enumerate() {
            let power = pairs[start..start + 960]
                .iter()
                .map(|pair| f32::from_le_bytes(pair.as_chunks::<4>().0[side]).powi(2))
                .sum::<f32>();
            let rms = (power / 960.0).sqrt();
            let present = side == 1 || expected;
            assert!(
                if present { rms > 0.10 } else { rms < 0.02 },
                "late={late} file={index} window={window} side={side} rms={rms}"
            );
            *count += usize::from(present);
        }
    }
    println!(
        "Idle MP4 late={late} file={} pictures={} audio={} system={} mic={}",
        index + 1,
        video.len(),
        pairs.len(),
        audible[0],
        audible[1]
    );
}

#[test]
#[ignore = "requires Windows Media Foundation and FFmpeg"]
fn windows_idle_loopback_mp4() {
    for late in [false, true] {
        let root = tempfile::tempdir().unwrap();
        let path = root.path().join("recording");
        let profile = crate::RecordingProfile::Hd30;
        let control = crate::Control::with_profile(profile);
        control.set_volume([100, 100]);
        let seconds = NonZeroU32::new(4).unwrap();
        let count = crate::record_with_progress(&path, seconds, &control, |session| {
            run(session, 240, None, |queue| {
                let origin = 96_000;
                let playback = if late { 625..725 } else { 0..0 };
                let mut mix = crate::audio_probe::idle_loopback_source(&control, origin, playback);
                let mut clock = crate::playout::Audio::new(origin);
                for index in 0..240 {
                    let (image, _) = crate::test_signal::windows_trial(index, false);
                    let mut audio = clock.read(&mut mix)?;
                    assert!(studio_core::audio::limit_interval(&mut audio[..]).is_none());
                    queue.offline(Input {
                        video: Arc::new(image),
                        audio,
                    })?;
                    control.submitted(index + 1);
                }
                Ok(())
            })
        })
        .unwrap();
        assert_eq!(count, 2);
        assert_eq!(control.completed_segments(), 2);
        assert_eq!(control.frames(), 240);
        let missing = if late { 7 * 48_000 } else { 8 * 48_000 };
        assert_eq!(control.missing_audio_frames(), [missing, 0]);
        assert_eq!(control.system_audio_seen(), late);
        assert!(!control.next_attempt().system_audio_seen());
        control.reset_audio();
        assert!(!control.system_audio_seen());
        for index in 0..2 {
            let file = path.join(format!("{:05}.mp4", index + 1));
            verify(&file, index, late);
        }
    }
}
