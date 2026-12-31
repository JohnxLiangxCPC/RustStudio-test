//! Compare two probes using only offsets from their parent's monotonic
//! reference. Sample the clock bridge once, after dispatch has stopped.
use super::Inputs;
use std::io::{self, Write};
use std::time::Instant;
use studio_platform::linux::audio::GraphTime;

pub(super) struct Clock(u64);

impl Clock {
    pub(super) fn requested() -> io::Result<Option<Self>> {
        let Some(value) = std::env::var_os("RUSTSTUDIO_DELIVERY_EPOCH_NS") else {
            return Ok(None);
        };
        let now = GraphTime::monotonic_ns();
        value
            .to_str()
            .and_then(|s| s.parse().ok())
            .filter(|&start| start > 0 && start <= now)
            .map(|start| Some(Self(start)))
            .ok_or_else(|| io::Error::other("invalid delivery clock reference"))
    }

    pub(super) fn report(self, inputs: &Inputs) {
        let [Some(system), Some(mic)] = inputs.stats.each_ref().map(|s| s.dispatch.graph.deliveries())
        else {
            return;
        };
        let before = GraphTime::monotonic_ns();
        let now = Instant::now();
        let after = GraphTime::monotonic_ns();
        if let Some(line) = self.line([system, mic], before, now, after) {
            let _ = writeln!(io::stderr().lock(), "{line}");
        }
    }

    fn line(
        self,
        inputs: [[Instant; 2]; 2],
        before: u64,
        now: Instant,
        after: u64,
    ) -> Option<String> {
        // All four lower bounds share one offset. Within one probe the
        // differences are exact. Between probes include both uncertainties.
        let width = after.checked_sub(before)?;
        let lower = before.checked_sub(self.0)?;
        let stamps = |[first, last]: [Instant; 2]| {
            if last < first {
                return None;
            }
            let at = |t| {
                let age = now.checked_duration_since(t)?.as_nanos();
                lower.checked_sub(u64::try_from(age).ok()?)
            };
            Some((at(first)?, at(last)?))
        };
        let (a, b) = stamps(inputs[0])?;
        let (c, d) = stamps(inputs[1])?;
        Some(format!(
            "PipeWire delivery bounds: width {width} ns, system {a}..{b} ns, microphone {c}..{d} ns"
        ))
    }
}

#[test]
fn delivery_bounds_share_one_clock_read_and_reject_invalid_intervals() {
    use std::time::Duration;
    let now = Instant::now();
    let earlier = |n| now - Duration::from_nanos(n);
    let inputs = [[earlier(50), earlier(30)], [earlier(20), earlier(20)]];
    assert_eq!(
        Clock(1000).line(inputs, 1050, now, 1053).unwrap(),
        "PipeWire delivery bounds: width 3 ns, system 0..20 ns, microphone 30..30 ns"
    );
    assert!(Clock(1001).line(inputs, 1050, now, 1051).is_none());
    assert!(Clock(1000).line(inputs, 1050, now, 1049).is_none());
    assert!(Clock(1000).line(inputs, 1050, earlier(21), 1053).is_none());
    let reversed = [[earlier(10), earlier(15)], inputs[1]];
    assert!(Clock(1000).line(reversed, 1050, now, 1051).is_none());
}
