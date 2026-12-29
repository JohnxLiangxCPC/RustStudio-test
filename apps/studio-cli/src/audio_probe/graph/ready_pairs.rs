//! Compare complete intervening polls on adjacent raw input packets.
//! No mixer or profiler timestamps are required.
use super::{NativePollTiming, TIMESTAMP_TOLERANCE};
use std::io::{self, Write};
use studio_platform::linux::audio::EarlierPolls;

#[derive(Default)]
struct Tally {
    pairs: u64,
    measured: u64,
    with_ready: u64,
    polls: u64,
    max_result: i32,
    wall_ns: u128,
    cpu_ns: u128,
    peak_ns: u64,
}

impl Tally {
    fn add(&mut self, work: Option<&EarlierPolls>) {
        self.pairs += 1;
        let Some(work) = work else {
            return;
        };
        self.measured += 1;
        self.with_ready += u64::from(work.ready_polls > 0);
        self.polls += work.ready_polls;
        self.max_result = self.max_result.max(work.max_ready);
        self.wall_ns += u128::from(work.ready_ns);
        self.cpu_ns += u128::from(work.ready_cpu_ns);
        self.peak_ns = self.peak_ns.max(work.ready_ns);
    }
}

#[derive(Default)]
pub(super) struct Summary {
    contiguous: Tally,
    gap: Tally,
    other: Tally,
}

impl Summary {
    fn group(&mut self, offset: i128) -> &mut Tally {
        if offset == 0 {
            &mut self.contiguous
        } else if offset > i128::from(TIMESTAMP_TOLERANCE) {
            &mut self.gap
        } else {
            // Do not treat small offsets, overlaps or resets as controls.
            &mut self.other
        }
    }

    pub(super) fn observe(&mut self, offset: i128, poll: Option<&NativePollTiming>) {
        self.group(offset)
            .add(poll.and_then(|p| p.intervening_work.as_ref()));
    }

    pub(super) fn write(&self, out: &mut impl Write, name: &str) -> io::Result<()> {
        for (kind, t) in [
            ("contiguous", &self.contiguous),
            ("gap", &self.gap),
            ("other", &self.other),
        ] {
            writeln!(
                out,
                "{name} ready pairs: {kind} total {}, measured {}, with positive results {}, polls {}, max result {}, elapsed {} ns, CPU {} ns, peak pair {} ns",
                t.pairs,
                t.measured,
                t.with_ready,
                t.polls,
                t.max_result,
                t.wall_ns,
                t.cpu_ns,
                t.peak_ns
            )?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn measured_zero_is_distinct_from_missing_timing_and_small_offsets() {
        let mut summary = Summary::default();
        let mut work = EarlierPolls::default();
        summary.observe(0, None);
        summary.group(0).add(Some(&work));
        work.ready_polls = 2;
        work.max_ready = 3;
        work.ready_ns = 13;
        work.ready_cpu_ns = 4;
        summary.group(0).add(Some(&work));
        work.ready_ns = 5;
        summary.group(0).add(Some(&work));
        for offset in [-480, -1, 1, i128::from(TIMESTAMP_TOLERANCE)] {
            summary.observe(offset, None);
        }
        summary.observe(i128::from(TIMESTAMP_TOLERANCE) + 1, None);
        let mut out = Vec::new();
        summary.write(&mut out, "system").unwrap();
        let text = String::from_utf8(out).unwrap();
        assert!(text.contains(
            "contiguous total 4, measured 3, with positive results 2, polls 4, max result 3, elapsed 18 ns, CPU 8 ns, peak pair 13 ns"
        ));
        assert!(text.contains("gap total 1, measured 0, with positive results 0"));
        assert!(text.contains("other total 4, measured 0, with positive results 0"));
    }

    #[test]
    fn long_runs_do_not_wrap_elapsed_times_or_stop_at_the_gap_trace_limit() {
        let mut summary = Summary::default();
        let mut work = EarlierPolls::default();
        work.ready_polls = 1;
        work.ready_ns = u64::MAX;
        work.max_ready = 1;
        for _ in 0..100 {
            summary.group(128).add(Some(&work));
        }
        assert_eq!(summary.gap.with_ready, 100);
        assert_eq!(summary.gap.wall_ns, 100 * u128::from(u64::MAX));
    }
}
