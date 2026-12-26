//! One-second white flashes and 10 ms stereo pulses for native encoders.
use studio_media::Stereo;

pub fn frame(
    index: u32,
    profile: impl Into<studio_media::codec::RecordingMode>,
) -> (Vec<u8>, Box<[Stereo; 1600]>) {
    let profile = profile.into();
    let flash = index.is_multiple_of(profile.fps());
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
