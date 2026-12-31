//! Streaming counts for interruptions on either input. A short return
//! followed by another miss is part of the same interruption.
use super::FRAMES;
use std::ops::Range;

/// Whole mixer timeline, before gain or publication trimming. A confirmation
/// needs 10 ms of uninterrupted coverage on both inputs, including valid silence.
#[derive(Default, Clone, Copy, Debug, PartialEq, Eq)]
pub struct InterruptionStats {
    /// Starts at the first missing stereo frame on either input.
    pub episodes: u64,
    /// Episodes whose return was observed without a break in the read clock.
    pub confirmed: u64,
    /// Sum from each confirmed start to the first complete window's start.
    pub total_wait_frames: u64,
    /// Complete frames between misses within confirmed waits only. Excludes
    /// the confirming window and any unconfirmed or abandoned interruption.
    pub brief_return_frames: u64,
    /// Zero when no return was confirmed.
    pub max_wait_frames: u64,
}

/// First longest recovered interruption on the full mix timeline.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RecoveredWait {
    /// First missing frame up to (excluding) the start of the stable return.
    pub span: Range<u64>,
    /// Complete frames between missing runs, including valid silence.
    pub brief_frames: u64,
    /// Disjoint losses in this wait: left input only, right input only, both.
    pub missing: [u64; 3],
}

#[derive(Default)]
pub(super) struct Tracker {
    pub(super) stats: InterruptionStats,
    pub(super) longest: Option<RecoveredWait>,
    // First miss through the end of the most recent missing run. The
    // healthy suffix after this range is a candidate until it reaches 10 ms.
    pending: Range<u64>,
    brief: u64,
    pending_missing: [u64; 3],
}

impl Tracker {
    pub(super) fn discontinuity(&mut self) {
        // Keep the episode in the totals, but never infer availability
        // through skipped reads or when replaying an earlier interval.
        self.pending = 0..0;
        self.brief = 0;
        self.pending_missing = [0; 3];
    }

    pub(super) fn missing_word(&mut self, left: u64, right: u64) {
        self.pending_missing[0] += u64::from((left & !right).count_ones());
        self.pending_missing[1] += u64::from((right & !left).count_ones());
        self.pending_missing[2] += u64::from((left & right).count_ones());
    }

    pub(super) fn advance(&mut self, until: u64) {
        if self.pending.is_empty() || until - self.pending.end < FRAMES as u64 {
            return;
        }
        let wait = self.pending.end - self.pending.start;
        self.stats.confirmed += 1;
        self.stats.total_wait_frames += wait;
        self.stats.brief_return_frames += self.brief;
        if wait > self.stats.max_wait_frames {
            self.stats.max_wait_frames = wait;
            self.longest = Some(RecoveredWait {
                span: self.pending.clone(),
                brief_frames: self.brief,
                missing: self.pending_missing,
            });
        }
        self.discontinuity();
    }

