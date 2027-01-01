//! Streaming counts for interruptions on either input. A short return
//! followed by another miss is part of the same interruption.
use super::{FRAMES, MixBlock};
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
    /// First covered frame after each input's last miss in this wait,
    /// on the same timeline as span. None means uninterrupted in this wait.
    /// Coverage continues through the entire joint confirmation window.
    pub input_returns: [Option<u64>; 2],
    /// Leading exact zeros in the confirming 10 ms, by input then channel.
    /// None if PCM was unavailable. Silence still counts as received audio.
    pub leading_zeros: Option<[[u16; 2]; 2]>,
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
    input_returns: [Option<u64>; 2],
    leading_zeros: Option<[[u16; 2]; 2]>,
}

impl Tracker {
    pub(super) fn discontinuity(&mut self) {
        // Keep the episode in the totals, but never infer availability
        // through skipped reads or when replaying an earlier interval.
        self.pending = 0..0;
        self.brief = 0;
        self.pending_missing = [0; 3];
        self.input_returns = [None; 2];
        self.leading_zeros = None;
    }

    pub(super) fn missing_word(&mut self, base: u64, left: u64, right: u64) {
        // A later miss on the same input replaces a brief return. The
        // other input may have stayed covered across several words.
        for (end, mask) in self.input_returns.iter_mut().zip([left, right]) {
            if mask != 0 {
                *end = Some(base + u64::from(64 - mask.leading_zeros()));
            }
        }
        self.pending_missing[0] += u64::from((left & !right).count_ones());
        self.pending_missing[1] += u64::from((right & !left).count_ones());
        self.pending_missing[2] += u64::from((left & right).count_ones());
    }

    pub(super) fn advance(&mut self, until: u64, first: u64, pcm: Option<&[MixBlock; 2]>) {
        if self.pending.is_empty() {
            return;
        }
        let present = (until - self.pending.end).min(FRAMES as u64) as usize;
        // A new miss before the end of the block discards a short candidate.
        if present < FRAMES && until - first < FRAMES as u64 {
            return;
        }
        let wait = self.pending.end - self.pending.start;
        if wait > self.stats.max_wait_frames && present > 0 {
            let previous = first.saturating_sub(self.pending.end) as usize;
            let skip = self.pending.end.saturating_sub(first) as usize;
            let take = present - previous;
            self.leading_zeros = self.leading_zeros.zip(pcm).map(|(mut counts, pcm)| {
                for (input, channels) in pcm.iter().zip(&mut counts) {
                    for (side, count) in channels.iter_mut().enumerate() {
                        if usize::from(*count) == previous {
                            *count += input[skip..skip + take]
                                .iter()
                                .take_while(|frame| frame[side] == 0.0)
                                .count() as u16;
                        }
                    }
                }
                counts
            });
        }
        if present < FRAMES {
            return;
        }
        self.stats.confirmed += 1;
        self.stats.total_wait_frames += wait;
        self.stats.brief_return_frames += self.brief;
        if wait > self.stats.max_wait_frames {
            self.stats.max_wait_frames = wait;
            self.longest = Some(RecoveredWait {
                span: self.pending.clone(),
                brief_frames: self.brief,
                missing: self.pending_missing,
                input_returns: self.input_returns,
                leading_zeros: self.leading_zeros,
            });
        }
        self.discontinuity();
    }

    pub(super) fn miss(&mut self, run: &Range<u64>, first: u64, pcm: Option<&[MixBlock; 2]>) {
        self.advance(run.start, first, pcm);
        if self.pending.is_empty() {
            self.stats.episodes += 1;
            self.pending.start = run.start;
        } else {
            // advance() has already closed any window of at least 10 ms.
            self.brief += run.start - self.pending.end;
        }
        self.pending.end = run.end;
        self.leading_zeros = Some([[0; 2]; 2]);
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
    fn measure_stereo_across_blocks_until_the_exact_next_miss() {
        let mut gaps = SharedGaps::default();
        let mut pcm = [[[-0.; 2]; FRAMES]; 2];
        pcm[0][31][0] = f32::MIN_POSITIVE;
        gaps.observe_with_pcm(&block(100, &[30]), &block(100, &[]), &pcm);
        assert!(gaps.longest_confirmed_wait_detail().is_none());
        pcm[0][0][1] = 0.25;
        pcm[1][30][0] = -0.5;
        pcm[1][31][1] = 1.;
        gaps.observe_with_pcm(&block(580, &[]), &block(580, &[31]), &pcm);
        let wait = gaps.longest_confirmed_wait_detail().unwrap();
        assert_eq!(wait.span, 30..31);
        assert_eq!(wait.missing, [1, 0, 0]);
        assert_eq!(wait.input_returns, [Some(31), None]);
        assert_eq!(wait.leading_zeros, Some([[0, 449], [479, 480]]));
        // A longer interruption replaces the short return. Missing PCM
        // for even part of its confirmation makes the counts unavailable.
        gaps.observe(&block(1060, &[0]), &block(1060, &[]));
        gaps.observe_with_pcm(&block(1540, &[]), &block(1540, &[]), &pcm);
        let wait = gaps.longest_confirmed_wait_detail().unwrap();
        assert_eq!(wait.span, 511..961);
        assert_eq!(wait.input_returns, [Some(961), Some(512)]);
        assert_eq!(wait.brief_frames, 448);
        assert_eq!(wait.leading_zeros, None);
    }

    #[test]
    fn last_return_on_each_input_excludes_short_recoveries_at_period_changes() {
        let origin = u64::MAX - 3 * FRAMES as u64;
        let mut gaps = SharedGaps::default();
        for i in 0..3 {
            let first = origin + (i * FRAMES) as u64;
            // Two shared 128-frame packets would not describe this case:
            // the second loss affects only the first input.
            let missing = |again| {
                (0..FRAMES)
                    .filter(|j| {
                        let pos = i * FRAMES + j;
                        (352..480).contains(&pos) || (again && (608..736).contains(&pos))
                    })
                    .collect::<Vec<_>>()
            };
            gaps.observe(&block(first, &missing(true)), &block(first, &missing(false)));
            if i < 2 {
                assert!(gaps.longest_confirmed_wait_detail().is_none());
            }
        }
        let wait = gaps.longest_confirmed_wait_detail().unwrap();
        assert_eq!(wait.span, 352..736);
        assert_eq!(wait.brief_frames, 128);
        assert_eq!(wait.missing, [128, 0, 128]);
        assert_eq!(wait.input_returns, [Some(736), Some(480)]);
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
                input_returns: [Some(960), Some(960)],
                leading_zeros: None,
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
