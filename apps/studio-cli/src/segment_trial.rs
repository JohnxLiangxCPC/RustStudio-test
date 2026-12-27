//! Shared Media Foundation and VideoToolbox segment trial source.
use crate::RecordingProfile;
use std::io;
use studio_media::Stereo;

pub const TRIAL_FRAMES: u32 = 63;

/// Two one-second cuts and a short tail. Every 1600-sample interval
/// contains 25 left and 50 right tone periods.
pub fn generate(
    profile: RecordingProfile,
    mut write: impl FnMut(u32, &[u8], &[Stereo; 1600]) -> io::Result<()>,
) -> io::Result<()> {
    let pixels = profile.width() * profile.height();
    let mut image = vec![0; profile.nv12_bytes()];
    let pcm = std::array::from_fn(|i| {
        let phase = std::f32::consts::TAU * (i % 64) as f32 / 64.0;
        [0.4 * phase.sin(), 0.2 * (2.0 * phase).sin()]
    });
    for index in 0..TRIAL_FRAMES {
        // Unique Y/U pair per frame with disjoint ±4 decoder tolerances.
        image[..pixels].fill(32 + 20 * (index % 9) as u8);
        image[pixels..]
            .as_chunks_mut::<2>()
            .0
            .fill([72 + 12 * (index / 9) as u8, 168]);
        write(index, &image, &pcm)?;
    }
    Ok(())
}

#[cfg(test)]
pub(crate) mod tests;

#[cfg(all(
    test,
    any(
        windows,
        all(
            target_os = "macos",
            feature = "macos-capture",
            feature = "macos-codecs"
        )
    )
))]
pub(crate) mod minute;
