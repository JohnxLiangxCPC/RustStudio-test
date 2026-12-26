//! Compare ideal read deadlines against a single observed PipeWire delivery
//! schedule. The trace contains timing metadata only and never leaves memory.
mod raw;

use super::Inputs;
use std::{
    io,
    time::{Duration, Instant},
};
use studio_core::audio::{BlockCoverage, ClockedInput, FRAMES};
use studio_media::SAMPLE_RATE;

const DELAYS_MS: [u64; 4] = [30, 50, 70, 90];
const BASELINE: usize = 1;
const MAX_PACKETS: usize = 32_768;
const BLOCK_MS: u64 = 10;

#[derive(Clone, Copy)]
struct Packet {
    arrival: Duration,
    dequeued: Duration,
    source: usize,
    first: u64,
    frames: usize,
    discontinuity: bool,
}

struct Schedule {
    first: u64,
    packets: Vec<Packet>,
    counts: [u64; 2],
}

fn capture(inputs: &mut Inputs, blocks: u64) -> io::Result<Schedule> {
    let launched = Instant::now();
    let mut epoch = None;
    let mut counts = [0; 2];
    let mut packets = Vec::with_capacity(MAX_PACKETS);
    let span = Duration::from_millis((blocks - 1) * BLOCK_MS + DELAYS_MS[DELAYS_MS.len() - 1]);
    loop {
        let start = packets.len();
        let mut overflow = false;
        let (latest, _) = inputs.poll_observed(None, |source, packet| {
            if packets.len() == MAX_PACKETS {
                overflow = true;
                return;
            }
            packets.push(Packet {
                arrival: Duration::ZERO,
                dequeued: packet.dequeued.saturating_duration_since(launched),
                source,
                first: packet.first_sample,
                frames: packet.samples.len(),
                discontinuity: packet.discontinuity,
            });
        })?;
        if overflow {
            return Err(io::Error::other(
                "Audio timing trace full. Try a shorter comparison.",
            ));
        }
        let now = Instant::now();
        let Some(first) = latest else {
            if now.duration_since(launched) >= Duration::from_secs(3) {
                return Err(inputs.startup_error("three", "no common audio clock"));
            }
            continue;
        };
        // All packets drained in one poll become available together. Keep
        // both endpoints' pre-roll at time zero, before the first read.
        let (clock, origin) = *epoch.get_or_insert((now, first));
        let elapsed = now.duration_since(clock);
        if elapsed > span {
            packets.truncate(start);
        } else {
            for packet in &mut packets[start..] {
                packet.arrival = elapsed;
            }
        }
        if elapsed >= span {
            let pre_roll = clock.duration_since(launched);
            for packet in &mut packets {
                packet.dequeued = packet.dequeued.saturating_sub(pre_roll);
                counts[packet.source] += 1;
            }
            return Ok(Schedule {
                first: origin,
                packets,
                counts,
            });
        }
    }
}

#[derive(Default)]
struct Trial {
    inputs: [ClockedInput; 2],
    next: usize,
    rejected: [u64; 2],
    both: u64,
    recovered: [u64; 2],
    newly_missing: [u64; 2],
}

impl Trial {
    fn read(
        &mut self,
        packets: &[Packet],
        silence: &[[f32; 2]],
        deadline: Duration,
        first: u64,
    ) -> [BlockCoverage; 2] {
        // Clock correction and coverage depend on positions and lengths,
        // not sample amplitudes. Keep the real resampler and retention cap.
        while let Some(packet) = packets.get(self.next)
            && packet.arrival <= deadline
        {
            self.next += 1;
            let samples = &silence[..packet.frames];
            if self.inputs[packet.source]
                .push(packet.first, samples, packet.discontinuity)
                .is_none()
            {
                self.rejected[packet.source] += 1;
            }
        }
        let coverage = self
            .inputs
            .each_mut()
            .map(|input| input.read_coverage(first, &mut [[0.0; 2]; FRAMES]));
        self.both += coverage[0]
            .shared_missing(&coverage[1])
            .expect("same block") as u64;
        coverage
    }
}