    pub(super) fn miss(&mut self, run: &Range<u64>) {
        self.advance(run.start);
        if self.pending.is_empty() {
            self.stats.episodes += 1;
            self.pending.start = run.start;
        } else {
            // advance() has already closed any window of at least 10 ms.
            self.brief += run.start - self.pending.end;
        }
        self.pending.end = run.end;
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::audio::{BlockCoverage, SharedGaps};

    fn block(first: u64, missing: &[usize]) -> BlockCoverage {
        let mut block = BlockCoverage {
            first,
            oldest: first,
            latest: first.saturating_add(FRAMES as u64),
            missing: [0; FRAMES.div_ceil(64)],
        };
        for &i in missing {
            block.missing[i / 64] |= 1 << (i % 64);
        }
        block
    }

    #[test]
    fn require_a_full_window_before_the_next_miss_on_either_track() {
        let mut gaps = SharedGaps::default();
        for (i, (left, right)) in [
            (&[0][..], &[][..]),
            (&[], &[0]), // 479 good frames
            (&[1], &[]), // 480 good frames
            (&[], &[]),
        ]
        .into_iter()
        .enumerate()
        {
            let first = 100 + (i * FRAMES) as u64;
            assert_eq!(
                gaps.observe(&block(first, left), &block(first, right)),
                Some(0)
            );
        }
        assert_eq!(
            gaps.interruptions(),
            InterruptionStats {
                episodes: 2,
                confirmed: 2,
                total_wait_frames: 482,
                max_wait_frames: 481,
                brief_return_frames: 479,
            }
        );
        assert!(gaps.recovery().is_none());
        assert_eq!(gaps.longest_confirmed_wait(), Some((0..481, 479)));
    }

    #[test]
    fn longest_confirmed_wait_keeps_first_tie_and_excludes_an_open_tail() {
        let mut gaps = SharedGaps::default();
        let origin = u64::MAX - 8 * FRAMES as u64;
        for (i, missing) in [
            &[16, 17][..],
            &[],
            &[6, 7],
            &[],
            &[2, 9],
            &[],
            &[10, 24],
        ]
        .into_iter()
        .enumerate()
        {
            let first = origin + (i * FRAMES) as u64;
            gaps.observe(&block(first, missing), &block(first, &[]));
            let expected = match i {
                0 => None,
                1..=4 => Some((16..18, 0)),
                _ => Some((1922..1930, 6)),
            };
            assert_eq!(gaps.longest_confirmed_wait(), expected);
        }
        // Rewinding a read breaks the correspondence with output offsets.
        gaps.observe(&block(0, &[]), &block(0, &[]));
        assert_eq!(gaps.longest_confirmed_wait(), None);
        assert_eq!(gaps.interruptions().max_wait_frames, 8);
    }

    #[test]
    fn separate_sources_across_words_after_an_exact_window() {
        let mut gaps = SharedGaps::default();
        for (i, (left, right)) in [
            (&[0][..], &[][..]),
            (&[1, 2, 63, 64, 479], &[2, 63, 65, 479]),
            (&[], &[]),
        ]
        .into_iter()
        .enumerate()
        {
            let first = 9000 + (i * FRAMES) as u64;
            gaps.observe(&block(first, left), &block(first, right)).unwrap();
        }
        assert_eq!(gaps.interruptions().confirmed, 2);
        assert_eq!(
            gaps.longest_confirmed_wait_detail(),
            Some(RecoveredWait {
                span: 481..960,
                brief_frames: 473,
                missing: [2, 1, 3],
            })
        );
    }

    #[test]
    fn count_only_short_returns_within_confirmed_waits() {
        let mut gaps = SharedGaps::default();
        // The first wait includes two brief returns, then a full window.
        gaps.observe(&block(0, &[0, 5]), &block(0, &[10]));
        gaps.observe(&block(480, &[]), &block(480, &[]));
        assert_eq!(gaps.interruptions().brief_return_frames, 8);
        // A later unresolved interruption cannot change the confirmed count.
        gaps.observe(&block(960, &[0, 479]), &block(960, &[]));
        assert_eq!(gaps.interruptions().brief_return_frames, 8);
        // A skipped read must discard the candidate and its 478 good frames.
        gaps.observe(&block(2000, &[0, 2]), &block(2000, &[]));
        gaps.observe(&block(2480, &[]), &block(2480, &[]));
        let stats = gaps.interruptions();
        assert_eq!((stats.episodes, stats.confirmed), (3, 2));
        assert_eq!((stats.total_wait_frames, stats.brief_return_frames), (14, 9));
    }

    #[test]
    fn discontinuous_reads_cannot_confirm_an_earlier_return() {
        let mut gaps = SharedGaps::default();
        for first in [0, 481, 0] {
            let gap = block(first, &[0]);
            gaps.observe(&gap, &gap);
        }
        let clean = block(480, &[]);
        assert_eq!(gaps.observe(&clean, &block(481, &[])), None);
        assert_eq!(
            gaps.observe(&block(u64::MAX, &[]), &block(u64::MAX, &[])),
            None
        );
        assert_eq!(gaps.interruptions().confirmed, 0);
        gaps.observe(&clean, &clean);
        assert_eq!(
            gaps.interruptions(),
            InterruptionStats {
                episodes: 3,
                confirmed: 1,
                total_wait_frames: 1,
                max_wait_frames: 1,
                brief_return_frames: 0,
            }
        );
    }

    #[test]
    fn keep_counting_after_trace_overflow_and_across_word_edges() {
        let mut gaps = SharedGaps::traced();
        let start = u64::MAX - 200 * FRAMES as u64;
        for i in 0..100 {
            let first = start + i * 960;
            let gap = block(first, &[63, 64, 479]);
            let clean = block(first + 480, &[]);
            gaps.observe(&gap, &gap);
            gaps.observe(&clean, &clean);
        }
        assert!(gaps.trace().unwrap().1 > 0);
        assert_eq!(
            gaps.interruptions(),
            InterruptionStats {
                episodes: 100,
                confirmed: 100,
                total_wait_frames: 41700,
                max_wait_frames: 417,
                brief_return_frames: 41400,
            }
        );
    }
}
