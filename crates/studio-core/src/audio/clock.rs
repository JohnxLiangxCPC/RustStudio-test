//! Track one endpoint's sample rate relative to the 48 kHz project clock.
//! The timestamp must refer to the first frame, never packet arrival time.

use studio_media::SAMPLE_RATE;

pub(super) const MAX_PPM: f64 = 1000.0;
/// Differences up to two milliseconds can be handled by drift correction.
pub const TIMESTAMP_TOLERANCE: u64 = SAMPLE_RATE as u64 / 500;

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct ClockReading {
    /// Positive when the device produces more than 48,000 frames per second.
    /// None until at least one second of contiguous input is available.
    pub rate_ppm: Option<f64>,
    /// Start a new interpolation history for this packet.
    pub reset: bool,
}

/// Unsmoothed rates from completed, non-overlapping input clock windows.
/// Timestamp jitter and upstream resampling can affect these measurements.
#[derive(Default, Debug, Clone, Copy, PartialEq)]
pub struct RateStats {
    pub windows: u64,
    /// Accepted frames in completed rate windows.
    pub input_frames: u64,
    /// Accepted frames excluded from rate estimation by a reset. These
    /// samples may still have contributed to the mix.
    pub interrupted_frames: u64,
    /// Accepted frames waiting for the next window endpoint.
    pub pending_frames: u64,
    pub elapsed_ticks: u64,
    pub outside_limit: u64,
    pub min_ppm: Option<f64>,
    pub max_ppm: Option<f64>,
}

impl RateStats {
    /// All accepted input frames, independent of how many windows closed.
    pub fn accepted_frames(self) -> u64 {
        self.input_frames + self.interrupted_frames + self.pending_frames
    }

    fn record(&mut self, frames: u64, ticks: u64) -> f64 {
        let raw = (frames as f64 - ticks as f64) * 1_000_000.0 / ticks as f64;
        self.windows += 1;
        self.input_frames += frames;
        self.elapsed_ticks += ticks;
        self.outside_limit += u64::from(raw.abs() > MAX_PPM);
        self.min_ppm = Some(self.min_ppm.map_or(raw, |previous| previous.min(raw)));
        self.max_ppm = Some(self.max_ppm.map_or(raw, |previous| previous.max(raw)));
        raw
    }

    /// Weight each interval by elapsed project ticks, irrespective of packet size.
    pub fn mean_ppm(self) -> Option<f64> {
        (self.elapsed_ticks != 0).then(|| {
            let difference = i128::from(self.input_frames) - i128::from(self.elapsed_ticks);
            difference as f64 * 1_000_000.0 / self.elapsed_ticks as f64
        })
    }
}

#[derive(Default)]
pub struct DeviceClock {
    previous: Option<(u64, u64)>,
    anchor: u64,
    estimate: Option<f64>,
    stats: RateStats,
}

impl DeviceClock {
    pub fn rate_stats(&self) -> RateStats {
        self.stats
    }

    /// Ignore empty, oversized and late packets. A reported discontinuity
    /// explicitly begins a new sequence, even if its timestamp moved backward.
    pub fn observe(
        &mut self,
        first: u64,
        frames: usize,
        discontinuity: bool,
    ) -> Option<ClockReading> {
        self.observe_with_phase(first, frames, discontinuity, None)
    }

    fn observe_with_phase(
        &mut self,
        first: u64,
        frames: usize,
        discontinuity: bool,
        expected_output: Option<u64>,
    ) -> Option<ClockReading> {
        if frames == 0 || frames > SAMPLE_RATE as usize / 5 {
            return None;
        }
        let end = first.checked_add(frames as u64)?;
        let reset = if discontinuity {
            true
        } else if let Some((previous, expected)) = self.previous {
            if first <= previous {
                return None;
            }
            // Check phase before completing a rate window. Preserve the
            // rejection of stale packets even when the phase is far away.
            first.abs_diff(expected) > TIMESTAMP_TOLERANCE
                || expected_output.is_some_and(|next| first.abs_diff(next) > TIMESTAMP_TOLERANCE)
        } else {
            true
        };
        if reset {
            self.stats.interrupted_frames += self.stats.pending_frames;
            self.anchor = first;
            self.estimate = None;
            self.stats.pending_frames = 0;
        } else if self.stats.pending_frames >= u64::from(SAMPLE_RATE) {
            // Compare differences of integer timestamps, preserving precision
            // even when the absolute system uptime is very large.
            let ppm = self
                .stats
                .record(self.stats.pending_frames, first - self.anchor)
                .clamp(-MAX_PPM, MAX_PPM);
            self.estimate = Some(self.estimate.map_or(ppm, |old| old + (ppm - old) / 4.0));
            self.anchor = first;
            self.stats.pending_frames = 0;
        }
        self.previous = Some((first, end));
        self.stats.pending_frames += frames as u64;
        Some(ClockReading {
            rate_ppm: self.estimate,
            reset,
        })
    }
}

