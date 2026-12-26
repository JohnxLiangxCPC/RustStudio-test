//! One second fits in the shared interleaver's two-second backlog. Queue
//! compressed audio first, then feed pictures without buffering raw video.
use crate::{aac_probe, h264_probe};
use std::io;
use studio_core::recording::RecordingSession;
use studio_media::{
    SAMPLE_RATE,
    codec::{AudioEncoder, Track},
};

pub(super) fn feed(
    job: &mut RecordingSession,
    audio: &mut impl AudioEncoder<Error = io::Error>,
    leading: u32,
    mut encode: impl FnMut(&[u8], bool) -> io::Result<Vec<u8>>,
) -> io::Result<(u32, u32)> {
    let report = aac_probe::encode_tones(audio, leading, i64::from(SAMPLE_RATE), |packet| {
        job.push(Track::Audio, packet.pts.ticks, packet.payload.into())
    })?;
    h264_probe::for_each_frame(job.profile_30()?, |i, data, force| {
        let picture = encode(data, force)?;
        job.push(
            Track::Video,
            i64::from(i) * i64::from(SAMPLE_RATE / 30),
            picture,
        )
    })?;
    Ok(report)
}

#[cfg(all(target_os = "macos", feature = "macos-codecs"))]
pub fn run(
    path: &std::path::Path,
    profile: crate::RecordingProfile,
    require_hardware: bool,
) -> io::Result<()> {
    use studio_platform::macos::{aac::AacEncoder, h264::H264Encoder};
    if path.try_exists()? {
        return Err(io::Error::new(
            io::ErrorKind::AlreadyExists,
            "Recording directory exists.",
        ));
    }
    let mut audio = AacEncoder::new()?;
    let leading = audio.leading_frames();
    let mut job = RecordingSession::single_clip(path, profile, leading)?;
    let mut video = H264Encoder::new(profile, require_hardware)?;
    let hardware = video.hardware();
    let (packets, padding) = feed(&mut job, &mut audio, leading, |data, force| {
        video.encode(data, force)
    })?;
    if video.finish()? != h264_probe::FRAMES || audio.padding_frames() != Some(padding) {
        return Err(io::Error::other("Incomplete macOS encoder drain."));
    }
    job.finish(h264_probe::FRAMES)?;
    println!(
        "macOS MP4 {} hardware={hardware} frames=30 input=48000 packets={packets} leading={leading} padding={padding}",
        profile.name()
    );
    Ok(())
}
