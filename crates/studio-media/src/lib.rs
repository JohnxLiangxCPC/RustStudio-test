//! Platform-neutral media contracts and CPU reference sources.

pub mod avc;
pub mod codec;
pub mod frame;

pub const SAMPLE_RATE: u32 = 48_000;
pub type Stereo = [f32; 2];

/// A frame and its matching audio interval on the same integer timeline.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct FrameTime {
    pub index: u64,
    pub fps: std::num::NonZeroU32,
    pub first_sample: u64,
    pub sample_count: usize,
}

pub trait VideoSource {
    fn dimensions(&self) -> (usize, usize);
    /// Fill one tightly packed RGB24 frame in row-major order.
    fn render(&self, time: FrameTime, rgb: &mut [u8]);
}

pub trait AudioSource {
    /// Fill interleaved stereo at SAMPLE_RATE, starting at first_sample.
    fn render_audio(&self, first_sample: u64, buffer: &mut [Stereo]);
}
