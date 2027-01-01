//! Measure the returning packet itself, independently of the gap between dequeues.
use super::{Handoff, Interval};
use std::io::{Result, Write};

#[derive(Default)]
struct Summary {
    short: usize,
    reached: usize,
    unavailable: usize,
    peak: Option<(usize, u128, u128)>,
}

impl Summary {
    fn observe(&mut self, index: usize, frames: u64, wait: Option<u64>, next: &Handoff) {
        let Some(wait) = wait.filter(|_| frames != 0) else {
            self.unavailable += 1;
            return;
        };
        let duration = u128::from(frames) * 1_000_000_000;
        if u128::from(wait) * 48_000 >= duration {
            return;
        }
        self.short += 1;
        let consumer = next.consumer.as_nanos();
        let total = next.hold.as_nanos() + next.producer.as_nanos() + consumer;
        if total * 48_000 >= duration {
            self.reached += 1;
        }
        if self.peak.is_none_or(|(_, peak, _)| total > peak) {
            self.peak = Some((index, total, consumer));
        }
    }
}

pub(super) fn write(out: &mut impl Write, name: &str, gaps: &[Interval]) -> Result<()> {
    if gaps.is_empty() {
        return Ok(());
    }
    let mut summary = Summary::default();
    for (index, gap) in gaps.iter().enumerate() {
        summary.observe(
            index,
            gap.prior_frames,
            gap.scheduler.map(|s| s.runnable_wait_ns),
            &gap.next,
        );
    }
    write!(
        out,
        "{name} returning packets: {} of {} traced gaps with runnable wait below prior duration, {} unavailable",
        summary.short,
        gaps.len(),
        summary.unavailable
    )?;
    if let Some((index, ns, consumer)) = summary.peak {
        write!(
            out,
            ", {} of those short waits with handoff at least prior duration, peak dequeue to delivery {ns} ns at gap {index} including {consumer} ns after dispatch",
            summary.reached
        )?;
    }
    writeln!(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::Duration;

    fn packet(consumer: u64) -> Handoff {
        Handoff {
            hold: Duration::from_nanos(10),
            producer: Duration::from_nanos(90),
            consumer: Duration::from_nanos(consumer),
        }
    }

    #[test]
    fn compare_each_packet_against_its_own_fractional_period() {
        let mut summary = Summary::default();
        summary.observe(0, 128, None, &packet(9_000_000));
        summary.observe(1, 128, Some(2_666_667), &packet(10_000_000));
        summary.observe(2, 128, Some(2_666_666), &packet(2_666_566));
        summary.observe(3, 128, Some(0), &packet(2_666_567));
        summary.observe(4, 256, Some(3_000_000), &packet(2_666_567));
        assert_eq!(summary.short, 3);
        assert_eq!(summary.unavailable, 1);
        assert_eq!(summary.reached, 1);
        assert_eq!(summary.peak, Some((3, 2_666_667, 2_666_567)));
    }

    #[test]
    fn missing_wait_does_not_imply_a_measured_zero() {
        let mut summary = Summary::default();
        let next = Handoff {
            hold: Duration::ZERO,
            producer: Duration::ZERO,
            consumer: Duration::ZERO,
        };
        summary.observe(0, 128, None, &next);
        summary.observe(1, 0, Some(0), &next);
        assert_eq!(summary.unavailable, 2);
        assert_eq!(summary.peak, None);
        summary.observe(2, 128, Some(0), &next);
        assert_eq!(summary.peak, Some((2, 0, 0)));
    }
}
