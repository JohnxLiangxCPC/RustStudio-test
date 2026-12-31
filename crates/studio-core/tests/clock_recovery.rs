//! Replay corrected input loss on independent clocks. No time sleeps or devices.
use std::ops::Range;
use studio_core::audio::{ClockedInput, FRAMES, SharedGaps, Source, limit};
use studio_media::frame::{AudioBlock, Layout, Timestamp};

const HZ: u64 = 48_000;
const SCALE: u64 = 1_000_000;
const PULSE: u64 = 30_000;

fn interruptions(channel: usize, seconds: u64) -> Vec<Range<u64>> {
    let mut spans = Vec::new();
    for base in (0..seconds).step_by(600) {
        let at = |second| (base + second) * HZ;
        // Three short jumps at measured mix positions within a two-second take.
        for offset in [42_421, 61_621, 64_821] {
            let start = at(3) + offset;
            spans.push(start..start + 128);
        }
        // Separate unilateral gaps, followed by staggered loss and recovery.
        let start = at(7 + channel as u64);
        spans.push(start..start + 512);
        let start = at(10) + channel as u64 * 480;
        spans.push(start..start + 2560);
    }
    spans
}

// A pair of omitted packets at each reachable 32-frame phase of a 480-frame
// mix block. Leave the marker pulse intact and repeat once per minute.
fn paired_losses(period: u64, seconds: u64) -> Vec<Range<u64>> {
    assert!(matches!(period, 128 | 256));
    let mut spans = Vec::new();
    for base in (0..seconds).step_by(60) {
        for i in 0..15 {
            let first = (base + 2 * i) * HZ + 8192 + i * period;
            if first + 2 * period <= seconds * HZ {
                spans.push(first..first + 2 * period);
            }
        }
    }
    spans
}

struct Input {
    fixed_period: Option<u64>,
    rate: u64,
    next: u64,
    gaps: Vec<Range<u64>>,
    index: usize,
    clock: ClockedInput,
    source: Source,
}

impl Input {
    fn enqueue(&mut self, channel: usize, until: u64) {
        let rate = self.rate;
        let stamp = |n| n * SCALE / rate;
        let sample = |t: u64| (t * rate).div_ceil(SCALE);
        while stamp(self.next) < until {
            let skipped = self
                .gaps
                .get(self.index)
                .filter(|g| sample(g.start) == self.next);
            let marked =
                self.fixed_period.is_none() && skipped.is_some_and(|g| g.end - g.start > 128);
            if let Some(gap) = skipped {
                self.next = sample(gap.end);
                self.index += 1;
            }
            let first = stamp(self.next);
            let size = self
                .fixed_period
                .unwrap_or([128, 512, 256][(first / (6 * HZ) % 3) as usize]);
            let count = self
                .gaps
                .get(self.index)
                .map_or(size, |g| size.min(sample(g.start) - self.next));
            let mut pcm = [[0.0; 2]; 512];
            for frame in &mut pcm[..count as usize] {
                let position = stamp(self.next) % HZ;
                frame[channel] = if (PULSE..PULSE + 480).contains(&position) {
                    0.625
                } else {
                    0.125
                };
                self.next += 1;
            }
            let reading = self
                .clock
                .push(first, &pcm[..count as usize], marked)
                .unwrap();
            assert_eq!(
                reading.reset,
                first == 0 || skipped.is_some(),
                "unexpected reset at {first}"
            );
            if reading.reset {
                assert!(reading.rate_ppm.is_none());
            }
        }
    }
}

// Each group has a clean control, a damaged pulse and a clean recovery.
fn pulse_losses(period: u64, seconds: u64) -> Vec<Range<u64>> {
    assert!(matches!(period, 128 | 256));
    assert!(seconds.is_multiple_of(9));
    (1..seconds)
        .step_by(3)
        .enumerate()
        .map(|(i, second)| {
            let pulse = second * HZ + PULSE;
            let start = match i % 3 {
                0 => pulse + 128 - 2 * period, // Remove the leading edge.
                1 => pulse + 240 - period,     // Split or erase the entire marker.
                _ => pulse + 352,              // Remove the trailing edge.
            };
            start..start + 2 * period
        })
        .collect()
}

