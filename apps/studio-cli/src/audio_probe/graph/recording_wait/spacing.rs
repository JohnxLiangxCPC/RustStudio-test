//! Look for repeated distances in fully shared, one-packet losses after recording.
use std::io::{self, Write};

#[derive(Default)]
pub(super) struct Spacing {
    previous: Option<(u64, u64, u64)>,
    step: Option<u64>,
    intervals: usize,
    best: Option<(usize, u64, u64)>,
}

impl Spacing {
    pub(super) fn observe(&mut self, start: u64, size: u64, clock: Option<u64>) {
        // The graph return timestamp and the start of the missing mix range
        // have different origins. Only compare their differences.
        let next = clock.map(|t| (start, size, t));
        let step = self.previous.and_then(|(mix, width, tick)| {
            let delta = start.checked_sub(mix)?;
            (width == size && delta > size && clock?.checked_sub(tick)? == delta).then_some(delta)
        });
        self.previous = next;
        if step != self.step {
            self.intervals = 0;
            self.step = step;
        }
        if let Some(delta) = step {
            self.intervals += 1;
            if self.intervals >= 3 && self.best.is_none_or(|(n, _, _)| self.intervals > n) {
                self.best = Some((self.intervals, size, delta));
            }
        }
    }

    pub(super) fn write(&self, out: &mut impl Write) -> io::Result<()> {
        if let Some((intervals, size, delta)) = self.best {
            let us = u128::from(delta) * 1_000_000 / u128::from(studio_media::SAMPLE_RATE);
            writeln!(
                out,
                "Longest regular sequence of shared one-packet losses: {} losses of {size} frames, {delta} frames apart ({us} us) on both mix and graph clocks.",
                intervals + 1
            )?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn keep_the_first_longest_run_with_equal_mix_and_graph_steps() {
        let mut spacing = Spacing::default();
        for at in [0, 9600, 163200, 172800, 182400, 192000, 201600, 220800] {
            spacing.observe(at, 128, Some(1_000_000 + at));
        }
        for i in 0..5 {
            spacing.observe(300_000 + i * 1920, 128, Some(2_000_000 + i * 1920));
        }
        let mut out = Vec::new();
        spacing.write(&mut out).unwrap();
        assert_eq!(
            String::from_utf8(out).unwrap(),
            "Longest regular sequence of shared one-packet losses: 5 losses of 128 frames, 9600 frames apart (200000 us) on both mix and graph clocks.\n"
        );
        spacing.observe(309_600, 128, Some(2_009_600));
        assert_eq!(spacing.best, Some((5, 128, 1920)));
    }

    #[test]
    fn changed_width_missing_clock_and_one_frame_drift_break_the_sequence() {
        let changes = [(256, Some(1920)), (128, None), (128, Some(1921)), (128, Some(0))];
        for (size, clock) in changes {
            let mut spacing = Spacing::default();
            for i in 0..5 {
                if i == 2 {
                    spacing.observe(1920, size, clock);
                } else {
                    spacing.observe(i * 960, 128, Some(i * 960));
                }
            }
            assert!(spacing.best.is_none());
        }
    }

    #[test]
    fn adjacent_ranges_and_short_sequences_do_not_trigger_advice() {
        let mut spacing = Spacing::default();
        for start in [0, 128, 256, 384, 512, 1024, 1536] {
            spacing.observe(start, 128, Some(start));
        }
        let mut out = Vec::new();
        spacing.write(&mut out).unwrap();
        assert!(out.is_empty());
    }
}
