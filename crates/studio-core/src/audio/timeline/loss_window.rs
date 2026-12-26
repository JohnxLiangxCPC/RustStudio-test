//! Keep one second of counts only. The window advances on mix boundaries.
use super::{BlockCoverage, FRAMES};

const BLOCKS: usize = RecentLoss::WINDOW_FRAMES as usize / FRAMES;
const _: () = assert!(BLOCKS * FRAMES <= u16::MAX as usize);

/// Exact coverage loss over the most recent second (or shorter startup).
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct RecentLoss {
    pub frames: u16,
    /// Distinct missing intervals touching the window, including a carry-in.
    pub runs: u16,
}

impl RecentLoss {
    /// Maximum window width on the mix clock, including a partial first second.
    pub const WINDOW_FRAMES: u32 = studio_media::SAMPLE_RATE;
}

#[derive(Clone, Copy, Default)]
struct Counts {
    frames: u16,
    starts: u16,
    continued: bool,
}

/// A separate rolling window per endpoint, independent of PCM and gain.
pub struct LossWindow {
    blocks: [Counts; BLOCKS],
    oldest: usize,
    frames: u16,
    starts: u16,
    previous_missing: bool,
    next: Option<u64>,
}

impl Default for LossWindow {
    fn default() -> Self {
        Self {
            blocks: [Counts::default(); BLOCKS],
            oldest: 0,
            frames: 0,
            starts: 0,
            previous_missing: false,
            next: None,
        }
    }
}

impl LossWindow {
    /// Restart when the caller skips or repeats part of the timeline.
    pub fn observe(&mut self, block: &BlockCoverage) -> RecentLoss {
        if self.next != Some(block.first) {
            *self = Self::default();
        }
        self.next = block.first.checked_add(FRAMES as u64);
        let mut counts = Counts {
            continued: self.previous_missing && block.missing[0] & 1 != 0,
            ..Counts::default()
        };
        let mut carry = u64::from(self.previous_missing);
        for word in block.missing {
            // Each set bit preceded by a clear bit starts a new interval.
            counts.starts += (word & !((word << 1) | carry)).count_ones() as u16;
            counts.frames += word.count_ones() as u16;
            carry = word >> 63;
        }
        // The last word can contain padding above the final real sample.
        let last = FRAMES - 1;
        self.previous_missing = block.missing[last / 64] & (1 << (last % 64)) != 0;
        let expired = std::mem::replace(&mut self.blocks[self.oldest], counts);
        self.oldest = (self.oldest + 1) % BLOCKS;
        self.frames = self.frames - expired.frames + counts.frames;
        self.starts = self.starts - expired.starts + counts.starts;
        RecentLoss {
            frames: self.frames,
            runs: self.starts + u16::from(self.blocks[self.oldest].continued),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn block(index: usize, missing: impl Fn(usize) -> bool) -> BlockCoverage {
        let mut block = BlockCoverage {
            first: (index * FRAMES) as u64,
            oldest: 0,
            latest: 0,
            missing: [0; FRAMES.div_ceil(64)],
        };
        for i in 0..FRAMES {
            if missing(i) {
                block.missing[i / 64] |= 1 << (i % 64);
            }
        }
        block
    }

    #[test]
    fn counts_a_continuous_outage_once_even_when_the_start_expires() {
        let mut window = LossWindow::default();
        for i in 0..=BLOCKS {
            let loss = window.observe(&block(i, |_| true));
            assert_eq!(loss.frames as usize, ((i + 1) * FRAMES).min(48_000));
            assert_eq!(loss.runs, 1);
        }
        for i in 1..=BLOCKS {
            let loss = window.observe(&block(i + BLOCKS, |_| false));
            assert_eq!(loss.frames as usize, (BLOCKS - i) * FRAMES);
            assert_eq!(loss.runs, u16::from(i < BLOCKS));
        }
    }

    #[test]
    fn matches_a_sample_scan_across_words_blocks_and_window_wraps() {
        let mut window = LossWindow::default();
        let mut history = std::collections::VecDeque::new();
        for index in 0..=2 * BLOCKS {
            let missing = |i| ((i + index * FRAMES) % 73) < 41 || i == FRAMES - 1;
            history.extend((0..FRAMES).map(missing));
            if history.len() > 48_000 {
                history.drain(..FRAMES);
            }
            let mut expected = RecentLoss::default();
            let mut previous = false;
            for &absent in &history {
                expected.frames += u16::from(absent);
                expected.runs += u16::from(absent && !previous);
                previous = absent;
            }
            assert_eq!(window.observe(&block(index, missing)), expected);
        }
    }

    #[test]
    fn repeated_and_skipped_blocks_restart_the_window() {
        let mut window = LossWindow::default();
        for i in [0, 2, 2, 1] {
            let loss = window.observe(&block(i, |n| n % 2 == 0));
            assert_eq!(
                loss,
                RecentLoss {
                    frames: 240,
                    runs: 240
                }
            );
        }
    }
}