// Check every surviving fragment before excluding damaged seconds from
// the skew measurement. A split pulse must not displace all later pairs.
fn verify_damaged_pulses(period: u64, seconds: u64, spans: &[Range<u64>], losses: &[Range<u64>]) {
    let mut actual = spans.iter();
    let mut peak = 0;
    let mut fragments = 0;
    for second in 0..seconds {
        let start = second * HZ + PULSE;
        let end = start + 480;
        let hit = second % 3 == 1;
        let gap = if hit {
            losses[(second / 3) as usize].clone()
        } else {
            end..end
        };
        for expected in [start..gap.start.min(end), gap.end.max(start)..end] {
            if expected.is_empty() {
                continue;
            }
            let found = actual.next().expect("missing pulse fragment");
            let error = found
                .start
                .abs_diff(expected.start)
                .max(found.end.abs_diff(expected.end));
            assert!(error <= 16, "unexpected pulse {found:?} near {expected:?}");
            peak = peak.max(error);
            fragments += u64::from(hit);
        }
    }
    assert!(actual.next().is_none(), "additional high samples");
    assert_eq!(fragments, seconds / 9 * if period == 128 { 4 } else { 2 });
    println!(
        "replay damaged period {period}, {fragments} fragments, peak edge error {peak} frames"
    );
}

enum Pattern {
    Staggered,
    Paired(u64),
    ThroughPulse(u64),
}