fn replay(schedule: &Schedule, blocks: u64) -> io::Result<([Trial; 4], raw::Report)> {
    schedule
        .first
        .checked_add(blocks * FRAMES as u64)
        .ok_or_else(|| io::Error::other("Audio timeline overflow"))?;
    let silence = vec![[0.0; 2]; SAMPLE_RATE as usize / 5];
    let ranges = raw::index(schedule, blocks as usize);
    let mut report = raw::Report::default();
    let mut trials = DELAYS_MS.map(|_| Trial::default());
    for (index, packets) in ranges.iter().enumerate() {
        let first = schedule.first + (index * FRAMES) as u64;
        let deadline = |i: usize| Duration::from_millis(index as u64 * BLOCK_MS + DELAYS_MS[i]);
        let reads = std::array::from_fn::<_, 4, _>(|i| {
            trials[i].read(&schedule.packets, &silence, deadline(i), first)
        });
        report.observe(first, deadline(BASELINE), packets, &reads[BASELINE]);
        for (trial, read) in trials.iter_mut().zip(&reads) {
            for (i, (baseline, other)) in reads[BASELINE].iter().zip(read).enumerate() {
                // Equal totals can hide different missing sample positions.
                let common = baseline.shared_missing(other).expect("same block");
                trial.recovered[i] += (FRAMES - baseline.received() - common) as u64;
                trial.newly_missing[i] += (FRAMES - other.received() - common) as u64;
            }
        }
    }
    Ok((trials, report))
}

