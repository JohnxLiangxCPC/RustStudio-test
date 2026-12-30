//! Coalesce observed events between valid PCM packets. These are not counts
//! of lost samples. One discontinuity can have several independent markers.
use super::{ChunkFlags, MetaHeaderFlags};
use std::fmt;

/// Outcomes for one input in a complete intervening poll with at least
/// one audio callback on either stream. These bits never mark the next PCM.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct CallbackSkips(u16);

impl CallbackSkips {
    pub(super) const INACTIVE: Self = Self(1);
    pub(super) const NO_BUFFER: Self = Self(2);
    pub(super) const HEADER: Self = Self(4);
    const MULTIPLE: Self = Self(8);
    // Share the four chunk flags and their classification with the
    // packet-level gap report. Other bits are local to this poll.
    const CORRUPT: Self = Self(GapReasons::CHUNK_CORRUPT.0);
    const ZERO: Self = Self(GapReasons::ZERO_SIZE.0);
    const EMPTY_ZERO: Self = Self(GapReasons::EMPTY_ZERO.0);
    const EMPTY_SIZED: Self = Self(GapReasons::EMPTY_SIZED.0);
    pub(super) const NO_CLOCK: Self = Self(64);
    pub(super) const BEFORE_RESET: Self = Self(128);
    const PEER_PCM: Self = Self(256);

    /// The other input delivered PCM and this input recorded no local skip.
    pub fn peer_pcm_only(self) -> bool {
        self == Self::PEER_PCM
    }

    pub(super) fn with_peer_pcm(self, has_data: bool) -> Self {
        if has_data {
            Self(self.0 | Self::PEER_PCM.0)
        } else {
            self
        }
    }

    pub(super) fn chunk(size: u32, flags: ChunkFlags) -> Self {
        let mut reason = GapReasons::default();
        reason.skip_chunk(size, flags);
        Self(reason.0)
    }

    #[cfg(feature = "linux-pipewire-verify")]
    pub(super) fn planes(self, right: Self) -> Self {
        Self(self.0 | right.0)
    }

    pub(super) fn another(self, next: Self) -> Self {
        if self.0 == 0 {
            next
        } else {
            Self(self.0 | next.0 | Self::MULTIPLE.0)
        }
    }
}

impl fmt::Display for CallbackSkips {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        if self.0 == 0 {
            return f.write_str("peer_empty");
        }
        let mut separator = "";
        for (flag, name) in [
            (Self::INACTIVE, "inactive"),
            (Self::NO_BUFFER, "no_buffer"),
            (Self::HEADER, "header_skip"),
            (Self::ZERO, "zero_size"),
            (Self::EMPTY_ZERO, "empty_zero"),
            (Self::EMPTY_SIZED, "empty_sized"),
            (Self::CORRUPT, "chunk_corrupt"),
            (Self::NO_CLOCK, "no_clock"),
            (Self::BEFORE_RESET, "before_reset"),
            (Self::MULTIPLE, "multiple"),
            (Self::PEER_PCM, "peer_pcm"),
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
    /// At least one skipped chunk was flagged EMPTY with a nonzero declared size.
    pub const EMPTY_SIZED: Self = Self(1 << 10);
    const NO_CLOCK: Self = Self(1 << 6);
    /// PipeWire transitioned from Streaming to Paused before this packet.
    pub const PAUSE: Self = Self(1 << 7);
    pub(super) const ROUTE: Self = Self(1 << 8);

    pub fn marked(self) -> bool {
        self.0 != 0
    }

    /// The stream changed from Streaming to Paused before this packet.
    /// This flag alone cannot establish a device removal or process suspension.
    pub fn stream_paused(self) -> bool {
        self.0 & Self::PAUSE.0 != 0
    }

    /// One or more planes had SPA_CHUNK_FLAG_EMPTY since the previous packet.
    /// A zero-sized chunk without this flag is a separate observation.
    pub fn has_empty_chunk(self) -> bool {
        self.0 & (Self::EMPTY_SIZED.0 | Self::EMPTY_ZERO.0) != 0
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
    fn peer_pcm_alone_excludes_empty_polls_and_local_skips() {
        let peer = CallbackSkips::default();
        assert!(!peer.peer_pcm_only());
        assert!(peer.with_peer_pcm(true).peer_pcm_only());
        assert!(!CallbackSkips::NO_BUFFER.with_peer_pcm(true).peer_pcm_only());
    }

    #[test]
    fn only_a_stream_transition_sets_the_pause_marker() {
        let mut gap = GapReasons::HEADER;
        gap.insert(GapReasons::EMPTY_SIZED);
        gap.insert(GapReasons::ROUTE);
        assert!(!gap.stream_paused());
        gap.insert(GapReasons::PAUSE);
        assert!(gap.stream_paused());
        assert!(gap.has_empty_chunk());
    }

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
        assert!(gap.has_empty_chunk());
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
            assert_eq!(gap.has_empty_chunk(), name.starts_with("empty_"));
        }
        let mut gap = GapReasons::default();
        gap.untimed(true);
        gap.untimed(true);
        assert_eq!(gap.to_string(), "skipped_header+no_clock");
    }
}
