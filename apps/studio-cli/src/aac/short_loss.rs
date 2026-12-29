//! Replay short mixer holes at known positions through the Linux recording codec.
use super::{AacInput, decode_fixture};
use crate::adts;
use std::f64::consts::TAU;
use std::io::{self, Write};
use studio_core::audio::FRAMES;
use studio_media::{SAMPLE_RATE, Stereo};
use studio_platform::linux_codecs::{AAC_DELAY, AAC_FRAMES, AacEncoder};

const LENGTH: usize = 2 * SAMPLE_RATE as usize;
const WIDTH: usize = 128;
// Offsets from separate two-second takes on a common 48 kHz presentation grid.
const STARTS: [usize; 4] = [12_015, 42_421, 61_621, 64_821];

fn tone(at: usize, side: usize) -> f32 {
    let hz = [660., 440.][side];
    (0.25 * (TAU * hz * at as f64 / f64::from(SAMPLE_RATE)).sin()) as f32
}

fn run(missing: [bool; 2]) -> io::Result<Vec<Stereo>> {
    let mut file = tempfile::NamedTempFile::new()?;
    let mut codec = AacEncoder::open()?;
    let mut input = AacInput::default();
    let mut send = |block: &[Stereo; AAC_FRAMES]| {
        let bytes = codec.encode(block)?;
        file.write_all(&adts::header(bytes.len())?)?;
        file.write_all(&bytes)
    };
    for base in (0..LENGTH).step_by(FRAMES) {
        let block: [Stereo; FRAMES] = std::array::from_fn(|i| {
            let at = base + i;
            let gap = STARTS
                .iter()
                .any(|&start| (start..start + WIDTH).contains(&at));
            std::array::from_fn(|side| {
                if gap && missing[side] {
                    0.0
                } else {
                    tone(at, side)
                }
            })
        });
        input.push(&block, &mut send)?;
    }
    input.push(&[[0.; 2]; AAC_DELAY], &mut send)?;
    input.finish(send)?;
    codec.finish()?;
    decode_fixture(file.path(), LENGTH)
}

fn rms(samples: &[Stereo], side: usize) -> f64 {
    let power = samples
        .iter()
        .map(|frame| f64::from(frame[side]).powi(2))
        .sum::<f64>();
    (power / samples.len() as f64).sqrt()
}

#[test]
#[ignore = "requires GStreamer VisualOn AAC and FFmpeg"]
fn decode_single_period_losses_without_realigning_channels() -> io::Result<()> {
    // Keep the sources on separate speakers for this fixture only. The clean
    // control is encoded separately to retain normal AAC quantization noise.
    let clean = run([false, false])?;
    for missing in [[true, false], [false, true], [true, true]] {
        let decoded = run(missing)?;
        let audio = &decoded[AAC_DELAY..AAC_DELAY + LENGTH];
        for start in STARTS {
            let end = start + WIDTH;
            for (side, lost) in missing.into_iter().enumerate() {
                let ratio = |at: usize| {
                    let baseline = rms(&clean[AAC_DELAY + at..AAC_DELAY + at + WIDTH], side);
                    assert!(baseline > 0.1);
                    rms(&audio[at..at + WIDTH], side) / baseline
                };
                let [before, inside, after] = [start - WIDTH, start, end].map(ratio);
                // A recovered sinusoid must match the original absolute phase.
                let error = (end + WIDTH..end + WIDTH + FRAMES)
                    .map(|i| f64::from(audio[i][side] - tone(i, side)).powi(2))
                    .sum::<f64>();
                let error = (error / FRAMES as f64).sqrt();
                println!(
                    "AAC hole {missing:?} at {start} side {side} ratios {before:.4} {inside:.4} {after:.4} recovery error {error:.5}"
                );
                assert!((0.75..1.25).contains(&before) && (0.75..1.25).contains(&after));
                if lost {
                    assert!(inside < 0.35);
                } else {
                    assert!((0.75..1.25).contains(&inside));
                }
                assert!(error < 0.05);
            }
        }
    }
    Ok(())
}
