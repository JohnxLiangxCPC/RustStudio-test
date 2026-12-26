//! Count corrected input that arrived after an underrun, without retaining
//! PCM or changing any sample already sent to the output.
use super::{CAPACITY, FRAMES};

/// Mutually exclusive counts by distance behind the consumed mix cursor.
/// This measures sample positions, not elapsed wall time.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct LateFrames {
    /// One to 480 stereo frames behind the cursor.
    pub within_10ms: u64,
    /// 481 to 2400 stereo frames behind the cursor.
    pub through_50ms: u64,
    /// 2401 to 9600 stereo frames behind the cursor.
    pub through_200ms: u64,
}

impl LateFrames {
    pub fn total(self) -> u64 {
        self.within_10ms + self.through_50ms + self.through_200ms
    }
}

// A non-aligned interval can straddle an extra word. Tag words by absolute
// position so neither skipped reads nor previous laps can create a match.
const WORDS: usize = CAPACITY.div_ceil(64) + 1;

#[derive(Clone, Copy, Default)]
struct Word {
    number: u64,
    bits: u64,
}

pub(super) struct Tracker {
    pending: Box<[Word; WORDS]>,
    pub counts: LateFrames,
}

impl Default for Tracker {
    fn default() -> Self {
        Self {
            pending: Box::new([Word::default(); WORDS]),
            counts: LateFrames::default(),
        }
    }
}

/// Visit at most two partial words and any full words between them.
/// The end is exclusive, including at the limit of the sample clock.
fn masks(mut start: u64, end: u64) -> impl Iterator<Item = (u64, u64)> {
    std::iter::from_fn(move || {
        if start >= end {
            return None;
        }
        let number = start / 64;
        let offset = start % 64;
        let len = (end - start).min(64 - offset);
        start += len;
        Some((number, (u64::MAX >> (64 - len)) << offset))
    })
}

impl Tracker {
    pub fn miss(&mut self, first: u64, end: u64) {
        for (number, mask) in masks(first, end) {
            let word = &mut self.pending[(number % WORDS as u64) as usize];
            if word.number != number {
                *word = Word { number, bits: 0 };
            }
            word.bits |= mask;
        }
    }

    pub fn observe(&mut self, first: u64, end: u64, cursor: u64) {
        let mut right = cursor;
        for (depth, count) in [
            (FRAMES, &mut self.counts.within_10ms),
            (5 * FRAMES, &mut self.counts.through_50ms),
            (CAPACITY, &mut self.counts.through_200ms),
        ] {
            let left = cursor.saturating_sub(depth as u64);
            for (number, mask) in masks(first.max(left), end.min(right)) {
                let word = &mut self.pending[(number % WORDS as u64) as usize];
                if word.number == number {
                    *count += u64::from((word.bits & mask).count_ones());
                    word.bits &= !mask;
                }
            }
            if first >= left {
                break;
            }
            right = left;
        }
    }
}
