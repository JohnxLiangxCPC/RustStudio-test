//! Packet length transitions, including boundaries without a timestamp gap.
use super::{Boundary, MAX_GAPS};
use std::io::{Result, Write};

#[derive(Default)]
pub(super) struct Trace {
    changes: Vec<Change>,
    omitted: u64,
}

struct Change {
    packet: u64,
    first: u64,
    before: u64,
    after: u64,
    offset: i128,
    cycle: u64,
    wait_ns: Option<u64>,
    clock: Option<Clock>,
}

struct Clock {
    marked: bool,
    reset: Option<bool>,
    corrected: Option<i128>,
}

impl super::Stats {
    // Called after the sample clock decides the fate of this raw packet.
    // The preceding corrected end must be sampled before the push.
    pub(in super::super) fn size_clock(
        &mut self,
        packet: u64,
        marked: bool,
        reset: Option<bool>,
        previous_end: Option<u64>,
    ) {
        if let Some(c) = self.size_trace.changes.last_mut()
            && c.packet == packet
        {
            c.clock = Some(Clock {
                marked,
                reset,
                corrected: previous_end.map(|end| i128::from(c.first) - i128::from(end)),
            });
        }
    }
}

impl Trace {
    pub(super) fn enabled() -> Self {
        Self {
            changes: Vec::with_capacity(MAX_GAPS),
            omitted: 0,
        }
    }

    pub(super) fn record(&mut self, packet: u64, prior: &Boundary, next: &Boundary) {
        if self.changes.len() == MAX_GAPS {
            self.omitted += 1;
            return;
        }
        self.changes.push(Change {
            packet,
            first: next.first,
            before: prior.frames,
            after: next.frames,
            offset: i128::from(next.first) - i128::from(prior.first) - i128::from(prior.frames),
            cycle: next.graph.cycle,
            wait_ns: next.scheduler_since(prior).map(|s| s.runnable_wait_ns),
            clock: None,
        });
    }

    pub(super) fn write(&self, out: &mut impl Write, name: &str, origin: u64) -> Result<()> {
        writeln!(
            out,
            "{name} size changes: {} retained, {} omitted",
            self.changes.len(),
            self.omitted
        )?;
        for c in &self.changes {
            let start = i128::from(c.first) - i128::from(origin);
            write!(
                out,
                "{name} size change: packet {} starts {start}, {} to {} frames, offset {}, cycle {}, wait ",
                c.packet, c.before, c.after, c.offset, c.cycle
            )?;
            match c.wait_ns {
                Some(wait) => writeln!(out, "{wait} ns")?,
                None => writeln!(out, "unknown")?,
            }
            write!(out, "{name} size clock: packet {} ", c.packet)?;
            if let Some(clock) = &c.clock {
                let state = match clock.reset {
                    Some(true) => "reset",
                    Some(false) => "continuous",
                    None => "rejected",
                };
                write!(out, "{state}, marked {}, corrected offset ", clock.marked)?;
                match clock.corrected {
                    Some(value) => writeln!(out, "{value}")?,
                    None => writeln!(out, "unknown")?,
                }
            } else {
                writeln!(out, "unavailable")?;
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::super::{GraphTime, Stats};
    use super::*;

    fn observe(stats: &mut Stats, first: u64, frames: u64) {
        let graph = GraphTime {
            cycle: first,
            ticks: first,
            rate: (1, 48_000),
        };
        stats.observe(graph, first, frames);
    }

    fn report(stats: &Stats) -> String {
        let mut out = Vec::new();
        stats.write_report(&mut out, "mic", 0, 16).unwrap();
        String::from_utf8(out).unwrap()
    }

    #[test]
    fn trace_contiguous_and_overlapping_sizes_before_mix_origin() {
        let mut stats = Stats::default();
        stats.enable_trace();
        observe(&mut stats, 0, 4);
        observe(&mut stats, 4, 4);
        observe(&mut stats, 8, 8);
        observe(&mut stats, 15, 4);
        let text = report(&stats);
        assert!(text.contains("mic size changes: 2 retained, 0 omitted"));
        assert!(text.contains(
            "mic size change: packet 2 starts -8, 4 to 8 frames, offset 0, cycle 8, wait unknown"
        ));
        assert!(text.contains(
            "mic size change: packet 3 starts -1, 8 to 4 frames, offset -1, cycle 15, wait unknown"
        ));
    }

    #[test]
    fn small_offsets_only_restart_a_continuous_clock_when_marked() {
        for marked in [false, true] {
            let mut track = super::super::super::EndpointStats::default();
            track.dispatch.graph.enable_trace();
            let mut input = studio_core::audio::ClockedInput::default();
            for (first, length, flag) in [(0, 512, false), (535, 256, marked), (535, 512, false)] {
                observe(&mut track.dispatch.graph, first, length);
                track.observe(&mut input, first, &[[0.0; 2]; 512][..length as usize], flag);
            }
            let text = report(&track.dispatch.graph);
            if marked {
                assert!(
                    text.contains(
                        "mic size clock: packet 1 reset, marked true, corrected offset 23"
                    )
                );
            } else {
                assert!(text.contains(
                    "mic size clock: packet 1 continuous, marked false, corrected offset 23"
                ));
            }
            assert!(
                text.contains(
                    "mic size clock: packet 2 rejected, marked false, corrected offset -"
                )
            );
        }
    }

    #[test]
    fn independent_capacity_and_opt_in() {
        for enabled in [false, true] {
            let mut stats = Stats::default();
            if enabled {
                stats.enable_trace();
            }
            let mut first = 16;
            for n in 0..MAX_GAPS + 4 {
                let frames = 1 + (n % 2) as u64;
                observe(&mut stats, first, frames);
                first += frames;
            }
            let text = report(&stats);
            if enabled {
                assert!(text.contains("mic size changes: 64 retained, 3 omitted"));
                assert_eq!(text.matches("mic size change: packet").count(), MAX_GAPS);
                assert!(stats.trace.as_ref().unwrap().is_empty());
            } else {
                assert_eq!(stats.size_trace.changes.capacity(), 0);
                assert!(!text.contains("mic size change"));
            }
        }
    }
}
