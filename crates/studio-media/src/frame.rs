//! Native resource ownership and media clocks. No OS or runtime dependencies.

use std::num::NonZeroU32;

/// Signed media time, including negative decode timestamps and audio priming.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Timestamp {
    pub ticks: i64,
    pub ticks_per_second: NonZeroU32,
}

impl Timestamp {
    /// Convert an absolute timestamp, rounding toward negative infinity.
    /// Never accumulate rounded frame durations.
    pub fn rescale(self, rate: NonZeroU32) -> Option<Self> {
        let scaled = i128::from(self.ticks) * i128::from(rate.get());
        let ticks = scaled.div_euclid(i128::from(self.ticks_per_second.get()));
        Some(Self {
            ticks: ticks.try_into().ok()?,
            ticks_per_second: rate,
        })
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct PoolId {
    pub device: u64,
    pub generation: u64,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum PixelFormat {
    Bgra8,
    Rgba8,
    Nv12,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ColorSpace {
    Srgb,
    Rec709Limited,
    Rec709Full,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct VideoFormat {
    pub width: NonZeroU32,
    pub height: NonZeroU32,
    pub pixels: PixelFormat,
    pub color: ColorSpace,
}

/// The backend lease owns synchronization and resource return via Drop.
/// Its auto traits determine whether the frame can cross threads.
pub struct VideoFrame<Lease> {
    pool: PoolId,
    lease: Lease,
    pub format: VideoFormat,
    pub pts: Timestamp,
    /// Measured in the same units as pts.
    pub duration: NonZeroU32,
}

impl<Lease> VideoFrame<Lease> {
    pub fn new(
        pool: PoolId,
        lease: Lease,
        format: VideoFormat,
        pts: Timestamp,
        duration: NonZeroU32,
    ) -> Self {
        Self {
            pool,
            lease,
            format,
            pts,
            duration,
        }
    }

    pub fn pool(&self) -> PoolId {
        self.pool
    }

    /// Reject frames from a different device or an obsolete texture pool.
    pub fn lease_for(&self, current: PoolId) -> Option<&Lease> {
        (self.pool == current).then_some(&self.lease)
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Layout {
    Mono,
    Stereo,
    /// FL, FR, FC, LFE, left surround, right surround.
    Surround51,
    /// FL, FR, FC, LFE, back left, back right, side left, side right.
    Surround71,
}

impl Layout {
    pub fn channels(self) -> usize {
        match self {
            Self::Mono => 1,
            Self::Stereo => 2,
            Self::Surround51 => 6,
            Self::Surround71 => 8,
        }
    }
}

/// Borrowed interleaved PCM. The capture callback retains buffer ownership.
#[derive(Debug)]
pub struct AudioBlock<'a> {
    pub first_sample: u64,
    pub pts: Timestamp,
    pub sample_rate: NonZeroU32,
    layout: Layout,
    samples: &'a [f32],
}

impl<'a> AudioBlock<'a> {
    pub fn new(
        first_sample: u64,
        pts: Timestamp,
        sample_rate: NonZeroU32,
        layout: Layout,
        samples: &'a [f32],
    ) -> Option<Self> {
        if samples.is_empty() || !samples.len().is_multiple_of(layout.channels()) {
            return None;
        }
        Some(Self {
            first_sample,
            pts,
            sample_rate,
            layout,
            samples,
        })
    }

    pub fn layout(&self) -> Layout {
        self.layout
    }

    pub fn samples(&self) -> &'a [f32] {
        self.samples
    }

    pub fn frames(&self) -> usize {
        self.samples.len() / self.layout.channels()
    }
}
