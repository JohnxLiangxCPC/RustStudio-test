//! Presence in the mixer, independent of gain, amplitude and file publication.
use super::{BlockCoverage, FRAMES};

/// Delay from the exclusive end of the longest shared outage to the start
/// of the first 50 ms of continuous coverage, in 48 kHz stereo frames.
/// An absent delay means that the corresponding run has not been confirmed.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct SharedRecovery {
    pub system: Option<u64>,
    pub microphone: Option<u64>,
    pub both: Option<u64>,
}

impl SharedRecovery {
    pub const WINDOW: u64 = 5 * FRAMES as u64;
}

/// The most recent missing run delimits the current candidate. Keep
/// the first confirmation until a strictly longer gap replaces the record.
#[derive(Default)]
pub(super) enum InputRecovery {
    #[default]
    Idle,
    Seeking,
    Confirmed(u64),
}

impl InputRecovery {
    pub(super) fn confirm(&mut self, end: u64, gaps: &super::GapStats) {
        if !matches!(self, Self::Seeking) {
            return;
        }
        let (start, len) = gaps.latest_run.expect("observed a gap");
        let candidate = start.saturating_add(len);
        if end.saturating_sub(candidate) >= SharedRecovery::WINDOW {
            let longest_end = gaps
                .longest_start
                .unwrap()
                .saturating_add(gaps.longest_frames);
            *self = Self::Confirmed(candidate - longest_end);
        }
    }
}

/// Each candidate is the start of a trailing run until it qualifies. Once
/// qualified it stays at the first such run, even if later packets drop.
pub(super) struct Tracker {
    next: u64,
    starts: [u64; 3],
}

impl Tracker {
    pub(super) fn new(first: u64, gap_end: u64) -> Self {
        Self {
            next: first,
            starts: [gap_end; 3],
        }
    }

    pub(super) fn observe(&mut self, a: &BlockCoverage, b: &BlockCoverage, end: u64) -> bool {
        if self.next.saturating_sub(self.starts[2]) >= SharedRecovery::WINDOW {
            return true;
        }
        if a.first != self.next {
            return false;
        }
        for (word, (&left, &right)) in a.missing.iter().zip(&b.missing).enumerate() {
            if left | right == 0 {
                continue;
            }
            let base = a.first + word as u64 * 64;
            for (start, mask) in self.starts.iter_mut().zip([left, right, left | right]) {
                if mask == 0 {
                    continue;
                }
                let first = base + u64::from(mask.trailing_zeros());
                if first.saturating_sub(*start) < SharedRecovery::WINDOW {
                    // Only the prefix could complete 50 ms within this word.
                    // Ignore misses preceding the chosen gap's end.
                    let last_end = base + u64::from(64 - mask.leading_zeros());
                    *start = (*start).max(last_end);
                }
            }
        }
        self.next = end;
        true
    }

