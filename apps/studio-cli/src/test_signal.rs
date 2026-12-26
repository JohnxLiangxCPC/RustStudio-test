//! One-second white flashes and 10 ms stereo pulses for native encoders.
use studio_media::Stereo;

pub fn frame(
    index: u32,
    profile: impl Into<studio_media::codec::RecordingMode>,
) -> (Vec<u8>, Box<[Stereo; 1600]>) {
    let profile = profile.into();
    marker(index.is_multiple_of(profile.fps()), profile)
}

#[cfg(any(test, windows))]
pub fn windows_trial(index: u32, with_lead: bool) -> (Vec<u8>, Box<[Stereo; 1600]>) {
    // Keep 60 pictures and 94 AAC packets. Move both transients together
    // within each second without changing any packet timestamps.
    let mode = crate::RecordingMode::Hd30;
    marker(index % mode.fps() == u32::from(with_lead), mode)
}

fn marker(
    flash: bool,
    profile: studio_media::codec::RecordingMode,
) -> (Vec<u8>, Box<[Stereo; 1600]>) {
    let mut nv12 = vec![128; profile.nv12_bytes()];
    nv12[..profile.width() * profile.height()].fill(if flash { 235 } else { 16 });
    let mut audio = Box::new([[0.0; 2]; 1600]);
    if flash {
        for (i, sample) in audio[..480].iter_mut().enumerate() {
            *sample = [if i % 48 < 24 { 0.25 } else { -0.25 }; 2];
        }
    }
    (nv12, audio)
}

#[test]
fn windows_trial_moves_both_markers_by_one_frame_only_when_requested() {
    for with_lead in [false, true] {
        for index in 0..60 {
            let (image, sound) = windows_trial(index, with_lead);
            let flash = if with_lead { [1, 31] } else { [0, 30] }.contains(&index);
            assert_eq!(image[0], if flash { 235 } else { 16 });
            for (i, pair) in sound.iter().enumerate() {
                let sample = if !flash || i >= 480 {
                    0.0
                } else if i % 48 < 24 {
                    0.25
                } else {
                    -0.25
                };
                assert_eq!(*pair, [sample; 2]);
            }
        }
    }
}
