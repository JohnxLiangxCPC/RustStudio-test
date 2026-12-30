//! Retain failed input clock pushes in delivery order, even at repeated starts.
use super::{Boundary, EmptySpan, GapReasons, MAX_GAPS};
use std::io::{self, Write};

struct Rejection {
    packet: u64,
    first: u64,
    frames: u64,
    cycle: u64,
    prior: Option<(u64, u64)>,
    reasons: GapReasons,
    empty: EmptySpan,
}

#[derive(Default)]
pub(super) struct Trace {
    previous: Option<(u64, u64, u64)>,
    rows: Vec<Rejection>,
    omitted: u64,
    omitted_frames: u128,
}

impl Trace {
    pub(super) fn enabled() -> Self {
        Self {
            rows: Vec::with_capacity(MAX_GAPS),
            ..Self::default()
        }
    }

    pub(super) fn observe(&mut self, packet: u64, accepted: bool, edge: &Boundary) {
        let cycle = edge.graph.cycle;
        let previous = self.previous.replace((packet, edge.first, cycle));
        if accepted {
            return;
        }
        if self.rows.len() == MAX_GAPS {
            self.omitted += 1;
            self.omitted_frames += u128::from(edge.frames);
            return;
        }
        let prior = previous.and_then(|(number, first, tick)| {
            (packet.checked_sub(1) == Some(number)).then_some((first, tick))
        });
        self.rows.push(Rejection {
            packet,
            first: edge.first,
            frames: edge.frames,
            cycle,
            prior,
            reasons: edge.native.reasons,
            empty: edge.native.empty_span,
        });
    }

    pub(super) fn write(&self, out: &mut impl Write, name: &str, origin: u64) -> io::Result<()> {
        writeln!(
            out,
            "{name} clock rejections: {} retained, {} omitted, {} omitted frames",
            self.rows.len(),
            self.omitted,
            self.omitted_frames
        )?;
        for row in &self.rows {
            write!(
                out,
                "{name} clock rejection: packet {} starts {} for {} frames, cycle {}, steps ",
                row.packet,
                i128::from(row.first) - i128::from(origin),
                row.frames,
                row.cycle
            )?;
            if let Some((first, tick)) = row.prior {
                write!(
                    out,
                    "start {} cycle {}",
                    i128::from(row.first) - i128::from(first),
                    i128::from(row.cycle) - i128::from(tick)
                )?;
            } else {
                write!(out, "unavailable")?;
            }
            writeln!(
                out,
                ", reasons {}, empty {}",
                row.reasons,
                row.empty.relative_to(row.first)
            )?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::super::{GraphTime, LateFrames, Stats};
    use super::{EmptySpan, MAX_GAPS, Trace};

    fn clock(cycle: u64) -> GraphTime {
        GraphTime {
            cycle,
            ticks: cycle,
            rate: (1, 48_000),
        }
    }

    #[test]
    fn rejection_indices_do_not_merge_duplicate_or_reversed_clocks() {
        let mut stats = Stats::default();
        stats.enable_trace();
        let late = LateFrames::default();
        for (i, first, cycle) in [(0, 128, 500), (1, 128, 500), (2, 96, 628)] {
            stats.observe(clock(cycle), first, 128);
            stats.observe_late(i, i == 0, late, late);
        }
        let mut out = Vec::new();
        stats.write_report(&mut out, "system", 0, 160).unwrap();
        let text = String::from_utf8(out).unwrap();
        assert!(text.contains("system clock rejections: 2 retained, 0 omitted, 0 omitted frames"));
        assert!(
            text.contains("packet 1 starts -32 for 128 frames, cycle 500, steps start 0 cycle 0")
        );
        assert!(
            text.contains("packet 2 starts -64 for 128 frames, cycle 628, steps start -32 cycle 128")
        );
    }

    #[test]
    fn rejection_trace_has_its_own_limit_and_signed_empty_offsets() {
        let mut trace = Trace::enabled();
        let mut edge = Stats::test_boundary(clock(900), 512, 128);
        edge.native.empty_span = EmptySpan::Positioned {
            first: 384,
            frames: 128,
            chunks: 1,
        };
        for index in 0..MAX_GAPS as u64 + 2 {
            trace.observe(index, false, &edge);
        }
        assert_eq!(trace.rows.len(), MAX_GAPS);
        assert_eq!(trace.omitted, 2);
        assert_eq!(trace.omitted_frames, 256);
        let mut out = Vec::new();
        trace.write(&mut out, "microphone", 0).unwrap();
        let text = String::from_utf8(out).unwrap();
        assert!(text.contains("steps unavailable"));
        assert!(text.contains("empty 1 chunks 128 frames at -128"));
    }
}
