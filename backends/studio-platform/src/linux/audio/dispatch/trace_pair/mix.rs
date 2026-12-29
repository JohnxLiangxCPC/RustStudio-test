//! Private, delivery-driven mix. Never send the generated PCM to the observer.
mod aac;
use super::deadline::{self, Delivery};
use std::num::NonZeroU32;
use studio_core::audio::{ClockedInput, FRAMES, SharedGaps, Source, limit};
use studio_media::{
    SAMPLE_RATE, Stereo,
    frame::{AudioBlock, Layout, Timestamp},
};

#[derive(Default)]
pub(super) struct Mix {
    inputs: [ClockedInput; 2],
    tracks: [Vec<Delivery>; 2],
    sources: [Source; 2],
    starts: [Option<u64>; 2],
    next: Option<u64>,
    frames: u64,
    missing: [u64; 2],
    losses: [Vec<std::ops::Range<u64>>; 2],
    shared: SharedGaps,
    both: u64,
    audible: [bool; 2],
    nonzero: bool,
    skipped: u64,
    generated: Option<Vec<Stereo>>,
}

impl Mix {
    pub(super) fn private_trial() -> Self {
        Self {
            generated: (std::env::var("RUSTSTUDIO_PRIVATE_MIX_AAC").as_deref() == Ok("1"))
                .then(|| Vec::with_capacity(4 * SAMPLE_RATE as usize)),
            ..Self::default()
        }
    }

    pub(super) fn push(
        &mut self,
        input: usize,
        first: u64,
        samples: &[Stereo],
        discontinuity: bool,
        skip: bool,
    ) {
        if skip {
            self.skipped += samples.len() as u64;
            return;
        }
        self.tracks[input].push(Delivery {
            at: std::time::Duration::from_nanos(crate::linux::audio::GraphTime::monotonic_ns()),
            first,
            len: samples.len(),
            reset: discontinuity,
        });
        self.inputs[input]
            .push(first, samples, discontinuity)
            .expect("generated packet");
        self.starts[input].get_or_insert(first);
    }

    pub(super) fn drain(&mut self) {
        let [Some(a), Some(b)] = self.starts else {
            return;
        };
        // Wait until both corrected ends have advanced through this block.
        // An internal hole still counts, the unobserved tail never does.
        let stop = self
            .inputs
            .iter()
            .map(|input| input.corrected_end().unwrap())
            .min()
            .unwrap();
        let mut first = *self.next.get_or_insert(a.max(b));
        let rate = NonZeroU32::new(SAMPLE_RATE).unwrap();
        while first + FRAMES as u64 <= stop {
            let pts = Timestamp {
                ticks: first.try_into().unwrap(),
                ticks_per_second: rate,
            };
            let mut pcm = [[[0.0; 2]; FRAMES]; 2];
            let mut mix = [[0.0; 2]; FRAMES];
            let coverage: [_; 2] = std::array::from_fn(|i| {
                let mask = self.inputs[i].read_coverage(first, &mut pcm[i]);
                self.missing[i] += (FRAMES - mask.received()) as u64;
                for j in mask.missing_offsets() {
                    assert_eq!(pcm[i][j], [0.0; 2]);
                    let pos = first + j as u64;
                    if let Some(run) = self.losses[i].last_mut()
                        && run.end == pos
                    {
                        run.end += 1;
                    } else {
                        self.losses[i].push(pos..pos + 1);
                    }
                }
                let block = if mask.received() > 0 {
                    AudioBlock::new(first, pts, rate, Layout::Stereo, pcm[i].as_flattened())
                } else {
                    None
                };
                let meter = self.sources[i].add(block, 0.5, &mut mix).unwrap();
                self.audible[i] |= meter.levels.peak > 0.0;
                mask
            });
            self.both += self.shared.observe(&coverage[0], &coverage[1]).unwrap() as u64;
            limit(&mut mix);
            if let Some(generated) = &mut self.generated {
                generated.extend_from_slice(&mix);
            }
            for (j, sample) in mix.iter().enumerate() {
                for (channel, value) in sample.iter().enumerate() {
                    let expected = (pcm[0][j][channel] + pcm[1][j][channel]) * 0.5;
                    assert!((*value - expected).abs() <= f32::EPSILON);
                    self.nonzero |= *value != 0.0;
                }
            }
            first += FRAMES as u64;
            self.frames += FRAMES as u64;
        }
        self.next = Some(first);
    }

