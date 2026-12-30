//! Runnable wait around all raw forward gaps, including those beyond the trace limit.
//! Raw positions can repeat after a reset. These counts do not measure mixer loss.
use std::io::{self, Write};

#[derive(Default)]
struct Bucket {
    gaps: u64,
    frames: u128,
}

#[derive(Default)]
pub(super) struct Summary {
    below: Bucket,
    reached: Bucket,
    unknown: Bucket,
}

impl Summary {
    pub(super) fn observe(&mut self, prior: u64, width: u64, wait_ns: Option<u64>) {
        let duration = u128::from(prior) * 1_000_000_000;
        let rate = u128::from(studio_media::SAMPLE_RATE);
        let bucket = match wait_ns.filter(|_| prior != 0) {
            None => &mut self.unknown,
            Some(ns) if u128::from(ns) * rate >= duration => &mut self.reached,
            Some(_) => &mut self.below,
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
        "system raw gap runnable wait: below prior duration 2 gaps 768 frames, at least prior duration 2 gaps 1088 frames, unavailable 2 gaps 384 frames\n"
    );
}

#[test]
fn raw_wait_preserves_wide_totals_and_compares_without_overflow() {
    let mut summary = Summary::default();
    summary.observe(u64::MAX, u64::MAX, Some(u64::MAX));
    summary.observe(1, u64::MAX, Some(1));
    assert_eq!(summary.below.frames, 2 * u128::from(u64::MAX));
    assert_eq!(summary.below.gaps, 2);
}
