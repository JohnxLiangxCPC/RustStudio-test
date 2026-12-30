//! Keep just enough pre-gain coverage to remove lookahead and recent
//! uncommitted pictures from joined recording reports.
use super::OpeningLoss;
use std::ops::Range;

// Cover one second at 60 fps plus a few outstanding pictures. A
// microphone timeout can leave most of a segment unconfirmed even when
// the encoder queue is empty. Older cuts still use the gap bounds.
const CAPACITY: usize = 64;

// Count system, mic and both for missing frames, then both, system and
// mic for the buffered-hole subset of those same frames. Complete
// intervals use at most 1600 frames at the supported 30 and 60 fps.
#[derive(Clone, Copy)]
pub(crate) struct IntervalLoss {
    pub opening: OpeningLoss,
    through: u64,
    pending: [u16; 6],
    rows: [[u16; 6]; CAPACITY],
    discontinuous: bool,
}

impl Default for IntervalLoss {
    fn default() -> Self {
        Self {
            opening: OpeningLoss::default(),
            through: 0,
            pending: [0; 6],
            rows: [[0; 6]; CAPACITY],
            discontinuous: false,
        }
    }
}

#[cfg(test)]
impl IntervalLoss {
    pub fn with_opening(opening: OpeningLoss) -> Self {
        Self {
            opening,
            ..Default::default()
        }
    }
}

#[cfg(any(
    windows,
    test,
    all(target_os = "macos", feature = "macos-capture"),
    all(target_os = "linux", feature = "linux-pipewire")
))]
impl IntervalLoss {
    pub fn invalidate(&mut self) {
        self.discontinuous = true;
    }

    pub fn observe(
        &mut self,
        start: Option<u64>,
        step: u32,
        block: [u16; 6],
        prefix: impl FnOnce(usize) -> [u16; 6],
    ) {
        use studio_core::audio::FRAMES;
        if self.discontinuous || start != Some(self.through) {
            self.invalidate();
            return;
        }
        debug_assert!((FRAMES as u32..=u16::MAX as u32).contains(&step));
        let step = u64::from(step);
        let index = self.through / step;
        let remaining = step - self.through % step;
        self.through += FRAMES as u64;
        let head = if remaining < FRAMES as u64 && block != [0; 6] {
            prefix(remaining as usize)
        } else {
            block
        };
        for (count, part) in self.pending.iter_mut().zip(head) {
            *count += part;
        }
        if remaining <= FRAMES as u64 {
            if index == 0 {
                let [system, mic, both, ..] = self.pending.map(u32::from);
                self.opening = OpeningLoss {
                    frames: step as u32,
                    missing: [system, mic],
                    both,
                };
            }
            self.rows[index as usize % CAPACITY] = self.pending;
            self.pending = std::array::from_fn(|i| block[i] - head[i]);
        }
    }
}

impl IntervalLoss {
    // A host offset or an old cut can put a confirmed edge outside the
    // picture history. Only intersect runs that account for every missing
    // frame on their input and consist entirely of buffered holes.
    pub fn outside_single_holes(
        &self,
        mixed: u64,
        saved: Range<u64>,
        gaps: [Option<Range<u64>>; 2],
        missing: [u64; 2],
        both: u64,
    ) -> Option<[u64; 6]> {
        if self.discontinuous
            || mixed != self.through
            || saved.start > saved.end
            || saved.end > mixed
        {
            return None;
        }
        let [a, b] = gaps.map(|gap| gap.unwrap_or(0..0));
        for (gap, count) in [(&a, missing[0]), (&b, missing[1])] {
            if gap.end > mixed || gap.end.checked_sub(gap.start)? != count {
                return None;
            }
        }
        let shared = a.start.max(b.start)..a.end.min(b.end);
        if shared.end.saturating_sub(shared.start) != both {
            return None;
        }
        let outside = |gap: Range<u64>, total: u64| {
            total
                - gap
                    .end
                    .min(saved.end)
                    .saturating_sub(gap.start.max(saved.start))
        };
        let left = outside(a, missing[0]);
        let right = outside(b, missing[1]);
        let common = outside(shared, both);
        Some([left, right, common, common, left, right])
    }