/// Observe both selected defaults once and compare nominal deadlines after
/// closing capture. No recording settings or device latency requests change.
pub fn run(seconds: u32) -> io::Result<()> {
    if !(1..=60).contains(&seconds) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "Expected 1 through 60 seconds",
        ));
    }
    let blocks = u64::from(seconds) * 100;
    eprintln!(
        "Checking system audio and the default microphone for {seconds} s. No file will be saved."
    );
    let mut inputs = Inputs::open(&crate::Control::default())?;
    let captured = capture(&mut inputs, blocks);
    let schedule = studio_platform::after_capture_cleanup(captured, [inputs.shutdown()])?;
    drop(inputs);
    let (trials, report) = replay(&schedule, blocks)?;
    println!(
        "Audio delay comparison: {blocks} blocks at 48000 Hz, {} system packets, {} microphone packets, reference {} ms",
        schedule.counts[0], schedule.counts[1], DELAYS_MS[BASELINE]
    );
    for (delay, trial) in DELAYS_MS.into_iter().zip(trials) {
        println!("Delay {delay} ms: {} shared missing frames", trial.both);
        for (i, name) in ["system", "microphone"].into_iter().enumerate() {
            let gaps = trial.inputs[i].gaps();
            println!(
                "{name} at {delay} ms: {} expired, {} holes, {} underrun, {} recovered, {} newly missing, {} rejected packets",
                gaps.expired,
                gaps.holes,
                gaps.underrun,
                trial.recovered[i],
                trial.newly_missing[i],
                trial.rejected[i]
            );
        }
    }
    for (name, counts) in ["system", "microphone"].into_iter().zip(report.inputs) {
        println!(
            "{name} reference misses: {} unseen, {} late dequeue, {} late handoff, {} on time",
            counts.unseen, counts.late_dequeue, counts.late_handoff, counts.on_time
        );
    }
    println!(
        "Shared reference misses unseen on both inputs: {}",
        report.both_unseen
    );
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    const START: u64 = (1 << 54) + 9;

    fn packet(source: usize, offset: u64, frames: usize, ms: u64) -> Packet {
        Packet {
            source,
            first: START + offset,
            frames,
            arrival: Duration::from_millis(ms),
            dequeued: Duration::from_millis(ms),
            discontinuity: false,
        }
    }

    fn compare(packets: Vec<Packet>, blocks: u64) -> [Trial; 4] {
        let schedule = Schedule {
            first: START,
            packets,
            counts: [0; 2],
        };
        replay(&schedule, blocks).unwrap().0
    }

    #[test]
    fn reads_use_the_same_blocks_and_include_packets_exactly_at_the_deadline() {
        let [early, reference, later, last] = compare(
            vec![
                packet(0, 0, FRAMES, 0),
                packet(1, 0, FRAMES, 0),
                packet(0, 480, FRAMES, 60),
                packet(1, 480, FRAMES, 61),
            ],
            2,
        );
        assert_eq!((early.both, early.newly_missing), (480, [480, 0]));
        assert_eq!(
            (reference.both, reference.recovered, reference.newly_missing),
            (0, [0; 2], [0; 2])
        );
        assert_eq!(reference.inputs[1].gaps().underrun, 480);
        for trial in [later, last] {
            assert_eq!(trial.recovered, [0, 480]);
            assert_eq!(trial.newly_missing, [0; 2]);
            assert_eq!(trial.both, 0);
        }
    }

    #[test]
    fn same_missing_total_can_include_both_recovery_and_expiration() {
        let [_, reference, later, _] = compare(
            vec![
                packet(0, 0, 240, 0),
                packet(1, 0, FRAMES, 0),
                packet(0, 240, 9600, 65),
            ],
            1,
        );
        assert_eq!(reference.inputs[0].gaps().underrun, 240);
        assert_eq!(later.inputs[0].gaps().expired, 240);
        assert_eq!(later.recovered, [240, 0]);
        assert_eq!(later.newly_missing, [240, 0]);
    }

    #[test]
    fn unfilled_holes_and_rejected_packets_remain_visible_at_every_delay() {
        let trials = compare(
            vec![
                packet(0, 0, FRAMES, 0),
                packet(1, 0, FRAMES, 0),
                packet(0, 960, FRAMES, 10),
                packet(1, 960, FRAMES, 10),
                packet(0, 480, FRAMES, 20),
            ],
            3,
        );
        for trial in trials {
            assert_eq!(trial.both, 480);
            assert_eq!(trial.rejected, [1, 0]);
            assert_eq!(trial.recovered, [0; 2]);
            assert_eq!(trial.newly_missing, [0; 2]);
            for input in &trial.inputs {
                assert_eq!(input.gaps().holes, 480);
            }
        }
    }

    fn reference(packets: Vec<Packet>, blocks: u64) -> raw::Report {
        let schedule = Schedule {
            first: START,
            packets,
            counts: [0; 2],
        };
        replay(&schedule, blocks).unwrap().1
    }

    #[test]
    fn classify_raw_misses_once_with_inclusive_dequeue_and_delivery_deadlines() {
        let mut held = packet(0, 100, 100, 51);
        held.dequeued = Duration::from_millis(50);
        let report = reference(
            vec![
                packet(0, 0, 100, 50),
                packet(1, 400, 80, 50),
                held,
                packet(0, 0, 300, 60),
                packet(1, 0, 200, 61),
            ],
            1,
        );
        assert_eq!(
            report.inputs[0],
            raw::Counts {
                unseen: 180,
                late_handoff: 100,
                late_dequeue: 100,
                on_time: 0
            }
        );
        assert_eq!(
            report.inputs[1],
            raw::Counts {
                unseen: 200,
                late_dequeue: 200,
                ..Default::default()
            }
        );
        assert_eq!(report.both_unseen, 100);
    }

    #[test]
    fn one_packet_spans_two_deadlines_and_only_requested_positions_count() {
        let mut pre_roll = packet(0, 0, 200, 0);
        pre_roll.first -= 100;
        let report = reference(
            vec![
                pre_roll,
                packet(0, 100, 1000, 55),
                packet(1, 960, FRAMES, 65),
            ],
            2,
        );
        assert_eq!(
            report.inputs[0],
            raw::Counts {
                late_dequeue: 380,
                ..Default::default()
            }
        );
        assert_eq!(report.inputs[1].unseen, 960);
        assert_eq!(report.both_unseen, 0);
    }

    #[test]
    fn on_time_raw_coverage_survives_rejection_and_retention_loss() {
        let report = reference(
            vec![
                packet(0, 480, FRAMES, 0),
                packet(0, 0, FRAMES, 10),
                packet(1, 0, FRAMES, 0),
                packet(1, 480, 9600, 20),
                packet(1, 0, FRAMES, 65),
            ],
            1,
        );
        assert_eq!(report.both_unseen, 0);
        for counts in report.inputs {
            assert_eq!(
                counts,
                raw::Counts {
                    on_time: 480,
                    ..Default::default()
                }
            );
        }
    }

    #[test]
    fn reject_invalid_duration_before_capture_and_impossible_timeline_before_replay() {
        for seconds in [0, 61, u32::MAX] {
            assert_eq!(
                run(seconds).unwrap_err().kind(),
                io::ErrorKind::InvalidInput
            );
        }
        let schedule = Schedule {
            first: u64::MAX - 479,
            packets: vec![],
            counts: [0; 2],
        };
        assert!(replay(&schedule, 1).is_err());
    }
}
