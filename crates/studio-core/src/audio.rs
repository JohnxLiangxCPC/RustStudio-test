//! Fixed 10 ms mixer. The caller aligns device blocks to the project clock.
//! No allocation, I/O, locking or device selection on the mixing path.

use studio_media::{
    SAMPLE_RATE, Stereo,
    frame::{AudioBlock, Layout},
};

pub const FRAMES: usize = (SAMPLE_RATE / 100) as usize;
pub type MixBlock = [Stereo; FRAMES];

#[derive(Clone, Copy, Debug, Default, PartialEq)]
pub struct Levels {
    pub peak: f32,
    pub rms: f32,
}

#[derive(Clone, Copy, Debug, Default)]
pub struct Meter {
    pub levels: Levels,
    pub discontinuity: bool,
}

#[derive(Default)]
pub struct Source {
    previous: Option<Tail>,
}

struct Tail {
    next_sample: u64,
    rate: u32,
    layout: Layout,
    last: Stereo,
}

#[derive(Debug, PartialEq, Eq)]
pub enum MixError {
    InvalidGain,
    UnsupportedRate,
    InvalidLength,
    InvalidSamples,
}

// Fold a known speaker order before resampling. The centre feeds both
// channels at -3 dB. Split the surround power between back and side for
// 7.1. Omit LFE and normalize each row for coherent full-scale input.
fn stereo_frame(layout: Layout, data: &[f32], index: usize) -> Stereo {
    use std::f32::consts::FRAC_1_SQRT_2 as C;
    let frame = &data[index * layout.channels()..];
    match layout {
        Layout::Mono => [frame[0]; 2],
        Layout::Stereo => [frame[0], frame[1]],
        Layout::Surround51 => {
            std::array::from_fn(|ch| (frame[ch] + C * (frame[2] + frame[4 + ch])) / (1.0 + 2.0 * C))
        }
        Layout::Surround71 => std::array::from_fn(|ch| {
            (frame[ch] + C * frame[2] + 0.5 * (frame[4 + ch] + frame[6 + ch])) / (2.0 + C)
        }),
    }
}

// Accumulate independent sums of squares so the common stereo path can
// process several samples together. Keep gain and output addition in f32,
// and convert each post-gain value to f64 before squaring.
fn add_stereo(mix: &mut MixBlock, samples: &[f32], gain: f32) -> f64 {
    const LANES: usize = 8;
    const { assert!((FRAMES * 2).is_multiple_of(LANES)) };
    let mut sums = [0.0; LANES];
    let (outputs, _) = mix.as_flattened_mut().as_chunks_mut::<LANES>();
    let (inputs, _) = samples.as_chunks::<LANES>();
    for (output, input) in outputs.iter_mut().zip(inputs) {
        for i in 0..LANES {
            let value = input[i] * gain;
            output[i] += value;
            sums[i] += f64::from(value).powi(2);
        }
    }
    sums.iter().sum()
}

