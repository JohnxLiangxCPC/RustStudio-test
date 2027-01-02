//! Track one endpoint's sample rate relative to the 48 kHz project clock.
//! The timestamp must refer to the first frame, never packet arrival time.

use studio_media::SAMPLE_RATE;

/// Absolute bound on the correction applied to an input, in parts per million.
/// Raw rate windows may exceed it.
pub const MAX_PPM: f64 = 1000.0;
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

/// One accepted packet's corrected bounds and the mix cursor at delivery.
/// Every position in first..min(cursor, end) newly matched an underrun.
/// The late prefix can cover the entire packet. Any remaining positions
/// are not proof of later playback.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct LatePrefix {
    pub first: u64,
    pub cursor: u64,
    pub end: u64,
}

/// Mutually exclusive reasons for restarting an established input clock.
/// Counts describe the trigger, not how many samples the mix lost.
#[derive(Default, Debug, Clone, Copy, PartialEq, Eq)]
pub struct ClockResets {
    /// The source explicitly requested a new sequence, regardless of position.
    pub marked: u64,
    /// Unmarked start more than the tolerance past the prior packet end.
    pub forward: u64,
    /// Unmarked, advancing start too far inside the prior packet.
    pub overlap: u64,
    /// Packet spacing passed, but accumulated error exceeded the output tolerance.
    pub phase: u64,
}

impl ClockResets {
    pub fn total(self) -> u64 {
        self.marked + self.forward + self.overlap + self.phase
    }
}

