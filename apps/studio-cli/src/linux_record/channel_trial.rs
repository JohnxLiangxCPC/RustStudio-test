//! Generated stereo tones for testing the normal software encoder and both muxers.
use super::*;
use std::{f64::consts::TAU, num::NonZeroU32};

const FRAMES: u32 = 105;
const BLOCK: usize = 480;

fn sample(i: usize, cut: Option<usize>, sustained: bool) -> Stereo {
    let phase = TAU * (i % BLOCK) as f64 / BLOCK as f64;
    let tones = [0.2 * (6.0 * phase).sin(), 0.2 * (16.0 * phase).sin()];
    std::array::from_fn(|side| {
        let mut sum = 0.0;
        for (route, tone) in tones.into_iter().enumerate() {
            // The one-second video cut includes a 1600-frame lead-in.
            // Cross that cut with playback and the second cut with the mic.
            let start = if route == 0 { 92 } else { 192 };
            let block = i / BLOCK;
            if cut != Some(2 * route + side) || block < start || (!sustained && block >= start + 12)
            {
                sum += tone;
            }
        }
        sum as f32
    })
}

#[test]
fn cuts_affect_only_the_requested_speaker() {
    for slot in 0..4 {
        let side = slot % 2;
        let start = if slot < 2 { 92 } else { 192 };
        for block in [start - 1, start, start + 11, start + 12, 349] {
            let i = block * BLOCK + 7;
            let control = sample(i, None, false);
            for sustained in [false, true] {
                let actual = sample(i, Some(slot), sustained);
                assert_eq!(actual[1 - side], control[1 - side]);
                assert_eq!(
                    actual[side] != control[side],
                    block >= start && (sustained || block < start + 12)
                );
            }
        }
    }
}

#[test]
#[ignore = "requires OpenH264 and VisualOn AAC plus a new trial directory"]
fn encode_native_channels() -> io::Result<()> {
    let root = std::path::PathBuf::from(
        std::env::var_os("RUSTSTUDIO_CHANNEL_DIR").expect("trial directory"),
    );
    std::fs::create_dir(&root)?;
    let mode = RecordingMode::Hd30;
    for trial in 0_usize..9 {
        let slot = trial.checked_sub(1).map(|n| n / 2);
        let sustained = trial != 0 && trial.is_multiple_of(2);
        for history in [false, true] {
            let output = if history {
                // Keep the black video lead, and use AAC history at later cuts.
                RecordingSession::with_aac_edits(
                    &root.join(format!("edited-{trial}")),
                    crate::RecordingProfile::Hd30,
                    0,
                    NonZeroU32::MIN,
                )?
            } else {
                RecordingSession::diagnostic_segmented(
                    &root.join(trial.to_string()),
                    NonZeroU32::MIN,
                    mode,
                )?
            };
            let mut encoder = Encoder::open_with(output, None)?;
            let layout = encoder.codecs.layout();
            for index in 0..FRAMES {
                let (picture, mut pcm) = crate::test_signal::frame(index, mode);
                let first = index as usize * pcm.len();
                for (position, pair) in pcm.iter_mut().enumerate() {
                    *pair = sample(first + position, slot, sustained);
                }
                encoder.frame(layout, picture, &pcm[..], Duration::ZERO)?;
            }
            assert_eq!(encoder.finish(FRAMES)?, 4);
        }
    }
    Ok(())
}