impl Source {
    /// Add a single aligned source to an initially silent or partially mixed block.
    /// Missing blocks contribute silence and invalidate interpolation history.
    /// Gain is linear. Zero mutes the source without stopping its clock.
    pub fn add(
        &mut self,
        input: Option<AudioBlock<'_>>,
        gain: f32,
        mix: &mut MixBlock,
    ) -> Result<Meter, MixError> {
        let previous = self.previous.take();
        let Some(input) = input else {
            return Ok(Meter {
                discontinuity: true,
                ..Meter::default()
            });
        };
        if !gain.is_finite() || gain < 0.0 {
            return Err(MixError::InvalidGain);
        }
        let rate = input.sample_rate.get();
        if !matches!(rate, 44_100 | 48_000) {
            return Err(MixError::UnsupportedRate);
        }
        if input.frames() != (rate / 100) as usize {
            return Err(MixError::InvalidLength);
        }
        let next_sample = input
            .first_sample
            .checked_add(input.frames() as u64)
            .ok_or(MixError::InvalidLength)?;
        // Nonnegative IEEE-754 magnitudes sort like unsigned integers.
        // Infinity and every NaN sort above 1.0, even on muted channels.
        let peak_bits = input
            .samples()
            .iter()
            .map(|s| s.abs().to_bits())
            .max()
            .unwrap_or(0);
        if peak_bits > 1.0_f32.to_bits() {
            return Err(MixError::InvalidSamples);
        }
        let layout = input.layout();
        let at = |index| stereo_frame(layout, input.samples(), index);
        let tail = previous.filter(|p| {
            p.next_sample == input.first_sample && p.rate == rate && p.layout == layout
        });
        let mut meter = Meter {
            discontinuity: tail.is_none(),
            ..Meter::default()
        };
        self.previous = Some(Tail {
            next_sample,
            rate,
            layout,
            last: at(input.frames() - 1),
        });
        // Muted sources still validate input and advance history so the
        // next audible block sees the correct phase and discontinuity.
        if gain == 0.0 {
            return Ok(meter);
        }
        // At the project rate, mono duplication and a nonnegative gain
        // preserve the ordering of magnitudes. Other paths must meter
        // after downmixing or interpolation.
        let direct = rate == SAMPLE_RATE && matches!(layout, Layout::Mono | Layout::Stereo);
        if direct {
            meter.levels.peak = f32::from_bits(peak_bits) * gain;
        }
        let mut squares = 0.0_f64;
        let mut add = |output: &mut f32, sample: f32| {
            let value = sample * gain;
            *output += value;
            if !direct {
                meter.levels.peak = meter.levels.peak.max(value.abs());
            }
            squares += f64::from(value).powi(2);
        };
        if rate == SAMPLE_RATE && layout == Layout::Stereo {
            squares = add_stereo(mix, input.samples(), gain);
        } else if rate == SAMPLE_RATE && layout == Layout::Mono {
            for (output, &sample) in mix.iter_mut().zip(input.samples()) {
                add(&mut output[0], sample);
                add(&mut output[1], sample);
            }
        } else if rate == SAMPLE_RATE {
            for (i, output) in mix.iter_mut().enumerate() {
                let [left, right] = at(i);
                add(&mut output[0], left);
                add(&mut output[1], right);
            }
        } else {
            for (i, output) in mix.iter_mut().enumerate() {
                // Anchor each block at its last sample. The first interpolation
                // may use the previous block, never a sample from a future block.
                let position = (i + 1) * input.frames();
                let index = position / FRAMES;
                let fraction = (position % FRAMES) as f32 / FRAMES as f32;
                let left = if index == 0 {
                    tail.as_ref().map_or_else(|| at(0), |p| p.last)
                } else {
                    at(index - 1)
                };
                let right = if fraction == 0.0 { left } else { at(index) };
                for channel in 0..2 {
                    add(
                        &mut output[channel],
                        left[channel] + (right[channel] - left[channel]) * fraction,
                    );
                }
            }
        }
        meter.levels.rms = (squares / (FRAMES * 2) as f64).sqrt() as f32;
        Ok(meter)
    }
}

/// Apply the master hard limit after summing all sources.
pub fn limit(mix: &mut MixBlock) {
    clamp_samples(mix);
}

fn clamp_samples(mix: &mut [Stereo]) {
    for sample in mix.as_flattened_mut() {
        *sample = sample.clamp(-1.0, 1.0);
    }
}

/// Overloaded stereo frames and the zero-based position of the first one.
/// A frame counts once even if both channels clipped.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Clipping {
    pub first: u64,
    pub frames: u64,
}

/// Limit exactly the PCM selected for output, excluding any lookahead.
pub fn limit_interval(mix: &mut [Stereo]) -> Option<Clipping> {
    let clipped = |s: &Stereo| s[0].abs() > 1.0 || s[1].abs() > 1.0;
    // Most output intervals are already within range. Check both lanes
    // in batches so the compiler can vectorize the scan, then locate the
    // exact first overload in just the first affected batch.
    const BATCH: usize = 128;
    let first = mix.chunks(BATCH).enumerate().find_map(|(i, chunk)| {
        let any = chunk
            .as_flattened()
            .iter()
            .fold(false, |over, s| over | (s.abs() > 1.0));
        if any {
            chunk.iter().position(clipped).map(|j| i * BATCH + j)
        } else {
            None
        }
    })?;
    let frames = 1 + mix[first + 1..].iter().filter(|s| clipped(s)).count();
    clamp_samples(&mut mix[first..]);
    Some(Clipping {
        first: first as u64,
        frames: frames as u64,
    })
}

mod timeline;
pub use timeline::{
    BlockCoverage, GapBreakdown, GapState, GapStats, InterruptionStats, LateFrames, LossWindow,
    RecentLoss, RecoveredWait, RejectionStats, SharedGaps, SharedLoss, SharedRead, SharedRecovery,
    TimelineBuffer,
};

mod clock;
pub use clock::{
    ClockReading, ClockResets, ClockedInput, DeviceClock, LatePrefix,
    MAX_PPM as MAX_CLOCK_CORRECTION_PPM, RateStats, ResampleStats, TIMESTAMP_TOLERANCE,
};