fn replay(seconds: u64, pattern: Pattern) {
    let mic_period = match pattern {
        Pattern::Staggered => None,
        Pattern::Paired(p) | Pattern::ThroughPulse(p) => Some(p),
    };
    let damaged = matches!(pattern, Pattern::ThroughPulse(_));
    let mut inputs = [0, 1].map(|channel| Input {
        rate: [1_000_125, 999_825][channel],
        next: 0,
        fixed_period: mic_period.map(|p| if channel == 0 { 512 } else { p }),
        gaps: match mic_period {
            None => interruptions(channel, seconds),
            Some(_) if channel == 0 => vec![],
            Some(p) if damaged => pulse_losses(p, seconds),
            Some(p) => paired_losses(p, seconds),
        },
        index: 0,
        clock: ClockedInput::default(),
        source: Source::default(),
    });
    let hz = (HZ as u32).try_into().unwrap();
    let mut shared = SharedGaps::traced();
    let mut edges = [Vec::new(), Vec::new()];
    let mut active = [false; 2];
    let mut mic_pulses = Vec::new();
    let mut missing = [0_u64; 2];
    let mut observed: Vec<Range<u64>> = vec![];
    for first in (0..seconds * HZ).step_by(FRAMES) {
        let mut mix = [[0.0; 2]; FRAMES];
        let [left, right] = [0, 1].map(|channel| {
            let input = &mut inputs[channel];
            // Keep both sides of every jump queued before the mixer reads it.
            input.enqueue(channel, first + 3600);
            let mut pcm = [[0.0; 2]; FRAMES];
            let coverage = input.clock.read_coverage(first, &mut pcm);
            missing[channel] += (FRAMES - coverage.received()) as u64;
            let block = AudioBlock::new(
                first,
                Timestamp {
                    ticks: first as i64,
                    ticks_per_second: hz,
                },
                hz,
                Layout::Stereo,
                pcm.as_flattened(),
            )
            .unwrap();
            input.source.add(Some(block), 1.0, &mut mix).unwrap();
            coverage
        });
        if mic_period.is_some() {
            assert_eq!(left.received(), FRAMES);
            for gap in right.missing_ranges() {
                let start = first + gap.start as u64;
                let end = first + gap.end as u64;
                if let Some(last) = observed.last_mut()
                    && last.end == start
                {
                    last.end = end;
                } else {
                    observed.push(start..end);
                }
            }
        }
        shared.observe(&left, &right).unwrap();
        limit(&mut mix);
        for (channel, coverage) in [left, right].iter().enumerate() {
            let mut absent = coverage.missing_offsets().peekable();
            for (i, frame) in mix.iter().enumerate() {
                let at = first + i as u64;
                let lost = absent.next_if_eq(&i).is_some();
                assert_eq!(frame[channel] == 0.0, lost, "channel {channel} at {at}");
                let high = frame[channel] >= 0.375;
                if high && !active[channel] {
                    edges[channel].push(at);
                }
                if damaged && channel == 1 && active[channel] && !high {
                    mic_pulses.push(*edges[channel].last().unwrap()..at);
                }
                active[channel] = high;
            }
        }
    }

    if let Some(period) = mic_period {
        let expected = &inputs[1].gaps;
        if damaged {
            assert_eq!(expected.len() as u64, seconds / 3);
            verify_damaged_pulses(period, seconds, &mic_pulses, expected);
            // The system marker is never damaged. Keep every one as a reference.
            assert_eq!(edges[0].len() as u64, seconds);
            for (second, &edge) in edges[0].iter().enumerate() {
                assert!(edge.abs_diff(second as u64 * HZ + PULSE) <= 16);
            }
            for channel in &mut edges {
                channel.retain(|at| at / HZ % 3 != 1);
            }
        } else {
            assert_eq!(expected.len(), (seconds.div_ceil(60) * 15) as usize);
        }
        assert_eq!(observed.len(), expected.len());
        let mut peak = [0_u64; 2];
        for (actual, target) in observed.iter().zip(expected) {
            peak[0] = peak[0].max(actual.start.abs_diff(target.start));
            peak[1] = peak[1].max(actual.end.abs_diff(target.end));
        }
        println!(
            "replay mic period {period}, {} losses, peak boundary errors {peak:?} frames",
            observed.len()
        );
        assert!(peak[0] <= 16 && peak[1] <= 1);
    }
    let (spans, omitted) = shared.trace().unwrap();
    assert_eq!(omitted, 0);
    let expected: Vec<_> = inputs[0]
        .gaps
        .iter()
        .zip(&inputs[1].gaps)
        .map(|(a, b)| a.start.max(b.start)..a.end.min(b.end))
        .filter(|span| !span.is_empty())
        .collect();
    assert_eq!(spans.len(), expected.len());
    for (actual, target) in spans.iter().zip(expected) {
        assert!(
            actual.start.abs_diff(target.start) <= 16 && actual.end.abs_diff(target.end) <= 1,
            "shared loss {actual:?} near {target:?}"
        );
    }
    let mut worst = 0;
    for (channel, input) in inputs.iter().enumerate() {
        let stats = input.clock.rate_stats();
        let gaps = input.clock.gaps();
        assert_eq!(input.index, input.gaps.len());
        let marked = if mic_period.is_some() {
            0
        } else {
            2 * input.index as u64 / 5
        };
        assert_eq!(stats.resets.forward, input.index as u64 - marked);
        assert_eq!(stats.resets.marked, marked);
        assert_eq!(gaps.runs, input.index as u64);
        assert_eq!(gaps.holes, missing[channel]);
        assert_eq!(
            (gaps.current_frames, gaps.underrun, gaps.expired),
            (0, 0, 0)
        );
        let clean = (0..seconds).filter(|second| !damaged || second % 3 != 1);
        assert_eq!(edges[channel].len(), clean.clone().count());
        for (second, &edge) in clean.zip(&edges[channel]) {
            worst = worst.max(edge.abs_diff(second * HZ + PULSE));
        }
        let ppm = stats.mean_ppm().unwrap();
        assert!((ppm - [125.0, -175.0][channel]).abs() < 2.0, "{ppm}");
        println!(
            "replay channel {channel} mean {ppm:.3} ppm, {} holes in {} runs",
            gaps.holes, gaps.runs
        );
    }
    let skew = edges[0]
        .iter()
        .zip(&edges[1])
        .map(|(a, b)| a.abs_diff(*b))
        .max()
        .unwrap();
    let pairs = edges[0].len();
    println!(
        "replay {pairs} pairs, {} shared gaps, peak error {worst} frames, peak separation {skew} frames",
        spans.len()
    );
    assert!(worst <= 16 && skew <= 32);
}

#[test]
fn recover_independent_clocks_after_packet_loss_and_staggered_interruptions() {
    replay(18, Pattern::Staggered);
}

#[test]
#[ignore = "one hour of stereo input, run explicitly in release mode"]
fn replay_one_hour_of_independent_clocks_with_repeated_interruptions() {
    replay(3600, Pattern::Staggered);
}

#[test]
fn two_missing_packets_at_each_mix_phase_keep_independent_clocks_aligned() {
    for period in [128, 256] {
        replay(30, Pattern::Paired(period));
    }
}

#[test]
#[ignore = "two one-hour microphone loss profiles, run explicitly in release mode"]
fn replay_one_hour_per_period_with_unmarked_microphone_loss() {
    for period in [128, 256] {
        replay(3600, Pattern::Paired(period));
    }
}

#[test]
fn verify_pulse_fragments_and_the_first_intact_pair_after_each_loss() {
    for period in [128, 256] {
        replay(18, Pattern::ThroughPulse(period));
    }
}

#[test]
#[ignore = "two simulated hours of split and erased markers in release mode"]
fn replay_one_hour_per_period_with_damaged_pulses() {
    for period in [128, 256] {
        replay(3600, Pattern::ThroughPulse(period));
    }
}
