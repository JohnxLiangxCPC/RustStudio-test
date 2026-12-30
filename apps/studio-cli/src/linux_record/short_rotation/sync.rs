//! Exercise a full cycle of AAC remainders on the published MP4 timeline.
use super::*;
use std::process::Command;

fn publish_markers(folder: &Path, mode: RecordingMode) -> io::Result<()> {
    let control = crate::Control::linux_recording_with_trace(mode, None, None, false)
        .with_linux_aac_edits()
        .unwrap();
    let slots = 12 * mode.fps();
    let step = mode.ticks_per_frame() as usize;
    let count = crate::record_with_progress(folder, NonZeroU32::MIN, &control, |session| {
        let mut encoder = Encoder::open_with(session, None)?;
        let layout = encoder.codecs.layout();
        for slot in 0..slots {
            // Place both onsets at the published cut, including the black lead.
            let tick = slot + lead_frames(mode);
            let flash = tick == 5 * mode.fps() || tick == 7 * mode.fps();
            let (picture, audio) = crate::test_signal::frame(u32::from(!flash), mode);
            encoder.frame(layout, picture, &audio[..step], Duration::ZERO)?;
        }
        encoder.finish(slots)
    })?;
    assert_eq!(count, 13);
    assert_eq!(control.completed_segments(), count);
    Ok(())
}

#[test]
#[ignore = "requires OpenH264, VisualOn AAC, Python, FFmpeg and ffprobe"]
fn edited_flash_and_stereo_pulses() -> io::Result<()> {
    let benches = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../benches");
    for mode in [
        RecordingMode::Hd30,
        RecordingMode::Hd60,
        RecordingMode::FullHd30,
        RecordingMode::FullHd60,
    ] {
        let root = tempfile::tempdir()?;
        let folder = root.path().join("edited");
        publish_markers(&folder, mode)?;
        let output = Command::new("python3")
            .current_dir(&benches)
            .args(["-B", "av_sync.py", "--platform", "linux", "--seconds", "12"])
            .args(["--segment-seconds", "1", "--aac-edits", "--continuous-aac"])
            .arg("--fps")
            .arg(mode.fps().to_string())
            .arg(&folder)
            .output()?;
        assert!(
            output.status.success(),
            "{} {}",
            String::from_utf8_lossy(&output.stderr),
            String::from_utf8_lossy(&output.stdout)
        );
        let report: serde_json::Value = serde_json::from_slice(&output.stdout)?;
        assert_eq!(report["segments"], 13);
        assert_eq!(report["edits"][8]["leading"], 3072);
        assert_eq!(report["profile"], mode.name());
        for key in ["presentation", "continuous_tracks", "continuous_aac"] {
            let timing = &report[key];
            assert_eq!(timing["flash_ticks"], serde_json::json!([240000, 336000]));
            for side in ["left", "right"] {
                let ticks = timing[side]["offset_ticks"].as_array().unwrap();
                assert_eq!(ticks.len(), 2);
                assert!(ticks.iter().all(|v| v.as_i64().unwrap().abs() <= 12));
                let shifts = &report["decoder_shift_ticks"][side];
                assert_eq!(shifts, &serde_json::json!([0, 0]));
            }
        }
        println!("Sync {report}");
    }
    Ok(())
}
