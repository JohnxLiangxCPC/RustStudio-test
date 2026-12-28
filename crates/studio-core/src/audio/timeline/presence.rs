//! One bit per retained stereo frame. Word and sample rings wrap together.
use super::{CAPACITY, FRAMES};
use std::ops::Range;

const WORDS: usize = CAPACITY / 64;
const _: () = assert!(CAPACITY.is_multiple_of(64));
const BLOCK_WORDS: usize = FRAMES.div_ceil(64);

pub(super) struct Presence(Box<[u64; WORDS]>);

impl Default for Presence {
    fn default() -> Self {
        Self(Box::new([0; WORDS]))
    }
}

// The low n bits, including empty and complete words.
pub(super) fn prefix(n: usize) -> u64 {
    !u64::MAX.checked_shl(n as u32).unwrap_or(0)
}

// Padding bits in the final word are never missing sample positions.
pub(super) const ALL_MISSING: [u64; BLOCK_WORDS] = {
    let mut mask = [u64::MAX; BLOCK_WORDS];
    mask[BLOCK_WORDS - 1] = u64::MAX >> (BLOCK_WORDS * 64 - FRAMES);
    mask
};

impl Presence {
    /// The caller must first check the absolute retention window.
    pub fn contains(&self, slot: usize) -> bool {
        self.0[slot / 64] & (1 << (slot % 64)) != 0
    }

    /// A single contiguous part of a packet or a skipped interval.
    pub fn mark(&mut self, range: Range<usize>, present: bool) {
        if range.is_empty() {
            return;
        }
        let first = range.start / 64;
        let last = (range.end - 1) / 64;
        let left = u64::MAX << (range.start % 64);
        let right = prefix(range.end - last * 64);
        let value = if present { u64::MAX } else { 0 };
        let mut apply = |index: usize, mask: u64| {
            let word = &mut self.0[index];
            *word = (*word & !mask) | (value & mask);
        };
        if first == last {
            apply(first, left & right);
        } else {
            apply(first, left);
            apply(last, right);
            self.0[first + 1..last].fill(value);
        }
    }

    /// Align the ring to output offset zero. Clip to the retention window
    /// before exposing bits, including on repeated reads and near u64::MAX.
    pub fn missing(&self, first: u64, oldest: u64, latest: u64) -> [u64; BLOCK_WORDS] {
        let start = (first % CAPACITY as u64) as usize;
        let shift = start % 64;
        let from = oldest.saturating_sub(first).min(FRAMES as u64) as usize;
        let to = latest.saturating_sub(first).min(FRAMES as u64) as usize;
        if from >= to {
            return ALL_MISSING;
        }
        std::array::from_fn(|i| {
            let base = i * 64;
            let index = (start / 64 + i) % WORDS;
            let mut bits = self.0[index] >> shift;
            if shift != 0 {
                bits |= self.0[(index + 1) % WORDS] << (64 - shift);
            }
            let visible = prefix(to.saturating_sub(base)) & !prefix(from.saturating_sub(base));
            !(bits & visible) & prefix(FRAMES - base)
        })
    }
}
