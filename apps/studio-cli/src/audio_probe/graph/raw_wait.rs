//! Runnable wait around all raw forward gaps, including those beyond the trace limit.
//! Raw positions can repeat after a reset. These counts do not measure mixer loss.
use std::io::{self, Write};

#[derive(Default)]
struct Bucket {
    gaps: u64,
    frames: u128,
}

struct Peak {
    index: u64,
    prior: u64,
    width: u64,
    wait_ns: u64,
}

#[derive(Default)]
pub(super) struct Summary {
    below: Bucket,
    reached: Bucket,
    unknown: Bucket,
    peak: Option<Peak>,
}

impl Summary {
    pub(super) fn observe(&mut self, prior: u64, width: u64, wait_ns: Option<u64>) {
        let duration = u128::from(prior) * 1_000_000_000;
        let rate = u128::from(studio_media::SAMPLE_RATE);
        let bucket = if let Some(ns) = wait_ns.filter(|_| prior != 0) {
            // Compare packet periods exactly. Keep the earliest tie, even
            // when the winning gap is beyond the retained trace prefix.
            if self.peak.as_ref().is_none_or(|best| {
                u128::from(ns) * u128::from(best.prior)
                    > u128::from(best.wait_ns) * u128::from(prior)
            }) {
                self.peak = Some(Peak {
                    index: self.below.gaps + self.reached.gaps + self.unknown.gaps,
                    prior,
                    width,
                    wait_ns: ns,
                });
            }
            if u128::from(ns) * rate >= duration {
                &mut self.reached
            } else {
                &mut self.below
            }
        } else {
            &mut self.unknown
        };
        bucket.gaps += 1;
        bucket.frames += u128::from(width);
    }

    pub(super) fn write(&self, out: &mut impl Write, name: &str, gaps: u64) -> io::Result<()> {
        let (a, b, c) = (&self.below, &self.reached, &self.unknown);
        if gaps > 0 && a.gaps + b.gaps + c.gaps == gaps {
            writeln!(
                out,
                "{name} raw gap runnable wait: below prior duration {} gaps {} frames, at least prior duration {} gaps {} frames, unavailable {} gaps {} frames",
                a.gaps, a.frames, b.gaps, b.frames, c.gaps, c.frames
            )?;
            if let Some(peak) = &self.peak {
                writeln!(
                    out,
                    "{name} raw gap peak relative wait: index {}, measured {} gaps, {} ns, prior {} frames, width {} frames",
                    peak.index,
                    a.gaps + b.gaps,
                    peak.wait_ns,
                    peak.prior,
                    peak.width
                )?;
            }
        }
        Ok(())
    }
}

#[test]
fn raw_wait_keeps_fractional_thresholds_and_missing_samples_distinct() {
    let mut summary = Summary::default();
    summary.observe(128, 256, Some(2_666_666));
    summary.observe(128, 128, Some(2_666_667));
    summary.observe(480, 960, Some(10_000_000));
    summary.observe(128, 512, Some(0));
    summary.observe(480, 128, None);
    summary.observe(0, 256, Some(u64::MAX));
    let mut out = Vec::new();
    summary.write(&mut out, "system", 7).unwrap();
    assert!(out.is_empty());
    summary.write(&mut out, "system", 6).unwrap();
    assert_eq!(
        String::from_utf8(out).unwrap(),
        concat!(
            "system raw gap runnable wait: below prior duration 2 gaps 768 frames, at least prior duration 2 gaps 1088 frames, unavailable 2 gaps 384 frames\n",
            "system raw gap peak relative wait: index 1, measured 4 gaps, 2666667 ns, prior 128 frames, width 128 frames\n"
        )
    );
}

#[test]
fn relative_peak_preserves_the_raw_index_across_omissions_and_equal_ratios() {
    let mut summary = Summary::default();
    for _ in 0..64 {
        summary.observe(512, 512, Some(10_000_000));
    }
    summary.observe(128, 128, None);
    summary.observe(128, 256, Some(3_000_000));
    summary.observe(256, 512, Some(6_000_000));
    let mut out = Vec::new();
    summary.write(&mut out, "microphone", 67).unwrap();
    assert!(String::from_utf8(out).unwrap().ends_with(
        "microphone raw gap peak relative wait: index 65, measured 66 gaps, 3000000 ns, prior 128 frames, width 256 frames\n"
    ));
}

#[test]
fn relative_peak_distinguishes_a_measured_zero_from_unavailable() {
    let mut summary = Summary::default();
    summary.observe(128, 128, None);
    summary.observe(0, 128, Some(1));
    assert!(summary.peak.is_none());
    summary.observe(128, 128, Some(0));
    let peak = summary.peak.unwrap();
    assert_eq!((peak.index, peak.wait_ns), (2, 0));
}

#[test]
fn raw_wait_preserves_wide_totals_and_compares_without_overflow() {
    let mut summary = Summary::default();
    summary.observe(u64::MAX, u64::MAX, Some(u64::MAX));
    summary.observe(1, u64::MAX, Some(1));
    assert_eq!(summary.below.frames, 2 * u128::from(u64::MAX));
    assert_eq!(summary.below.gaps, 2);
}
