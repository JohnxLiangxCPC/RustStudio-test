//! Replay short mixer holes at known positions through the Linux recording codec.
use super::{AacInput, decode_fixture};
use crate::adts;
use std::f64::consts::TAU;
use std::io::{self, Write};
use std::ops::Range;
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

fn encode(missing: [bool; 2], gaps: &[Range<usize>]) -> io::Result<Vec<Vec<u8>>> {
    let mut packets = Vec::new();
    let mut codec = AacEncoder::open()?;
    let mut input = AacInput::default();
    let mut send = |block: &[Stereo; AAC_FRAMES]| {
        let bytes = codec.encode(block)?;
        packets.push(bytes);
        Ok(())
    };
    for base in (0..LENGTH).step_by(FRAMES) {
        let block: [Stereo; FRAMES] = std::array::from_fn(|i| {
            let at = base + i;
            let gap = gaps.iter().any(|range| range.contains(&at));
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
    assert_eq!(packets.len(), (LENGTH + AAC_DELAY).div_ceil(AAC_FRAMES));
    Ok(packets)
}

fn decode(packets: &[Vec<u8>], first: usize) -> io::Result<Vec<Stereo>> {
    let mut file = tempfile::NamedTempFile::new()?;
    for bytes in &packets[first..] {
        file.write_all(&adts::header(bytes.len())?)?;
        file.write_all(bytes)?;
    }
    // Trim whole access units from the expected length, leaving the original
    // encoder delay and final padding in the total exactly once.
    decode_fixture(file.path(), LENGTH - first * AAC_FRAMES)
}

fn run(missing: [bool; 2]) -> io::Result<Vec<Stereo>> {
    let gaps = STARTS.map(|start| start..start + WIDTH);
    decode(&encode(missing, &gaps)?, 0)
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

#[test]
#[ignore = "requires GStreamer VisualOn AAC and FFmpeg"]
fn recover_at_the_first_aac_cut_with_the_original_packet_history() -> io::Result<()> {
    let cut = (SAMPLE_RATE as usize).next_multiple_of(AAC_FRAMES);
    let at = cut - AAC_DELAY;
    assert_eq!(at, 46_528);
    // The first case reproduces a measured recovery 276 frames into the
    // second segment. The second straddles the same cut by a single period.
    for gap in [44_244..46_804, at - WIDTH / 2..at + WIDTH / 2] {
        let packets = encode([true; 2], std::slice::from_ref(&gap))?;
        let reference = decode(&packets, 0)?;
        let start = gap.end + AAC_DELAY;
        let baseline = &reference[start..start + WIDTH];
        for history in 0..=3 {
            let first = cut / AAC_FRAMES - history;
            let restarted = decode(&packets, first)?;
            let suffix = &restarted[history * AAC_FRAMES..];
            assert_eq!(suffix.len(), reference.len() - cut);
            let recovered = &suffix[start - cut..start - cut + WIDTH];
            for side in 0..2 {
                let level = rms(baseline, side);
                assert!(level > 0.1);
                let ratio = rms(recovered, side) / level;
                let error = baseline
                    .iter()
                    .zip(recovered)
                    .map(|(a, b)| (a[side] - b[side]).abs())
                    .fold(0.0_f32, f32::max);
                assert!(ratio.is_finite());
                println!(
                    "AAC restart end {} history {history} side {side} ratio {ratio:.6} peak {error:.7}",
                    gap.end
                );
                if history == 3 {
                    assert!((0.95..1.05).contains(&ratio));
                    assert!(error < 0.01);
                }
            }
        }
    }
    Ok(())
}
