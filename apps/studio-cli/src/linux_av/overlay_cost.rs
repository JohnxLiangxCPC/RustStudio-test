//! Opt-in recording diagnostics. No per-frame records or timestamps escape.
use std::time::Duration;

#[derive(Default)]
pub(super) struct Cost {
    pub slots: u32,
    total: u128,
    peak: u128,
    over_ms: [u32; 3],
}

impl Cost {
    pub fn sample(&mut self, elapsed: Duration) {
        self.slots += 1;
        let ns = elapsed.as_nanos();
        self.total += ns;
        self.peak = self.peak.max(ns);
        for (count, limit) in self.over_ms.iter_mut().zip([1, 2, 4]) {
            *count += u32::from(ns >= limit * 1_000_000);
        }
    }

    pub fn report(&self, kind: &str) {
        let [one, two, four] = self.over_ms;
        eprintln!(
            "program cost {kind} slots={} total_ns={} peak_ns={} ge_ms={one}/{two}/{four}",
            self.slots, self.total, self.peak
        );
    }
}

#[test]
fn overlay_cost_thresholds_include_equal_samples_and_preserve_submicroseconds() {
    let mut cost = Cost::default();
    for ns in [25, 999_999, 1_000_000, 2_000_000, 5_123_456] {
        cost.sample(Duration::from_nanos(ns));
    }
    assert_eq!(cost.slots, 5);
    assert_eq!(cost.total, 9_123_480);
    assert_eq!(cost.peak, 5_123_456);
    assert_eq!(cost.over_ms, [3, 2, 1]);
}
