//! Focused test fixture for bounded packet and mixer range collectors.
use std::{io, ops::Range};
use studio_core::audio::BlockCoverage;

const LIMIT: usize = 256;

pub(super) struct Trace {
    packets: Vec<Range<u64>>,
    missing: Vec<Range<u64>>,
    packets_incomplete: bool,
    mix_incomplete: bool,
}

impl Trace {
    pub(super) fn new() -> Self {
        Self {
            packets: Vec::with_capacity(LIMIT),
            missing: Vec::with_capacity(LIMIT),
            packets_incomplete: false,
            mix_incomplete: false,
        }
    }

    pub(super) fn packet(&mut self, start: u64, frames: usize) {
        if self.packets_incomplete || self.mix_incomplete || frames == 0 {
            return;
        }
        let Some(end) = start.checked_add(frames as u64) else {
            self.packets_incomplete = true;
            return;
        };
        if let Some(last) = self.packets.last_mut()
            && start <= last.end
            && last.start <= end
        {
            last.start = last.start.min(start);
            last.end = last.end.max(end);
        } else if self.packets.len() < LIMIT {
            self.packets.push(start..end);
        } else {
            self.packets_incomplete = true;
        }
    }

    // Dispatch attribution uses the mixer's coverage and the separate graph
    // gap trace. It does not require the union of every raw packet.
    pub(super) fn missing_ranges(&self) -> Option<&[Range<u64>]> {
        (!self.mix_incomplete).then_some(&self.missing)
    }

    pub(super) fn read(&mut self, first: u64, coverage: &BlockCoverage) {
        if self.mix_incomplete {
            return;
        }
        for gap in coverage.missing_ranges() {
            let Some(end) = first.checked_add(gap.end as u64) else {
                self.mix_incomplete = true;
                break;
            };
            let start = first + gap.start as u64;
            if let Some(last) = self.missing.last_mut()
                && last.end == start
            {
                last.end = end;
            } else if self.missing.len() < LIMIT {
                self.missing.push(start..end);
            } else {
                self.mix_incomplete = true;
                break;
            }
        }
    }

    fn valid_mix_ranges(&self, origin: u64) -> bool {
        !self.mix_incomplete
            && self.missing.first().is_none_or(|gap| gap.start >= origin)
            && self
                .missing
                .windows(2)
                .all(|pair| pair[1].start >= pair[0].end)
    }

    fn can_compare_packets(&self, origin: u64) -> bool {
        !self.packets_incomplete && self.valid_mix_ranges(origin)
    }

    // Keep the original unavailable marker for packet-aware consumers.
    // Mixer positions alone cannot tell whether a packet arrived late.
    fn write_unclassified(
        &self,
        out: &mut impl io::Write,
        name: &str,
        origin: u64,
    ) -> io::Result<()> {
        writeln!(out, "{name} mix losses: unavailable")?;
        if self.packets_incomplete && self.valid_mix_ranges(origin) {
            writeln!(out, "{name} mix ranges: {} spans", self.missing.len())?;
            for gap in &self.missing {
                writeln!(
                    out,
                    "{name} mix range: {} for {} frames",
                    gap.start - origin,
                    gap.end - gap.start
                )?;
            }
        }
        Ok(())
    }
}

use studio_core::audio::{FRAMES, TimelineBuffer};

#[test]
fn missing_ranges_join_across_words_and_blocks_at_capacity() {
    let mut trace = Trace::new();
    let mut buffer = TimelineBuffer::default();
    for i in 0..LIMIT {
        let first = (i * FRAMES) as u64;
        buffer.push(first + 70, &[[0.; 2]; 1]);
        trace.read(first, &buffer.read_coverage(first, &mut [[0.; 2]; FRAMES]));
        if i + 1 == LIMIT {
            assert!(trace.mix_incomplete);
            assert_eq!(trace.missing.len(), LIMIT);
            assert_eq!(trace.missing.last().unwrap().end, first + 70);
        } else {
            assert_eq!(trace.missing.len(), i + 2);
            assert!(!trace.mix_incomplete);
        }
    }
    let mut trace = Trace::new();
    let empty = TimelineBuffer::default().read_coverage(0, &mut [[0.; 2]; FRAMES]);
    trace.read(u64::MAX - FRAMES as u64, &empty);
    assert!(!trace.mix_incomplete);
    assert_eq!(trace.missing[0], u64::MAX - FRAMES as u64..u64::MAX);
    trace.read(u64::MAX - FRAMES as u64 + 1, &empty);
    assert!(trace.mix_incomplete);
}