    pub(super) fn report(&self, control: bool) {
        if let Some(samples) = &self.generated {
            assert_eq!(samples.len() as u64, self.frames);
            if std::env::var("RUSTSTUDIO_PRIVATE_CHANNELS").as_deref() == Ok("1") {
                let (blocks, remainder) = samples.as_chunks::<FRAMES>();
                assert!(remainder.is_empty(), "incomplete reference block");
                for (index, block) in blocks.iter().enumerate() {
                    let [sl, sr] = tone(block, 600.0);
                    let [ml, mr] = tone(block, 1600.0);
                    println!("channel-mix {index} {sl} {sr} {ml} {mr}");
                }
            }
            aac::report(
                samples,
                self.next.unwrap() - self.frames,
                self.shared.longest(),
            );
        }
        deadline::report(&self.tracks, control);
        assert!(self.frames > 96000 && self.audible == [true; 2] && self.nonzero);
        // Local observer only. Never publish absolute sample positions.
        println!("mix-start {}", self.next.unwrap() - self.frames);
        for (name, runs) in ["system", "microphone"].into_iter().zip(&self.losses) {
            for run in runs {
                println!("mix-gap {name} {} {}", run.start, run.end);
            }
        }
        let recovery = self.shared.recovery().and_then(|r| r.both);
        println!(
            "mix {} {} {} {} {} {}",
            self.frames,
            self.missing[0],
            self.missing[1],
            self.both,
            self.skipped,
            recovery.map_or_else(|| "-".to_owned(), |n| n.to_string())
        );
    }
}

#[test]
fn mix_excludes_leading_skew_and_counts_only_the_intersection() {
    let mut mix = Mix::default();
    let block = [[0.5, -0.25]; FRAMES];
    for n in 0..10 {
        let first = n * FRAMES as u64;
        mix.push(0, first, &block, false, n == 2 || n == 3);
        if n != 0 {
            mix.push(1, first, &block, false, n == 3 || n == 4);
        }
        mix.drain();
    }
    assert_eq!(mix.frames, 9 * FRAMES as u64);
    assert_eq!(mix.missing, [2 * FRAMES as u64; 2]);
    assert_eq!(mix.both, FRAMES as u64);
    assert_eq!(mix.losses[0].len(), 1);
    assert_eq!(mix.losses[0][0], 960..1920);
    assert_eq!(mix.losses[1].len(), 1);
    assert_eq!(mix.losses[1][0], 1440..2400);
    assert_eq!(mix.shared.recovery().unwrap().both, Some(FRAMES as u64));
}

/// Post-capture only. Return per-speaker Hann amplitudes in millionths
/// for the two generated test frequencies, never the input samples.
fn tone(block: &[Stereo; FRAMES], hz: f64) -> [u32; 2] {
    use std::f64::consts::TAU;
    let mut bins = [[0.0_f64; 2]; 2];
    for (i, frame) in block.iter().enumerate() {
        let phase = TAU * i as f64 / FRAMES as f64;
        let weight = 1.0 - phase.cos();
        let (sin, cos) = (TAU * hz * i as f64 / f64::from(SAMPLE_RATE)).sin_cos();
        for (pair, sample) in bins.iter_mut().zip(frame) {
            let value = f64::from(*sample) * weight;
            pair[0] += value * sin;
            pair[1] += value * cos;
        }
    }
    bins.map(|[a, b]| (a.hypot(b) * 2e6 / FRAMES as f64).round() as u32)
}

#[test]
fn independent_speakers_and_frequencies() {
    let block: [Stereo; FRAMES] = std::array::from_fn(|i| {
        let t = std::f64::consts::TAU * i as f64 / f64::from(SAMPLE_RATE);
        [
            (0.125 * (600.0 * t).cos()) as f32,
            (0.25 * (1600.0 * t).sin()) as f32,
        ]
    });
    assert_eq!(tone(&block, 600.0), [125000, 0]);
    assert_eq!(tone(&block, 1600.0), [0, 250000]);
}
