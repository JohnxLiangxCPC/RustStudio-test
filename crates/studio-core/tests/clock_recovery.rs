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

struct Input {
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
            let marked = skipped.is_some_and(|g| g.end - g.start > 128);
            if let Some(gap) = skipped {
                self.next = sample(gap.end);
                self.index += 1;
            }
            let first = stamp(self.next);
            let size = [128, 512, 256][(first / (6 * HZ) % 3) as usize];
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

fn replay(seconds: u64) {
    let mut inputs = [0, 1].map(|channel| Input {
        rate: [1_000_125, 999_825][channel],
        next: 0,
        gaps: interruptions(channel, seconds),
        index: 0,
        clock: ClockedInput::default(),
        source: Source::default(),
    });
    let hz = (HZ as u32).try_into().unwrap();
    let mut shared = SharedGaps::traced();
    let mut edges = [Vec::new(), Vec::new()];
    let mut active = [false; 2];
    let mut missing = [0_u64; 2];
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
                active[channel] = high;
            }
        }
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
        assert_eq!(stats.resets.forward, 3 * input.index as u64 / 5);
        assert_eq!(stats.resets.marked, 2 * input.index as u64 / 5);
        assert_eq!(gaps.runs, input.index as u64);
        assert_eq!(gaps.holes, missing[channel]);
        assert_eq!(
            (gaps.current_frames, gaps.underrun, gaps.expired),
            (0, 0, 0)
        );
        assert_eq!(edges[channel].len() as u64, seconds);
        for (second, &edge) in edges[channel].iter().enumerate() {
            worst = worst.max(edge.abs_diff(second as u64 * HZ + PULSE));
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
    println!(
        "replay {seconds} pairs, {} shared gaps, peak error {worst} frames, peak separation {skew} frames",
        spans.len()
    );
    assert!(worst <= 16 && skew <= 32);
}

#[test]
fn recover_independent_clocks_after_packet_loss_and_staggered_interruptions() {
    replay(18);
}

#[test]
#[ignore = "one hour of stereo input, run explicitly in release mode"]
fn replay_one_hour_of_independent_clocks_with_repeated_interruptions() {
    replay(3600);
}