use super::{FRAMES, MixBlock, TimelineBuffer};
use studio_media::Stereo;

/// State at the last input sample. The next integer project sample lies
/// 'until' project ticks after that input. Keeping this offset local avoids
/// converting absolute timestamps to floating point.
struct Phase {
    previous: Stereo,
    until: f64,
    next: u64,
}

#[derive(Default)]
pub struct ClockedInput {
    clock: DeviceClock,
    phase: Option<Phase>,
    first_skip: Option<std::ops::Range<u64>>,
    timeline: TimelineBuffer,
}

impl ClockedInput {
    pub fn rate_stats(&self) -> RateStats {
        self.clock.rate_stats()
    }

    /// First forward jump between the end of corrected PCM and a new
    /// interpolation sequence. This may precede the first requested mix.
    pub fn first_skip(&self) -> Option<std::ops::Range<u64>> {
        self.first_skip.clone()
    }

    /// Missing runs after clock correction, measured on the output timeline.
    pub fn gaps(&self) -> super::GapStats {
        self.timeline.gaps()
    }

    /// Corrected positions delivered after their mix deadline, up to 200 ms behind.
    pub fn late_frames(&self) -> super::LateFrames {
        self.timeline.late_frames()
    }

    /// Map continuous normalized stereo packets onto the project grid. The
    /// fixed scratch block and bounded timeline are independent of duration.
    /// Callers should supply a dedicated instance per selected device.
    pub fn push(
        &mut self,
        first: u64,
        samples: &[Stereo],
        discontinuity: bool,
    ) -> Option<ClockReading> {
        // Reserve space for one maximum packet plus phase error and correction.
        first.checked_add(u64::from(SAMPLE_RATE))?;
        let previous_end = self.phase.as_ref().map(|phase| phase.next);
        let reading =
            self.clock
                .observe_with_phase(first, samples.len(), discontinuity, previous_end)?;
        if reading.reset {
            self.phase = None;
            // The first packet after a reset is always copied at unity.
            // An older, longer packet must not play out after its replacement.
            self.timeline.truncate_after(first + samples.len() as u64);
        }
        if reading.reset
            && let Some(end) = previous_end
            && first > end
        {
            self.first_skip.get_or_insert(end..first);
        }
        let phase = self.phase.get_or_insert_with(|| Phase {
            previous: samples[0],
            until: 1.0,
            next: first,
        });
        // Correct residual phase over about one second. Limit rate and phase
        // together so a noisy stamp cannot force a sudden insertion or drop.
        let error = (i128::from(first) - i128::from(phase.next)) as f64 + phase.until - 1.0;
        let correction =
            error * 1_000_000.0 / f64::from(SAMPLE_RATE) - reading.rate_ppm.unwrap_or(0.0);
        let step = 1.0 + correction.clamp(-MAX_PPM, MAX_PPM) / 1_000_000.0;
        // At exact unity and integer phase, every output is the current
        // sample. Advance the clock through the entire packet, even if the
        // mixer already consumed a prefix. Keep the tail for later drift.
        if step == 1.0 && phase.until == 1.0 {
            self.timeline.push(phase.next, samples);
            phase.next += samples.len() as u64;
            phase.previous = samples[samples.len() - 1];
            return Some(reading);
        }
        let mut block = [[0.0; 2]; FRAMES];
        let mut used = 0;
        for &sample in samples {
            while phase.until <= step {
                let weight = (phase.until / step) as f32;
                block[used] = std::array::from_fn(|i| {
                    phase.previous[i] * (1.0 - weight) + sample[i] * weight
                });
                used += 1;
                if used == FRAMES {
                    self.timeline.push(phase.next, &block);
                    phase.next += FRAMES as u64;
                    used = 0;
                }
                phase.until += 1.0;
            }
            phase.until -= step;
            phase.previous = sample;
        }
        if used > 0 {
            self.timeline.push(phase.next, &block[..used]);
            phase.next += used as u64;
        }
        Some(reading)
    }

    pub fn read_coverage(&mut self, first: u64, output: &mut MixBlock) -> super::BlockCoverage {
        self.timeline.read_coverage(first, output)
    }

    pub fn read(&mut self, first: u64, output: &mut MixBlock) -> usize {
        self.timeline.read(first, output)
    }
}
