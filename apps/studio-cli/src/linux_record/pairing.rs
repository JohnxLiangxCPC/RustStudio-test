//! Compare schedules in isolation. Never gate correctness on host speed.
use super::*;
use crate::RecordingProfile;
use std::fs;

fn paired_frame(encoder: &mut Encoder, video: Vec<u8>, audio: &[Stereo; 1600]) -> io::Result<()> {
    let start = Instant::now();
    let mut picture = Some(video);
    let mut stages = Stages::default();
    encoder.pcm.push(audio, |block| {
        let data = if let Some(picture) = picture.take() {
            let pair = encoder
                .codecs
                .pair_with_layout(encoder.codecs.layout(), picture, block)?;
            stages.video = pair.video_elapsed;
            stages.avc = encoder.codecs.video_time();
            let mux = Instant::now();
            encoder.output.push(
                Track::Video,
                (i64::from(encoder.frames) + 1) * 1600,
                pair.video,
            )?;
            stages.output += mux.elapsed();
            pair.audio
        } else {
            encoder.codecs.audio(block)?
        };
        let mux = Instant::now();
        encoder
            .output
            .push(Track::Audio, encoder.audio_ticks, data)?;
        stages.output += mux.elapsed();
        encoder.audio_ticks += AAC_FRAMES as i64;
        Ok(())
    })?;
    assert!(picture.is_none());
    stages.audio = start.elapsed().saturating_sub(stages.video + stages.output);
    encoder.timing.observe(Duration::ZERO, stages);
    encoder.frames += 1;
    Ok(())
}

fn encode(path: &Path, profile: RecordingProfile, paired: bool) -> io::Result<()> {
    let session = RecordingSession::diagnostic_for(path, profile)?;
    let mut encoder = Encoder::open_with(session, None)?;
    let mut times = [Duration::ZERO; 60];
    for (i, time) in times.iter_mut().enumerate() {
        let (picture, audio) = crate::test_signal::frame(i as u32, profile);
        let start = Instant::now();
        if paired {
            paired_frame(&mut encoder, picture, &audio)?;
        } else {
            encoder.frame(encoder.codecs.layout(), picture, &audio[..], Duration::ZERO)?;
        }
        *time = start.elapsed();
    }
    let timing = encoder.timing.to_string();
    assert_eq!(encoder.finish(60)?, 1);
    let (first, peak) = times
        .windows(12)
        .enumerate()
        .map(|(i, s)| (i, s.iter().sum::<Duration>()))
        .max_by_key(|v| v.1)
        .unwrap();
    println!(
        "{profile:?} paired={paired} total {:?}, worst 12 at {first} took {peak:?}\n{timing}",
        times.iter().sum::<Duration>()
    );
    Ok(())
}

#[test]
#[ignore = "release comparison requires OpenH264 and VisualOn AAC, run alone"]
fn compare_schedules() -> io::Result<()> {
    for profile in [RecordingProfile::Hd30, RecordingProfile::FullHd30] {
        let root = tempfile::tempdir()?;
        let reference = root.path().join("0");
        for (i, paired) in [false, true, true, false].into_iter().enumerate() {
            let path = root.path().join(i.to_string());
            encode(&path, profile, paired)?;
            if i > 0 {
                for name in ["00001.mp4", "shared.flv"] {
                    assert!(
                        fs::read(path.join(name))? == fs::read(reference.join(name))?,
                        "{profile:?} {i} {name}"
                    );
                }
            }
        }
    }
    Ok(())
}