    pub(super) fn snapshot(&self, gap_end: u64) -> SharedRecovery {
        let [system, microphone, both] = self
            .starts
            .map(|start| (self.next - start >= SharedRecovery::WINDOW).then_some(start - gap_end));
        SharedRecovery {
            system,
            microphone,
            both,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::audio::SharedGaps;

    use super::super::TimelineBuffer;

    fn read(input: &mut TimelineBuffer, first: u64) {
        input.read(first, &mut [[0.; 2]; FRAMES]);
    }

    #[test]
    fn own_recovery_counts_silent_pcm_and_confirms_before_a_tied_gap() {
        let mut input = TimelineBuffer::default();
        // Ten missing, 2399 present, one missing, 2400 present, ten missing.
        input.push(10, &[[0.; 2]; 2399]);
        input.push(2410, &[[0.; 2]; 2400]);
        input.push(4820, &[[0.; 2]; 460]);
        for i in 0..10 {
            read(&mut input, i * 480);
            assert_eq!(input.recovery_delay(), None);
        }
        read(&mut input, 4800);
        assert_eq!(input.recovery_delay(), Some(2400));
        read(&mut input, 5280);
        assert_eq!(input.recovery_delay(), None);
        input.push(5760, &[[0.; 2]; 2400]);
        for i in 0..5 {
            read(&mut input, 5760 + i * 480);
        }
        assert_eq!(input.recovery_delay(), Some(0));
    }

    #[test]
    fn own_recovery_never_counts_replays_or_unobserved_time() {
        for skip in [0, 1] {
            let mut input = TimelineBuffer::default();
            input.push(480, &[[0.; 2]; 4800]);
            for i in 0..5 {
                read(&mut input, i * 480);
            }
            read(&mut input, 1920);
            read(&mut input, 2160);
            assert_eq!(input.recovery_delay(), None);
            for i in 0..5 {
                read(&mut input, 2640 + skip + i * 480);
            }
            assert_eq!(input.recovery_delay(), (skip == 0).then_some(0));
        }
    }

    fn block(first: u64, missing: impl Fn(u64) -> bool) -> BlockCoverage {
        let mut mask = [0; FRAMES.div_ceil(64)];
        for i in 0..FRAMES {
            if missing(first + i as u64) {
                mask[i / 64] |= 1 << (i % 64);
            }
        }
        BlockCoverage {
            first,
            oldest: first,
            latest: first + FRAMES as u64,
            missing: mask,
        }
    }

    #[test]
    fn individual_runs_need_not_overlap_and_late_misses_do_not_move_them() {
        let mut gaps = SharedGaps::default();
        assert_eq!(gaps.recovery(), None);
        // System qualifies at 2465 just before its next missing sample.
        // Microphone starts later. Both require a fresh run after 2470.
        for first in (0..5280).step_by(FRAMES) {
            let a = block(first, |n| n < 65 || (2465..2470).contains(&n) || n == 4900);
            let b = block(first, |n| n < 93 || n == 4900);
            gaps.observe(&a, &b).unwrap();
            if first == 1920 {
                assert_eq!(gaps.recovery().unwrap().system, None);
            }
            if first == 2400 {
                let r = gaps.recovery().unwrap();
                assert_eq!((r.system, r.microphone, r.both), (Some(0), Some(28), None));
            }
        }
        assert_eq!(gaps.recovery().unwrap().both, Some(2405));
        assert_eq!(gaps.longest(), Some(0..65));
    }

    #[test]
    fn skipped_time_invalidates_partial_recovery_and_a_new_peak_restarts_it() {
        let mut gaps = SharedGaps::default();
        for first in [0, 960] {
            let input = block(first, |n| n < 12);
            gaps.observe(&input, &input).unwrap();
        }
        assert_eq!(gaps.recovery(), None);
        let origin = u64::MAX - 7 * FRAMES as u64;
        for i in 0..7 {
            let input = block(origin + i * FRAMES as u64, |n| n - origin < 481);
            gaps.observe(&input, &input).unwrap();
            assert_eq!(gaps.recovery().unwrap().both, (i == 6).then_some(0));
        }
    }

    #[test]
    fn recovery_matches_per_sample_oracle_with_ties_and_truncated_trace() {
        for seed in 0..32u64 {
            let mut gaps = SharedGaps::traced();
            let mut pcm = Vec::new();
            for first in (0..14400).step_by(FRAMES) {
                let lost = |n: u64, side: u64| {
                    (n < 256 && n.is_multiple_of(2))
                        || (400 + seed..500 + seed).contains(&n)
                        || (4120..4220).contains(&n)
                        || (7500..8123).contains(&n)
                        || (n + seed * (side + 3)) % (2777 + side * 55) < 13
                };
                let a = block(first, |n| lost(n, 0));
                let b = block(first, |n| lost(n, 1));
                gaps.observe(&a, &b).unwrap();
                for n in first..first + FRAMES as u64 {
                    pcm.push([!lost(n, 0), !lost(n, 1)]);
                }
                let mut longest = 0..0;
                let mut start = 0;
                for (i, present) in pcm.iter().enumerate() {
                    if present[0] || present[1] {
                        start = i + 1;
                    } else if i + 1 - start > longest.len() {
                        longest = start..i + 1;
                    }
                }
                let mut runs = [0; 3];
                let mut expected = [None; 3];
                for (i, &[a, b]) in pcm[longest.end..].iter().enumerate() {
                    for (j, present) in [a, b, a && b].into_iter().enumerate() {
                        runs[j] = if present { runs[j] + 1 } else { 0 };
                        if runs[j] == SharedRecovery::WINDOW && expected[j].is_none() {
                            expected[j] = Some(i as u64 + 1 - SharedRecovery::WINDOW);
                        }
                    }
                }
                let r = gaps.recovery().unwrap();
                assert_eq!([r.system, r.microphone, r.both], expected);
            }
            assert!(gaps.trace().unwrap().1 > 0);
        }
    }
}
