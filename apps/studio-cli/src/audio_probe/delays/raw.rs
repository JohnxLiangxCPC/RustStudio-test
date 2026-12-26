//! Compare corrected reference misses with the original packet ranges. A
//! timestamp match alone does not guarantee usable PCM after clock correction.
use super::{BlockCoverage, Duration, FRAMES, Packet, Schedule};

#[derive(Clone, Copy, Default, Debug, PartialEq, Eq, PartialOrd, Ord)]
enum Delivery {
    #[default]
    Unseen,
    LateDequeue,
    LateHandoff,
    OnTime,
}

#[derive(Default, Debug, PartialEq, Eq)]
pub(super) struct Counts {
    pub unseen: u64,
    pub late_dequeue: u64,
    pub late_handoff: u64,
    pub on_time: u64,
}

#[derive(Default)]
pub(super) struct Report {
    pub inputs: [Counts; 2],
    pub both_unseen: u64,
}

/// Index by requested block only after capture. Each packet covers at
/// most 21 blocks including partial edges. Keep arrival order for replay.
pub(super) fn index(schedule: &Schedule, blocks: usize) -> Vec<Vec<&Packet>> {
    let mut ranges = vec![Vec::new(); blocks];
    let end = schedule.first + (blocks * FRAMES) as u64;
    for packet in &schedule.packets {
        let left = packet.first.max(schedule.first);
        let right = packet.first.saturating_add(packet.frames as u64).min(end);
        if left < right {
            let start = (left - schedule.first) as usize / FRAMES;
            let stop = ((right - schedule.first) as usize).div_ceil(FRAMES);
            for block in &mut ranges[start..stop] {
                block.push(packet);
            }
        }
    }
    ranges
}

impl Report {
    pub fn observe(
        &mut self,
        first: u64,
        deadline: Duration,
        packets: &[&Packet],
        reads: &[BlockCoverage; 2],
    ) {
        if reads.iter().all(|read| read.received() == FRAMES) {
            return;
        }
        let mut delivery = [[Delivery::Unseen; FRAMES]; 2];
        for packet in packets {
            let start = packet.first.saturating_sub(first) as usize;
            let end = packet
                .first
                .saturating_add(packet.frames as u64)
                .min(first + FRAMES as u64);
            let status = if packet.arrival <= deadline {
                Delivery::OnTime
            } else if packet.dequeued <= deadline {
                Delivery::LateHandoff
            } else {
                Delivery::LateDequeue
            };
            // A duplicate or reordered packet must not replace earlier
            // evidence, even if the corrected clock rejected the packet.
            for slot in &mut delivery[packet.source][start..(end - first) as usize] {
                *slot = (*slot).max(status);
            }
        }
        let mut unseen = [false; FRAMES];
        for (source, read) in reads.iter().enumerate() {
            let counts = &mut self.inputs[source];
            for offset in read.missing_offsets() {
                match delivery[source][offset] {
                    Delivery::Unseen => {
                        counts.unseen += 1;
                        self.both_unseen += u64::from(unseen[offset]);
                        unseen[offset] = true;
                    }
                    Delivery::LateDequeue => counts.late_dequeue += 1,
                    Delivery::LateHandoff => counts.late_handoff += 1,
                    Delivery::OnTime => counts.on_time += 1,
                }
            }
        }
    }
}