/// Unsmoothed rates from completed, non-overlapping input clock windows.
/// Timestamp jitter and upstream resampling can affect these measurements.
#[derive(Default, Debug, Clone, Copy, PartialEq)]
pub struct RateStats {
    pub resets: ClockResets,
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
        let reset = if let Some((previous, expected)) = self.previous {
            // Classify only the first triggering condition. A marked restart
            // may also move backward, and a packet jump can violate both
            // spacing and output phase. Stale unmarked packets stay rejected.
            let resets = &mut self.stats.resets;
            if discontinuity {
                resets.marked += 1;
                true
            } else if first <= previous {
                return None;
            } else if first.abs_diff(expected) > TIMESTAMP_TOLERANCE {
                if first > expected {
                    resets.forward += 1;
                } else {
                    resets.overlap += 1;
                }
                true
            } else if expected_output.is_some_and(|next| first.abs_diff(next) > TIMESTAMP_TOLERANCE)
            {
                resets.phase += 1;
                true
            } else {
                false
            }
        } else {
            // Initializing an endpoint has no prior clock to interrupt.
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

/// Sample counts at the interpolator, before retention or mixer deadlines.
/// Added and removed frames are packet length changes, not capture gaps.
#[derive(Default, Debug, Clone, Copy, PartialEq, Eq)]
pub struct ResampleStats {
    pub output_frames: u64,
    pub added_frames: u64,
    pub removed_frames: u64,
    /// Accepted input frames whose combined phase and rate correction
    /// had to be clipped. Raw rate windows have their own limit counter.
    pub limited_input_frames: u64,
}

/// Count exact trailing zeros in the last received run. The common
/// stereo case only needs the last sample. For a silent side, combining
/// magnitudes in chunks avoids a branch per frame and ignores signed zero.
fn zero_suffix(samples: &[Stereo], side: usize) -> usize {
    if samples.last().is_some_and(|frame| frame[side] != 0.0) {
        return 0;
    }
    let mut rest = samples;
    while let Some((prefix, chunk)) = rest.split_last_chunk::<32>() {
        let bits = chunk
            .iter()
            .fold(0_u32, |acc, frame| acc | frame[side].to_bits());
        if bits & 0x7fff_ffff != 0 {
            break;
        }
        rest = prefix;
    }
    samples.len() - rest.len()
        + rest
            .iter()
            .rev()
            .take_while(|frame| frame[side] == 0.0)
            .count()
}

#[derive(Default)]
pub struct ClockedInput {
    clock: DeviceClock,
    resampling: ResampleStats,
    phase: Option<Phase>,
    first_skip: Option<std::ops::Range<u64>>,
    timeline: TimelineBuffer,
    next_read: Option<u64>,
    zero_tail: Option<[u16; 2]>,
}

impl ClockedInput {
    pub fn rate_stats(&self) -> RateStats {
        self.clock.rate_stats()
    }

    pub fn resample_stats(&self) -> ResampleStats {
        self.resampling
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

    /// Confirmed 50 ms recovery delay after this input's own longest mix gap.
    pub fn recovery_delay(&self) -> Option<u64> {
        self.timeline.recovery_delay()
    }

    /// Corrected positions delivered after their mix deadline, up to 200 ms behind.
    pub fn late_frames(&self) -> super::LateFrames {
        self.timeline.late_frames()
    }

    /// Push once and, for a traced delivery, locate a fully measured late
    /// prefix. A partial match, a wholly late packet or an on-time packet
    /// supplies no split. Rejected input retains the usual None result.
    pub fn push_with_late_prefix(
        &mut self,
        first: u64,
        samples: &[Stereo],
        discontinuity: bool,
    ) -> Option<(ClockReading, Option<LatePrefix>)> {
        let (reading, late) = self.push_with_late_delivery(first, samples, discontinuity)?;
        Some((reading, late.filter(|p| p.cursor < p.end)))
    }

    /// Include packets ending at or behind the consumed cursor. Require
    /// all corrected positions behind it to match newly observed misses,
    /// even when the packet extends beyond the retained history.
    pub fn push_with_late_delivery(
        &mut self,
        first: u64,
        samples: &[Stereo],
        discontinuity: bool,
    ) -> Option<(ClockReading, Option<LatePrefix>)> {
        let prior = self.corrected_end();
        let before = self.late_frames().total();
        let reading = self.push(first, samples, discontinuity)?;
        let cursor = self.timeline.consumed();
        // A continuous packet starts at the old interpolator end, even
        // when its raw timestamp differs by a few frames.
        let start = if reading.reset {
            first
        } else {
            prior.unwrap_or(first)
        };
        let late = self.corrected_end().and_then(|end| {
            let seen = cursor.min(end);
            (start < seen && self.late_frames().total() - before == seen - start).then_some(
                LatePrefix {
                    first: start,
                    cursor,
                    end,
                },
            )
        });
        Some((reading, late))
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
        let input = samples.len() as u64;
        let start = phase.next;
        if correction.abs() > MAX_PPM {
            self.resampling.limited_input_frames += input;
        }
        let step = 1.0 + correction.clamp(-MAX_PPM, MAX_PPM) / 1_000_000.0;
        // At exact unity and integer phase, every output is the current
        // sample. Advance the clock through the entire packet, even if the
        // mixer already consumed a prefix. Keep the tail for later drift.
        if step == 1.0 && phase.until == 1.0 {
            self.timeline.push(phase.next, samples);
            phase.next += input;
            self.resampling.output_frames += input;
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
        // The start belongs to the current sequence. A reset can skip
        // forward or rewind without adding or removing interpolated PCM.
        let output = phase.next - start;
        self.resampling.output_frames += output;
        self.resampling.added_frames += output.saturating_sub(input);
        self.resampling.removed_frames += input.saturating_sub(output);
        Some(reading)
    }

    /// Probe a failed push without consuming or changing the corrected timeline.
    /// Equal amplitudes alone cannot establish that two packets have the same origin.
    pub fn compare_rejected(
        &self,
        first: u64,
        samples: &[Stereo],
        counts: &mut super::RejectionStats,
    ) {
        self.timeline.compare_rejected(first, samples, counts);
    }

    /// Exclusive end of the current corrected output sequence. An earlier
    /// position can still be missing or expired. This is not a coverage count.
    pub fn corrected_end(&self) -> Option<u64> {
        self.phase.as_ref().map(|phase| phase.next)
    }

    /// Exclusive end of positions already passed by the mixer, including
    /// uncovered frames and any skipped prefix. Ring expiry is independent.
    pub fn consumed_until(&self) -> u64 {
        self.timeline.consumed()
    }

    /// Inspect the first unread mixer block after a read. Any partial block
    /// carried into the next picture already belongs to the mixer.
    pub fn unread_coverage(&self) -> Option<super::BlockCoverage> {
        self.timeline.unread_coverage()
    }

    /// Snapshot corrected positions without changing the resampler or mixer.
    pub fn peek_coverage(&self, first: u64) -> super::BlockCoverage {
        self.timeline.peek_coverage(first)
    }

    pub fn read_coverage(&mut self, first: u64, output: &mut MixBlock) -> super::BlockCoverage {
        let adjacent = self.next_read == Some(first);
        if !adjacent {
            self.zero_tail = None;
        }
        let continuous = self.gaps().current_frames == 0;
        let coverage = self.timeline.read_coverage(first, output);
        self.next_read = first.checked_add(FRAMES as u64);
        let received = coverage.received();
        if received != 0 {
            // Only the last contiguous run of present frames can precede
            // the final gap. Never include silence synthesized for a miss.
            let end = FRAMES - self.gaps().current_frames as usize;
            let start = if received == end {
                0
            } else {
                coverage
                    .missing_ranges()
                    .take_while(|gap| gap.end <= end)
                    .last()
                    .map_or(0, |gap| gap.end)
            };
            let previous = self.zero_tail.unwrap_or_default();
            self.zero_tail = Some(std::array::from_fn(|side| {
                let zeros = zero_suffix(&output[start..end], side);
                let carry = if continuous && zeros == end {
                    previous[side]
                } else {
                    0
                };
                (carry + zeros as u16).min(2400)
            }));
        }
        coverage
    }

    pub fn read(&mut self, first: u64, output: &mut MixBlock) -> usize {
        self.read_coverage(first, output).received()
    }

    /// Consecutive exact zeros per channel immediately before an ongoing
    /// gap, after resampling and before gain. Capped at 50 ms per side.
    /// None without an active gap or an adjacent observed signal.
    pub fn before_gap_zeros(&self) -> Option<[u16; 2]> {
        self.zero_tail.filter(|_| self.gaps().current_frames != 0)
    }
}

#[test]
fn late_prefix_tracks_the_corrected_packet_across_a_mix_boundary() {
    let mut input = ClockedInput::default();
    let mut out = [[0.0; 2]; FRAMES];
    let cursor = 1_200_000;
    let first = cursor - 10;
    input.push(first - 384, &[[0.1; 2]; 128], false).unwrap();
    input.read(cursor - 480, &mut out);
    let (reading, split) = input
        .push_with_late_prefix(first, &[[0.5; 2]; 128], false)
        .unwrap();
    assert!(reading.reset);
    assert_eq!(
        split,
        Some(LatePrefix {
            first,
            cursor,
            end: cursor + 118
        })
    );
    assert_eq!(input.late_frames().within_10ms, 10);
    assert_eq!(input.read(cursor, &mut out), 118);
    assert_eq!(out[..118], [[0.5; 2]; 118]);
    assert_eq!(out[118..], [[0.0; 2]; FRAMES - 118]);
}

#[test]
fn late_prefix_uses_interpolated_positions_and_excludes_unobserved_frames() {
    let mut input = ClockedInput::default();
    let mut out = [[0.0; 2]; FRAMES];
    input.push(0, &[[0.0; 2]; 470], false).unwrap();
    input.read(0, &mut out);
    let (reading, split) = input
        .push_with_late_prefix(472, &[[0.0; 2]; 128], false)
        .unwrap();
    assert!(!reading.reset);
    assert_eq!(
        split,
        Some(LatePrefix {
            first: 470,
            cursor: 480,
            end: 598
        })
    );
    assert!(input.push_with_late_prefix(472, &[], false).is_none());

    let mut partial = ClockedInput::default();
    partial.read(20, &mut out);
    // The first 20 positions were never requested.
    assert_eq!(
        partial
            .push_with_late_prefix(0, &[[0.0; 2]; 512], false)
            .unwrap()
            .1,
        None
    );
    assert_eq!(partial.late_frames().total(), 480);
}

#[test]
fn late_prefix_includes_whole_returns_only_with_complete_new_evidence() {
    let cursor = 1_201_920;
    let mut out = [[0.0; 2]; FRAMES];
    for first in [1_201_751, cursor - 128, cursor - 512] {
        let mut input = ClockedInput::default();
        input.read(cursor - 960, &mut out);
        input.read(cursor - 480, &mut out);
        let (_, late) = input
            .push_with_late_delivery(first, &[[0.5; 2]; 128], true)
            .unwrap();
        assert_eq!(
            late,
            Some(LatePrefix {
                first,
                cursor,
                end: first + 128,
            })
        );
        assert_eq!(input.late_frames().total(), 128);
        assert_eq!(input.read(cursor, &mut out), 0);
    }

    // The first frame has already been matched. Counting it a second
    // time would wrongly certify the whole overlapping packet.
    let mut input = ClockedInput::default();
    input.read(0, &mut out);
    input.push(0, &[[0.5; 2]; 129], true).unwrap();
    let (_, late) = input
        .push_with_late_delivery(128, &[[0.5; 2]; 128], true)
        .unwrap();
    assert_eq!(late, None);
    assert_eq!(input.late_frames().total(), 256);
}

#[test]
fn late_prefix_whole_delivery_uses_interpolation_and_respects_history() {
    let mut input = ClockedInput::default();
    let mut out = [[0.0; 2]; FRAMES];
    input.push(0, &[[0.0; 2]; 128], false).unwrap();
    input.read(0, &mut out);
    let (reading, late) = input
        .push_with_late_delivery(130, &[[0.0; 2]; 128], false)
        .unwrap();
    assert!(!reading.reset);
    assert_eq!(
        late,
        Some(LatePrefix {
            first: 128,
            cursor: 480,
            end: 256,
        })
    );

    let mut input = ClockedInput::default();
    for i in 0..21 {
        input.read(i * FRAMES as u64, &mut out);
    }
    let (_, late) = input
        .push_with_late_delivery(479, &[[0.5; 2]; 128], true)
        .unwrap();
    assert_eq!(late, None);
    assert_eq!(input.late_frames().total(), 127);
}

#[test]
fn late_prefix_needs_both_sides_of_the_consumed_cursor() {
    for first in [352, 480, 481] {
        let mut input = ClockedInput::default();
        let mut out = [[0.0; 2]; FRAMES];
        input.read(0, &mut out);
        assert_eq!(
            input
                .push_with_late_prefix(first, &[[0.0; 2]; 128], true)
                .unwrap()
                .1,
            None
        );
    }
}

#[test]
fn zero_suffix_finds_every_boundary_in_unaligned_runs() {
    let mut block = [[-0.0, 0.0]; FRAMES];
    for start in [0, 1, 13, 31, FRAMES - 1, FRAMES] {
        let samples = &mut block[start..];
        for side in 0..2 {
            assert_eq!(zero_suffix(samples, side), samples.len());
            for i in 0..samples.len() {
                samples[i][side] = -f32::from_bits(1);
                assert_eq!(zero_suffix(samples, side), samples.len() - i - 1);
                assert_eq!(zero_suffix(samples, 1 - side), samples.len());
                samples[i][side] = -0.0;
            }
        }
    }
}

#[test]
fn zero_tail_excludes_missing_frames_and_stops_at_recovery() {
    let mut input = ClockedInput::default();
    let mut block = [[0.0; 2]; FRAMES];
    input.read(0, &mut block);
    assert_eq!(input.before_gap_zeros(), None);
    input.timeline.push(480, &[[-0.0, 1.0]; 497]);
    input.timeline.push(977, &[[0.0; 2]; 3]);
    input.read(480, &mut block);
    assert_eq!(input.before_gap_zeros(), None);
    input.read_coverage(960, &mut block);
    assert_eq!(input.before_gap_zeros(), Some([500, 3]));
    input.read(1440, &mut block);
    assert_eq!(input.before_gap_zeros(), Some([500, 3]));
    input.timeline.push(1920, &[[0.0; 2]; FRAMES]);
    input.read(1920, &mut block);
    assert_eq!(input.before_gap_zeros(), None);
    input.timeline.push(2400, &[[0.0; 2]; 62]);
    input.timeline.push(2465, &[[0.00001, 0.0]; 7]);
    input.read(2400, &mut block);
    assert_eq!(input.before_gap_zeros(), Some([0, 7]));
    input.read(2881, &mut block);
    assert_eq!(input.before_gap_zeros(), None);
}

#[test]
fn zero_tail_caps_each_side_and_restarts_after_a_gap() {
    let mut input = ClockedInput::default();
    let mut block = [[0.0; 2]; FRAMES];
    input.push(0, &[[0.0; 2]; 2401], false).unwrap();
    for first in (0..2880).step_by(FRAMES) {
        input.read(first, &mut block);
    }
    assert_eq!(input.before_gap_zeros(), Some([2400; 2]));
    input.timeline.push(2880, &[[0.0; 2]; 2]);
    input.read(2880, &mut block);
    assert_eq!(input.before_gap_zeros(), Some([2; 2]));
    input.timeline.push(3360, &[[1.0; 2]]);
    input.read(3360, &mut block);
    assert_eq!(input.before_gap_zeros(), Some([0; 2]));
}

#[test]
fn rejection_comparison_respects_ring_wrap_holes_and_playout() {
    use super::RejectionStats;
    let mut input = ClockedInput::default();
    let mut counts = RejectionStats::default();
    let first = 9598;
    let pcm = [[0.0, 0.0], [1.0, 0.0], [0.0, 1.0], [1.0, 1.0]];
    input.push(first, &pcm, false).unwrap();
    let block = [[0.0; 2]; 7];
    assert!(input.push(first - 1, &block, false).is_none());
    input.compare_rejected(first - 1, &block, &mut counts);
    assert_eq!(
        counts,
        RejectionStats {
            holes: 1,
            beyond: 2,
            equal: 1,
            left_differs: 1,
            right_differs: 1,
            both_differ: 1,
            ..Default::default()
        }
    );
    let mut output = [[0.0; 2]; FRAMES];
    assert_eq!(input.read(first, &mut output), 4);
    assert_eq!(output[..4], pcm);
    input.compare_rejected(first, &pcm, &mut counts);
    assert_eq!(counts.consumed, 4);
    assert_eq!(input.gaps().underrun, FRAMES as u64 - 4);
    assert_eq!(input.rate_stats().accepted_frames(), 4);
}

#[test]
fn rejection_comparison_never_reads_slots_from_a_different_lap_or_reset() {
    let mut input = ClockedInput::default();
    let mut counts = super::RejectionStats::default();
    let pcm = [[0.5; 2]; 4];
    input.push(0, &pcm, false).unwrap();
    input.push(9600, &pcm, false).unwrap();
    input.compare_rejected(0, &pcm, &mut counts);
    assert_eq!(counts.expired, 4);
    input.push(0, &pcm[..2], true).unwrap();
    input.compare_rejected(0, &pcm, &mut counts);
    input.compare_rejected(u64::MAX, &pcm, &mut counts);
    assert_eq!((counts.equal, counts.beyond), (2, 6));
}
