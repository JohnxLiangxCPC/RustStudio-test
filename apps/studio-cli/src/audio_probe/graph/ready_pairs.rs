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
    // Only a single intervening iteration gives an individual ready wait.
    single: WaitCounts,
    runnable: WaitCounts,
}

#[derive(Default)]
struct WaitCounts {
    below: u64,
    reached: u64,
    unknown: u64,
}

impl WaitCounts {
    fn observe(&mut self, prior: u64, wait_ns: Option<u64>) {
        match wait_ns.filter(|_| prior != 0) {
            Some(ns)
                if u128::from(ns) * u128::from(studio_media::SAMPLE_RATE)
                    >= u128::from(prior) * 1_000_000_000 =>
            {
                self.reached += 1
            }
            Some(_) => self.below += 1,
            None => self.unknown += 1,
        }
    }

    fn write(&self, out: &mut impl Write, name: &str, label: &str, kind: &str) -> io::Result<()> {
        writeln!(
            out,
            "{name} {label}: {kind} below prior duration {}, at least prior duration {}, unavailable {}",
            self.below, self.reached, self.unknown
        )
    }
}

impl Tally {
    fn single(&mut self, prior: u64, iterations: u64, ready: u64, wait_ns: Option<u32>) {
        if iterations == 1 && ready == 1 {
            self.single.observe(prior, wait_ns.map(u64::from));
        }
    }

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

    pub(super) fn observe(
        &mut self,
        offset: i128,
        prior: u64,
        poll: Option<&NativePollTiming>,
        wait_ns: Option<u64>,
    ) {
        let tally = self.group(offset);
        // Dispatch counters may be available without native poll details.
        tally.runnable.observe(prior, wait_ns);
        let work = poll.and_then(|p| p.intervening_work.as_ref());
        tally.add(work);
        if let (Some(poll), Some(work)) = (poll, work) {
            tally.single(
                prior,
                poll.intervening_polls,
                work.ready_polls,
                work.ready_wait_ns(),
            );
        }
    }

    /// Compare raw input pairs only. The mixer can trim or reuse positions.
    pub(super) fn write_comparison(
        &self,
        out: &mut impl Write,
        name: &str,
        packets: u64,
        gaps: u64,
    ) -> io::Result<()> {
        let gap = &self.gap.runnable;
        let contiguous = &self.contiguous.runnable;
        let measured_gaps = gap.below + gap.reached;
        let measured_contiguous = contiguous.below + contiguous.reached;
        if measured_gaps == 0
            || measured_contiguous == 0
            || self.gap.pairs != gaps
            || packets.checked_sub(1)
                != Some(self.gap.pairs + self.contiguous.pairs + self.other.pairs)
        {
            return Ok(());
        }
        writeln!(
            out,
            "{name} runnable wait reached the prior packet duration at {} of {measured_gaps} measured raw gaps and {} of {measured_contiguous} measured contiguous pairs. Unmeasured gaps {}, contiguous pairs {}.",
            gap.reached, contiguous.reached, gap.unknown, contiguous.unknown
        )
    }