#[test]
fn packet_capacity_keeps_mix_ranges_before_and_after_overflow() {
    let mut trace = Trace::new();
    let mut buffer = TimelineBuffer::default();
    let mut pcm = [[0.; 2]; FRAMES];
    let step = FRAMES as u64;
    buffer.push(0, &[[0.; 2]; 3]);
    trace.read(0, &buffer.read_coverage(0, &mut pcm));
    // One-frame holes between packets can exhaust timestamp storage
    // without ever crossing the graph's forward-jump threshold.
    for i in 0..=LIMIT {
        trace.packet(2 * i as u64, 1);
    }
    assert!(trace.packets_incomplete);
    buffer.push(step + 5, &[[0.; 2]; 2]);
    trace.read(step, &buffer.read_coverage(step, &mut pcm));
    assert_eq!(
        trace.missing_ranges().unwrap(),
        &[3..step + 5, step + 7..2 * step]
    );
    assert!(!trace.can_compare_packets(0));
}

#[test]
fn report_only_verified_relative_mix_ranges_without_packet_history() {
    let mut trace = Trace::new();
    trace.packet(u64::MAX, 1);
    let mut buffer = TimelineBuffer::default();
    let mut pcm = [[0.; 2]; FRAMES];
    let origin = 1_000_000;
    let mut output = Vec::new();
    buffer.push(origin, &[[0.; 2]; 7]);
    trace.read(origin, &buffer.read_coverage(origin, &mut pcm));
    trace
        .write_unclassified(&mut output, "microphone", origin)
        .unwrap();
    assert_eq!(output,b"microphone mix losses: unavailable\nmicrophone mix ranges: 1 spans\nmicrophone mix range: 7 for 473 frames\n");
    output.clear();
    trace
        .write_unclassified(&mut output, "system", origin + 8)
        .unwrap();
    assert_eq!(output, b"system mix losses: unavailable\n");
    output.clear();
    trace.read(origin, &buffer.read_coverage(origin, &mut pcm));
    trace
        .write_unclassified(&mut output, "system", origin)
        .unwrap();
    assert_eq!(output, b"system mix losses: unavailable\n");
    output.clear();
    trace.mix_incomplete = true;
    trace.missing.clear();
    trace
        .write_unclassified(&mut output, "system", origin)
        .unwrap();
    assert_eq!(output, b"system mix losses: unavailable\n");
}

#[test]
fn incomplete_input_or_mix_history_cannot_claim_unseen_frames() {
    let mut trace = Trace::new();
    assert!(trace.can_compare_packets(0));
    for i in 0..LIMIT {
        trace.packet(4 * i as u64, 1);
    }
    trace.packet(4 * LIMIT as u64 - 3, 1);
    assert!(!trace.packets_incomplete);
    trace.packet(4 * LIMIT as u64, 1);
    assert_eq!(trace.packets.len(), LIMIT);
    assert!(!trace.can_compare_packets(0));

    let mut trace = Trace::new();
    let mut buffer = TimelineBuffer::default();
    for i in 0..=LIMIT {
        let start = i as u64 * FRAMES as u64;
        buffer.push(start, &[[0.; 2]; 1]);
        trace.read(start, &buffer.read_coverage(start, &mut [[0.; 2]; FRAMES]));
    }
    assert_eq!(trace.missing.len(), LIMIT);
    assert!(trace.missing_ranges().is_none());
    assert!(!trace.can_compare_packets(0));
    let mut trace = Trace::new();
    trace.packet(u64::MAX, 1);
    assert!(!trace.can_compare_packets(0));
}
