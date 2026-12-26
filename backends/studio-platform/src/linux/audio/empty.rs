//! Declared positions of sized SPA_CHUNK_FLAG_EMPTY buffers. Never access
//! their payload. Only a contiguous sequence has a single measurable span.
use super::{ChunkFlags, DataType};
use pipewire::spa::buffer::Data;

pub(super) const EMPTY: ChunkFlags = ChunkFlags::from_bits_retain(2);

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum EmptySpan {
    #[default]
    None,
    Untraced,
    Corrupt,
    Layout,
    Clock,
    Disjoint,
    Positioned {
        first: u64,
        frames: u64,
        chunks: u32,
    },
}

impl EmptySpan {
    pub(super) fn observe(
        &mut self,
        plane: &Data,
        tracing: bool,
        clock: impl FnOnce() -> Option<u64>,
    ) {
        let chunk = plane.chunk();
        if chunk.size() == 0 || !chunk.flags().intersects(EMPTY) {
            return;
        }
        if !tracing {
            *self = Self::Untraced;
        } else if chunk.flags().contains(ChunkFlags::CORRUPTED) {
            *self = Self::Corrupt;
        } else if !matches!(plane.type_(), DataType::MemFd | DataType::MemPtr) {
            *self = Self::Layout;
        } else {
            self.append(
                chunk.offset(),
                chunk.size(),
                chunk.stride(),
                plane.as_raw().maxsize,
                clock,
            );
        }
    }

    fn append(
        &mut self,
        offset: u32,
        size: u32,
        stride: i32,
        capacity: u32,
        clock: impl FnOnce() -> Option<u64>,
    ) {
        if !matches!(self, Self::None | Self::Positioned { .. }) {
            return;
        }
        // Same mapping bounds as PCM, without dereferencing data that the
        // graph has explicitly marked as neutral.
        if !matches!(stride, 0 | 8)
            || size == 0
            || !size.is_multiple_of(8)
            || capacity as usize > isize::MAX as usize
            || offset.checked_add(size).is_none_or(|end| end > capacity)
        {
            *self = Self::Layout;
            return;
        }
        let length = u64::from(size / 8);
        let Some(start) = clock().filter(|s| s.checked_add(length).is_some()) else {
            *self = Self::Clock;
            return;
        };
        match *self {
            Self::None => {
                *self = Self::Positioned {
                    first: start,
                    frames: length,
                    chunks: 1,
                }
            }
            Self::Positioned {
                first,
                frames,
                chunks,
            } if first + frames == start && chunks < u32::MAX => {
                *self = Self::Positioned {
                    first,
                    frames: frames + length,
                    chunks: chunks + 1,
                };
            }
            _ => *self = Self::Disjoint,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn require_stereo_layout_and_in_bounds_declarations_before_clock() {
        for (offset, size, stride) in [
            (0, 0, 8),
            (0, 7, 8),
            (0, 8, 4),
            (1, 16, 8),
            (u32::MAX, 8, 0),
        ] {
            let mut span = EmptySpan::None;
            span.append(offset, size, stride, 16, || unreachable!());
            assert_eq!(span, EmptySpan::Layout);
        }
        let mut span = EmptySpan::None;
        span.append(8, 8, 0, 16, || Some(0));
        span.append(0, 16, 8, 16, || Some(1));
        assert_eq!(
            span,
            EmptySpan::Positioned {
                first: 0,
                frames: 3,
                chunks: 2
            }
        );
    }

    #[test]
    fn never_bridge_a_hole_overlap_or_failed_clock() {
        for next in [None, Some(511), Some(513), Some(u64::MAX)] {
            let mut span = EmptySpan::None;
            span.append(0, 4096, 8, 4096, || Some(0));
            span.append(0, 4096, 8, 4096, || next);
            span.append(0, 4096, 8, 4096, || unreachable!());
            assert_eq!(
                span,
                match next {
                    None | Some(u64::MAX) => EmptySpan::Clock,
                    _ => EmptySpan::Disjoint,
                }
            );
        }
    }
}