    // All three categories include unmeasured pairs. A stopped stream
    // cannot contribute a final pair without its next delivered packet.
    pub(super) fn interrupted(&self, packets: u64, gaps: u64) -> Option<String> {
        if self.gap.pairs != gaps
            || packets.checked_sub(1)
                != Some(self.contiguous.pairs + self.gap.pairs + self.other.pairs)
        {
            return None;
        }
        let counts = |t: &Tally| {
            let w = &t.runnable;
            (w.below + w.reached + w.unknown == t.pairs)
                .then(|| format!("{}/{}/{}", w.below, w.reached, w.unknown))
        };
        Some(format!(
            "{packets} raw packets, {gaps} timestamp gaps, contiguous {}, gap {}, other {}",
            counts(&self.contiguous)?,
            counts(&self.gap)?,
            counts(&self.other)?,
        ))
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
            t.single.write(out, name, "single ready wait", kind)?;
            t.runnable.write(out, name, "pair runnable wait", kind)?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn interrupted_pairs_require_coverage_and_preserve_unknown_waits() {
        let mut summary = Summary::default();
        summary.observe(0, 480, None, Some(0));
        summary.observe(480, 480, None, Some(10_000_000));
        summary.observe(-480, 480, None, None);
        assert_eq!(
            summary.interrupted(4, 1).unwrap(),
            "4 raw packets, 1 timestamp gaps, contiguous 1/0/0, gap 0/1/0, other 0/0/1"
        );
        assert!(summary.interrupted(4, 0).is_none());
        assert!(summary.interrupted(5, 1).is_none());
        summary.other.add(None);
        assert!(summary.interrupted(5, 1).is_none());
    }

    #[test]
    fn measured_zero_is_distinct_from_missing_timing_and_small_offsets() {
        let mut summary = Summary::default();
        let mut work = EarlierPolls::default();
        summary.observe(0, 128, None, None);
        summary.group(0).add(Some(&work));
        work.ready_polls = 2;
        work.max_ready = 3;
        work.ready_ns = 13;
        work.ready_cpu_ns = 4;
        summary.group(0).add(Some(&work));
        work.ready_ns = 5;
        summary.group(0).add(Some(&work));
        for offset in [-480, -1, 1, i128::from(TIMESTAMP_TOLERANCE)] {
            summary.observe(offset, 128, None, None);
        }
        summary.observe(i128::from(TIMESTAMP_TOLERANCE) + 1, 128, None, None);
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
    fn single_ready_wait_uses_one_intervening_poll_and_exact_prior_duration() {
        let mut summary = Summary::default();
        let tally = summary.group(128);
        for _ in 0..65 {
            tally.single(128, 1, 1, Some(0));
        }
        tally.single(128, 1, 1, Some(2_666_666));
        tally.single(128, 1, 1, Some(2_666_667));
        tally.single(480, 1, 1, Some(10_000_000));
        tally.single(128, 1, 1, None);
        tally.single(0, 1, 1, Some(0));
        tally.single(128, 2, 1, Some(5_000_000));
        tally.single(128, 1, 0, None);
        tally.single(128, 2, 2, Some(5_000_000));
        summary.group(0).single(512, 1, 1, Some(2_666_667));
        let mut out = Vec::new();
        summary.write(&mut out, "system").unwrap();
        let text = String::from_utf8(out).unwrap();
        assert!(text.contains(
            "system single ready wait: gap below prior duration 66, at least prior duration 2, unavailable 2"
        ));
        assert!(text.contains("system single ready wait: contiguous below prior duration 1,"));
    }

    #[test]
    fn pair_runnable_wait_counts_every_delivery_independently_of_poll_details() {
        let mut summary = Summary::default();
        for _ in 0..65 {
            summary.observe(0, 128, None, Some(0));
        }
        summary.observe(0, 128, None, Some(2_666_666));
        summary.observe(0, 128, None, Some(2_666_667));
        summary.observe(0, 0, None, Some(0));
        summary.observe(128, 480, None, Some(10_000_000));
        summary.observe(128, 480, None, None);
        summary.observe(-1, 480, None, Some(u64::MAX));
        summary.observe(96, 480, None, None);
        let mut out = Vec::new();
        summary.write(&mut out, "system").unwrap();
        let text = String::from_utf8(out).unwrap();
        assert!(text.contains("contiguous total 68, measured 0,"));
        for expected in [
            "contiguous below prior duration 66, at least prior duration 1, unavailable 1",
            "gap below prior duration 0, at least prior duration 1, unavailable 1",
            "other below prior duration 0, at least prior duration 1, unavailable 1",
        ] {
            assert!(text.contains(&format!("system pair runnable wait: {expected}")));
        }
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
