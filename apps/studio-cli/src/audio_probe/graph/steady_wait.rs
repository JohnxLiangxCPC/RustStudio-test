//! Match exact, equal-size raw packet pairs to an external PipeWire profile.
//! Allocate once when tracing starts. No extra scheduler reads or PCM copies.
use super::Boundary;
use std::io::{self, Write};

const LIMIT: usize = 32_768;

struct Pair {
    cycle: u64,
    frames: u64,
    wait_ns: u64,
}

#[derive(Default)]
pub(super) struct Trace {
    retained: Vec<Pair>,
    unmatched: u64,
    unavailable: u64,
    omitted: u64,
}

impl Trace {
    pub(super) fn enabled() -> Self {
        Self {
            retained: Vec::with_capacity(LIMIT),
            ..Self::default()
        }
    }

    // The caller already checked that the raw timestamps meet exactly.
    pub(super) fn observe(
        &mut self,
        prior: &Boundary,
        current: &Boundary,
        advance: Option<u64>,
        wait_ns: Option<u64>,
    ) {
        let frames = prior.frames;
        let cycle = current.graph.cycle;
        if frames == 0
            || frames != current.frames
            || advance != Some(frames)
            || prior.graph.cycle.checked_add(frames) != Some(cycle)
        {
            self.unmatched += 1;
        } else if let Some(wait_ns) = wait_ns {
            if self.retained.len() < LIMIT {
                self.retained.push(Pair {
                    cycle,
                    frames,
                    wait_ns,
                });
            } else {
                self.omitted += 1;
            }
        } else {
            self.unavailable += 1;
        }
    }

    pub(super) fn write(&self, out: &mut impl Write, name: &str) -> io::Result<()> {
        writeln!(
            out,
            "{name} contiguous timing: {} retained, {} unmatched, {} unavailable, {} omitted",
            self.retained.len(), self.unmatched, self.unavailable, self.omitted
        )?;
        let mut rows = self.retained.as_slice();
        while let Some(first) = rows.first() {
            write!(
                out,
                "{name} contiguous waits: cycle {} step {} ns",
                first.cycle, first.frames
            )?;
            let mut next = Some(first.cycle);
            for row in rows.iter().take(128) {
                if row.frames != first.frames || next != Some(row.cycle) {
                    break;
                }
                write!(out, " {}", row.wait_ns)?;
                next = row.cycle.checked_add(row.frames);
                rows = &rows[1..];
            }
            writeln!(out)?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::super::{GraphTime, Stats};
    use super::*;

    fn packet(cycle: u64, frames: u64) -> Boundary {
        Stats::test_boundary(
            GraphTime {
                cycle,
                ticks: cycle,
                rate: (1, 48_000),
            },
            cycle,
            frames,
        )
    }

    #[test]
    fn waits_preserve_missing_observations_and_restart_at_discontinuities() {
        let mut trace = Trace::enabled();
        let p = |i: u64| packet(i * 128, 128);
        trace.observe(&p(1), &p(2), Some(128), Some(0));
        trace.observe(&p(2), &p(3), Some(128), Some(900));
        trace.observe(&p(3), &p(4), Some(128), None);
        trace.observe(&p(4), &p(5), Some(128), Some(8));
        trace.observe(&p(5), &p(7), Some(128), Some(9));
        trace.observe(&p(7), &p(8), None, Some(10));
        trace.observe(&p(8), &packet(1152, 256), Some(128), Some(11));
        let mut out = Vec::new();
        trace.write(&mut out, "system").unwrap();
        assert_eq!(
            String::from_utf8(out).unwrap(),
            concat!(
                "system contiguous timing: 3 retained, 3 unmatched, 1 unavailable, 0 omitted\n",
                "system contiguous waits: cycle 256 step 128 ns 0 900\n",
                "system contiguous waits: cycle 640 step 128 ns 8\n",
            )
        );
    }

    #[test]
    fn fixed_budget_and_lines_do_not_grow_with_capture_duration() {
        assert_eq!(Trace::default().retained.capacity(), 0);
        let mut trace = Trace::enabled();
        let capacity = trace.retained.capacity();
        for i in 0..=LIMIT as u64 {
            trace.observe(&packet(i, 1), &packet(i + 1, 1), Some(1), Some(i));
        }
        assert_eq!(trace.retained.capacity(), capacity);
        assert_eq!((trace.retained.len(), trace.omitted), (LIMIT, 1));
        let mut out = Vec::new();
        trace.write(&mut out, "mic").unwrap();
        assert_eq!(String::from_utf8(out).unwrap().lines().count(), 1 + LIMIT / 128);
    }
}