    // A confirmed file cut can fall inside the last mixer block. Never
    // infer an exact count from the number of submitted pictures alone.
    pub fn outside(&self, mixed: u64, saved: Range<u64>, step: u32) -> Option<[u64; 6]> {
        let step = u64::from(step);
        if self.discontinuous
            || mixed != self.through
            || saved.start != 0
            || saved.end > mixed
            || !saved.end.is_multiple_of(step)
        {
            return None;
        }
        let first = saved.end / step;
        let complete = mixed / step;
        if complete - first > CAPACITY as u64 {
            return None;
        }
        let mut counts = self.pending.map(u64::from);
        for i in first..complete {
            for (sum, count) in counts.iter_mut().zip(self.rows[i as usize % CAPACITY]) {
                *sum += u64::from(count);
            }
        }
        Some(counts)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn history_matches_sample_counts_through_wraps_at_both_frame_rates() {
        for step in [800, 1600] {
            let mut loss = IntervalLoss::default();
            let mut prefix = vec![[0_u64; 6]];
            for i in 0..480 {
                let start = i * 480;
                for j in start..start + 480 {
                    let a = j % 137 < 23;
                    let b = j % 179 > 112;
                    let prev = *prefix.last().unwrap();
                    prefix.push(std::array::from_fn(|k| {
                        let left = a && j % 3 == 0;
                        let right = b && j % 5 == 0;
                        prev[k] + u64::from([a, b, a && b, left && right, left, right][k])
                    }));
                }
                let counts = |n: usize| -> [u16; 6] {
                    std::array::from_fn(|k| (prefix[start + n][k] - prefix[start][k]) as u16)
                };
                loss.observe(Some(start as u64), step, counts(480), counts);
                let mixed = start + 480;
                let width = step as usize;
                for cut in (0..=mixed).step_by(width) {
                    let expected = ((mixed - cut) / width <= CAPACITY)
                        .then(|| std::array::from_fn(|k| prefix[mixed][k] - prefix[cut][k]));
                    assert_eq!(loss.outside(mixed as u64, 0..cut as u64, step), expected);
                }
            }
        }
    }

    #[test]
    fn last_full_second_and_lookahead_survive_a_segment_failure() {
        for step in [800, 1600] {
            let mut loss = IntervalLoss::default();
            // Two seconds are saved, excluding the single 1600-frame
            // recording lead. A further second and a partial picture are not.
            let saved = 94_400;
            let mixed = 142_560;
            for first in (0..mixed).step_by(480) {
                loss.observe(Some(first), step, [480, 0, 0, 0, 0, 0], |n| {
                    [n as u16, 0, 0, 0, 0, 0]
                });
            }
            assert_eq!(
                loss.outside(mixed, 0..saved, step),
                Some([48_160, 0, 0, 0, 0, 0])
            );
            let oldest = (mixed / u64::from(step) - 64) * u64::from(step);
            assert_eq!(
                loss.outside(mixed, 0..oldest, step),
                Some([mixed - oldest, 0, 0, 0, 0, 0])
            );
            assert_eq!(loss.outside(mixed, 0..oldest - u64::from(step), step), None);
        }
    }

    #[test]
    fn single_holes_intersect_both_edges_without_rounding_to_a_picture() {
        let mut history = IntervalLoss {
            through: 1920,
            ..Default::default()
        };
        let gaps = [Some(100..1700), Some(1600..1800)];
        let read = |loss: &IntervalLoss, cut, totals, both| {
            loss.outside_single_holes(1920, cut, gaps.clone(), totals, both)
        };
        // The first run loses 20 frames at the start and 50 at the end.
        assert_eq!(
            read(&history, 120..1650, [1600, 200], 100),
            Some([70, 150, 50, 50, 70, 150])
        );
        assert_eq!(read(&history, 120..1650, [1601, 200], 100), None);
        assert_eq!(read(&history, 120..1650, [1600, 200], 99), None);
        assert_eq!(read(&history, 120..1921, [1600, 200], 100), None);
        history.invalidate();
        assert_eq!(read(&history, 120..1650, [1600, 200], 100), None);
    }

    #[test]
    fn only_contiguous_mix_and_aligned_confirmed_prefix_are_exact() {
        let mut loss = IntervalLoss::default();
        for i in 0..4 {
            loss.observe(Some(i * 480), 1600, [0; 6], |_| unreachable!());
        }
        assert_eq!(loss.outside(1920, 0..1600, 1600), Some([0; 6]));
        for (mixed, saved) in [
            (1919, 0..1600),
            (1920, 0..1599),
            (1920, 1..1600),
            (1920, 0..3200),
        ] {
            assert_eq!(loss.outside(mixed, saved, 1600), None);
        }
        for start in [None, Some(1440), Some(2400)] {
            let mut invalid = loss;
            invalid.observe(start, 1600, [0; 6], |_| unreachable!());
            assert_eq!(invalid.outside(1920, 0..1600, 1600), None);
        }
    }
}
