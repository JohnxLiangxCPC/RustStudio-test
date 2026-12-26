//! Shared application models and timing, independent of the platform backend.

pub mod audio;
pub mod flv;
pub mod output;
pub mod recording;
pub mod router;
pub mod scene;
pub use studio_media::{AudioSource, FrameTime, SAMPLE_RATE, VideoSource};

pub use scene::SceneDraft;

/// Compute both boundaries from the origin so rounding cannot accumulate.
pub fn timeline(seconds: u32, fps: std::num::NonZeroU32) -> impl Iterator<Item = FrameTime> {
    let sample = move |index: u64| {
        (u128::from(index) * u128::from(SAMPLE_RATE) / u128::from(fps.get())) as u64
    };
    (0..u64::from(seconds) * u64::from(fps.get())).map(move |index| {
        let first_sample = sample(index);
        FrameTime {
            index,
            fps,
            first_sample,
            sample_count: (sample(index + 1) - first_sample) as usize,
        }
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn audio_intervals_are_contiguous_even_at_fractional_samples_per_frame() {
        for fps in [30, 59, 60] {
            let mut next = 0;
            for frame in timeline(2, fps.try_into().unwrap()) {
                assert_eq!(frame.first_sample, next);
                next += frame.sample_count as u64;
            }
            assert_eq!(next, 96_000);
        }
    }
}
