//! Coalesce observed events between valid PCM packets. These are not counts
//! of lost samples. One discontinuity can have several independent markers.
use super::{ChunkFlags, MetaHeaderFlags};
use std::fmt;

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct GapReasons(u16);

impl GapReasons {
    // Only HEADER refers to the accepted packet. SKIPPED refers to a
    // DISCONT on a buffer that did not supply any accepted PCM.
    pub const HEADER: Self = Self(1);
    const SKIPPED: Self = Self(1 << 1);
    const GAP: Self = Self(1 << 2);
    const HEADER_CORRUPT: Self = Self(1 << 3);
    const CHUNK_CORRUPT: Self = Self(1 << 4);
    const ZERO_SIZE: Self = Self(1 << 5);
    const EMPTY_ZERO: Self = Self(1 << 9);
    const EMPTY_SIZED: Self = Self(1 << 10);
    const NO_CLOCK: Self = Self(1 << 6);
    pub(super) const PAUSE: Self = Self(1 << 7);
    pub(super) const ROUTE: Self = Self(1 << 8);

    pub fn marked(self) -> bool {
        self.0 != 0
    }

    pub(super) fn insert(&mut self, reason: Self) {
        self.0 |= reason.0;
    }

    pub(super) fn skip_header(&mut self, flags: MetaHeaderFlags) -> bool {
        let gap = flags.contains(MetaHeaderFlags::GAP);
        let corrupt = flags.contains(MetaHeaderFlags::CORRUPTED);
        if gap {
            self.insert(Self::GAP);
        }
        if corrupt {
            self.insert(Self::HEADER_CORRUPT);
        }
        gap || corrupt
    }

    pub(super) fn skip_chunk(&mut self, size: u32, flags: ChunkFlags) -> bool {
        // libspa-rs 0.10 does not name SPA_CHUNK_FLAG_EMPTY yet.
        let flagged = flags.intersects(super::empty::EMPTY);
        let corrupt = flags.contains(ChunkFlags::CORRUPTED);
        // Keep all three cases distinct even if several skips precede one
        // valid packet. Size here is a declaration, not verified PCM.
        match (size, flagged) {
            (0, false) => self.insert(Self::ZERO_SIZE),
            (0, true) => self.insert(Self::EMPTY_ZERO),
            (_, true) => self.insert(Self::EMPTY_SIZED),
            (_, false) => {}
        }
        if corrupt {
            self.insert(Self::CHUNK_CORRUPT);
        }
        size == 0 || flagged || corrupt
    }

    pub(super) fn skipped(&mut self, discont: bool) {
        if discont {
            self.insert(Self::SKIPPED);
        }
    }

    pub(super) fn untimed(&mut self, discont: bool) {
        self.skipped(discont);
        self.insert(Self::NO_CLOCK);
    }
}

impl fmt::Display for GapReasons {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        if !self.marked() {
            return f.write_str("none");
        }
        let mut separator = "";
        for (flag, name) in [
            (Self::HEADER, "header"),
            (Self::SKIPPED, "skipped_header"),
            (Self::GAP, "gap"),
            (Self::HEADER_CORRUPT, "header_corrupt"),
            (Self::CHUNK_CORRUPT, "chunk_corrupt"),
            (Self::ZERO_SIZE, "zero_size"),
            (Self::EMPTY_ZERO, "empty_zero"),
            (Self::EMPTY_SIZED, "empty_sized"),
            (Self::NO_CLOCK, "no_clock"),
            (Self::PAUSE, "pause"),
            (Self::ROUTE, "route"),
        ] {
            if self.0 & flag.0 != 0 {
                f.write_str(separator)?;
                f.write_str(name)?;
                separator = "+";
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn pending_reasons_never_reject_the_next_valid_chunk() {
        let mut gap = GapReasons::default();
        assert_eq!(gap.to_string(), "none");
        assert!(gap.skip_header(MetaHeaderFlags::GAP | MetaHeaderFlags::CORRUPTED));
        gap.skipped(true);
        assert!(gap.skip_chunk(0, ChunkFlags::CORRUPTED));
        gap.untimed(false);
        gap.insert(GapReasons::PAUSE);
        gap.insert(GapReasons::ROUTE);
        assert!(!gap.skip_header(MetaHeaderFlags::DISCONT));
        assert!(!gap.skip_chunk(8, ChunkFlags::empty()));
        gap.insert(GapReasons::HEADER);
        assert_eq!(
            gap.to_string(),
            "header+skipped_header+gap+header_corrupt+chunk_corrupt+zero_size+no_clock+pause+route"
        );
    }

    #[test]
    fn keep_distinct_sizes_and_flags_across_consecutive_skips() {
        let mut gap = GapReasons::default();
        for (size, flags) in [(4096, 2), (0, 0), (0, 3), (0, 2)] {
            assert!(gap.skip_chunk(size, ChunkFlags::from_bits_retain(flags)));
        }
        assert!(!gap.skip_chunk(4096, ChunkFlags::empty()));
        assert_eq!(
            gap.to_string(),
            "chunk_corrupt+zero_size+empty_zero+empty_sized"
        );
    }

    #[test]
    fn empty_and_corrupt_buffers_do_not_invent_header_flags() {
        for (size, flags, name) in [
            (8, ChunkFlags::from_bits_retain(2), "empty_sized"),
            (0, ChunkFlags::from_bits_retain(2), "empty_zero"),
            (0, ChunkFlags::empty(), "zero_size"),
            (8, ChunkFlags::CORRUPTED, "chunk_corrupt"),
        ] {
            let mut gap = GapReasons::default();
            assert!(gap.skip_chunk(size, flags));
            gap.skipped(false);
            assert_eq!(gap.to_string(), name);
        }
        let mut gap = GapReasons::default();
        gap.untimed(true);
        gap.untimed(true);
        assert_eq!(gap.to_string(), "skipped_header+no_clock");
    }
}
