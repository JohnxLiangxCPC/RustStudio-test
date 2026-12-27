//! Offline stereo encoder check. ADTS is added only for the diagnostic file.
use std::{
    io::{self, Write},
    num::NonZeroU32,
    path::Path,
};
use studio_media::{
    SAMPLE_RATE,
    codec::{AudioEncoder, EncodedPacket, EncoderOutput, Track},
    frame::{AudioBlock, Layout, Timestamp},
};

const INPUT: i64 = 96_000;
const FRAMES: u32 = 1024;

fn invalid(message: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

fn adts(bytes: usize) -> io::Result<[u8; 7]> {
    if !(1..=8184).contains(&bytes) {
        return Err(invalid("AAC payload does not fit one ADTS frame."));
    }
    let len = bytes + 7;
    // MPEG-4, no CRC, LC, frequency index 3, channel configuration 2,
    // 13-bit frame length, variable bit rate, one access unit.
    Ok([
        0xff,
        0xf1,
        0x4c,
        0x80 | (len >> 11) as u8,
        (len >> 3) as u8,
        (len << 5) as u8 | 0x1f,
        0xfc,
    ])
}

fn validate(next: &mut i64, input: i64, packet: &EncodedPacket) -> io::Result<()> {
    if packet.track != Track::Audio
        || packet.stream_id != 2
        || packet.config_version != 1
        || packet.pts.ticks_per_second.get() != SAMPLE_RATE
        || packet.pts.ticks != *next
        || packet.dts_ticks != *next
        || packet.duration.get() != FRAMES
        || *next >= input
    {
        return Err(invalid(
            "Unexpected AAC configuration, timestamp or duration.",
        ));
    }

    *next += i64::from(FRAMES);
    Ok(())
}

fn generate(
    path: &Path,
    encoder: &mut impl AudioEncoder<Error = io::Error>,
    leading: u32,
) -> io::Result<(u32, u32)> {
    if path.try_exists()? {
        return Err(io::Error::new(
            io::ErrorKind::AlreadyExists,
            "AAC output already exists.",
        ));
    }
    let parent = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    let mut file = tempfile::NamedTempFile::new_in(parent)?;
    let report = encode_tones(encoder, leading, INPUT, |packet| {
        file.write_all(&adts(packet.payload.len())?)?;
        file.write_all(&packet.payload)
    })?;
    file.as_file().sync_all()?;
    file.persist_noclobber(path).map_err(|e| e.error)?;
    Ok(report)
}

/// Feed complete ten-millisecond blocks and keep compressed audio unframed
/// until the choice of ADTS or MP4 output.
pub(super) fn encode_tones(
    encoder: &mut impl AudioEncoder<Error = io::Error>,
    leading: u32,
    input: i64,
    mut emit: impl FnMut(EncodedPacket) -> io::Result<()>,
) -> io::Result<(u32, u32)> {
    if input <= 0 || input % 480 != 0 {
        return Err(invalid("Expected complete tone blocks."));
    }
    let rate = NonZeroU32::new(SAMPLE_RATE).unwrap();
    let mut next = -i64::from(leading);
    let mut samples = [[0.0f32; 2]; 480];
    for first in (0..input).step_by(samples.len()) {
        for (offset, sample) in samples.iter_mut().enumerate() {
            // 750 and 1500 Hz have exact 64- and 32-sample periods.
            let position = (first as usize + offset) % 64;
            let phase = std::f32::consts::TAU * position as f32 / 64.0;
            *sample = [phase.sin() * 0.4, (2.0 * phase).sin() * 0.2];
        }
        encoder.submit(
            AudioBlock::new(
                first as u64,
                Timestamp {
                    ticks: first,
                    ticks_per_second: rate,
                },
                rate,
                Layout::Stereo,
                samples.as_flattened(),
            )
            .unwrap(),
        )?;
        loop {
            match encoder.poll_output()? {
                EncoderOutput::Pending => break,
                EncoderOutput::Drained => return Err(invalid("Unexpected early AAC drain.")),
                EncoderOutput::Packet(packet) => {
                    validate(&mut next, input, &packet)?;
                    emit(packet)?;
                }
            }
        }
    }
    encoder.begin_drain()?;
    loop {
        match encoder.poll_output()? {
            EncoderOutput::Pending => return Err(invalid("AAC stalled while draining.")),
            EncoderOutput::Drained => break,
            EncoderOutput::Packet(packet) => {
                validate(&mut next, input, &packet)?;
                emit(packet)?;
            }
        }
    }
    if !(input..input + i64::from(FRAMES)).contains(&next) {
        return Err(invalid(
            "AAC output does not cover the requested input after priming.",
        ));
    }
    Ok((
        ((next + i64::from(leading)) / i64::from(FRAMES)) as u32,
        (next - input) as u32,
    ))
}

#[cfg(all(target_os = "macos", feature = "macos-codecs"))]
pub fn run(path: &Path) -> io::Result<()> {
    let mut encoder = studio_platform::macos::aac::AacEncoder::new()?;
    let leading = encoder.leading_frames();
    let (packets, padding) = generate(path, &mut encoder, leading)?;
    println!(
        "AudioToolbox AAC-LC 48000 Hz stereo ADTS, input={INPUT} packets={packets} leading={leading} padding={padding}"
    );
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use studio_media::codec::Encoder;

    #[test]
    fn adts_header_encodes_exact_13_bit_size_and_stereo_lc() {
        for bytes in [1, 32, 2039, 2041, 4096, 8184] {
            let h = adts(bytes).unwrap();
            assert_eq!(&h[..3], &[0xff, 0xf1, 0x4c]);
            assert_eq!(h[3] >> 6, 2);
            assert_eq!(
                (u32::from_be_bytes(h[3..].try_into().unwrap()) >> 13) & 0x1fff,
                bytes as u32 + 7
            );
            assert_eq!((h[5] & 31, h[6]), (31, 252));
        }
        assert!(adts(0).is_err());
        assert!(adts(8185).is_err());
    }

    #[cfg(windows)]
    #[test]
    #[ignore = "requires Windows Media Foundation and FFmpeg"]
    fn windows_compare_aac_startup_with_and_without_priming() -> io::Result<()> {
        for lead in [0, 1600] {
            check_windows_markers(lead, false)?;
        }
        Ok(())
    }

    #[cfg(windows)]
    #[test]
    #[ignore = "requires Windows Media Foundation and FFmpeg"]
    fn windows_compare_aac_packet_preroll() -> io::Result<()> {
        use studio_platform::windows::encoder::AAC_FRAMES;

        for lead in [AAC_FRAMES, AAC_FRAMES * 2] {
            check_windows_markers(lead, true)?;
        }
        Ok(())
    }

    #[cfg(windows)]
    fn check_windows_markers(lead: usize, trim_packets: bool) -> io::Result<()> {
        use studio_platform::windows::encoder::{AAC_FRAMES, SoftwareCodecs};

        // Feed the same two stereo markers as the native container diagnostic.
        // One encoder run supplies both decoder inputs.
        let mut encoder = SoftwareCodecs::open()?;
        let mut packets = Vec::new();
        for block in 0..96_000usize.div_ceil(AAC_FRAMES) {
            let samples = std::array::from_fn(|i| {
                let position = block * AAC_FRAMES + i;
                let phase = position.saturating_sub(lead) % 48_000;
                let amplitude = if !(lead..96_000).contains(&position) || phase >= 480 {
                    0.0
                } else if phase % 48 < 24 {
                    0.25
                } else {
                    -0.25
                };
                [amplitude; 2]
            });
            packets.extend(encoder.audio(&samples)?);
        }
        packets.extend(encoder.finish()?.1);
        let priming = usize::from(packets.first().is_some_and(|p| p.ticks == -1024));
        assert_eq!(packets.len(), 94 + priming);
        for (index, packet) in packets.iter().enumerate() {
            assert_eq!(packet.ticks, (index as i64 - priming as i64) * 1024);
        }
        let root = tempfile::tempdir()?;
        let path = root.path().join("startup.aac");
        // Compare retaining the silent prefix while decoding (e.g. an MP4
        // presentation edit) with removing it from the compressed stream.
        let skip = if trim_packets {
            priming + lead / AAC_FRAMES
        } else {
            priming
        };
        for omitted in [0, skip] {
            let mut file = std::fs::File::create(&path)?;
            for packet in &packets[omitted..] {
                file.write_all(&adts(packet.bytes.len())?)?;
                file.write_all(&packet.bytes)?;
            }
            drop(file);
            let output = std::process::Command::new("ffmpeg")
                .args(["-nostdin", "-v", "error", "-xerror", "-f", "aac", "-i"])
                .arg(&path)
                .args(["-f", "f32le", "-"])
                .output()?;
            assert!(
                output.status.success(),
                "{}",
                String::from_utf8_lossy(&output.stderr)
            );
            let pcm = output.stdout;
            assert_eq!(pcm.len(), (packets.len() - omitted) * AAC_FRAMES * 8);
            for channel in 0..2 {
                let peak = |second: usize| {
                    let start =
                        lead + second * 48_000 + priming * AAC_FRAMES - omitted * AAC_FRAMES;
                    pcm[start * 8..(start + 480) * 8]
                        .as_chunks::<8>()
                        .0
                        .iter()
                        .map(|pair| {
                            f32::from_le_bytes(
                                pair[channel * 4..channel * 4 + 4].try_into().unwrap(),
                            )
                            .abs()
                        })
                        .fold(0.0_f32, f32::max)
                };
                let (first, second) = (peak(0), peak(1));
                eprintln!(
                    "AAC startup lead={lead} priming={priming} omitted={omitted} channel={channel} first={first:.6} second={second:.6}"
                );
                assert!(second >= 0.1);
                // Cold startup and discarded preroll are controls. Only
                // require the first pulse when decoding the prefix too.
                if lead != 0 && omitted <= priming {
                    assert!(first >= 0.1);
                }
            }
        }
        Ok(())
    }

    #[derive(Default)]
    struct Mock {
        submitted: i64,
        emitted: i64,
        drain: bool,
        truncate: bool,
    }

    impl AudioEncoder for Mock {
        fn submit(&mut self, block: AudioBlock<'_>) -> io::Result<()> {
            assert_eq!(block.first_sample, self.submitted as u64);
            assert_eq!(block.frames(), 480);
            assert_eq!(block.pts.ticks, self.submitted);
            if self.submitted == 0 {
                assert!((block.samples()[32] - 0.4).abs() < 1e-5);
                assert!((block.samples()[17] - 0.2).abs() < 1e-5);
            }
            self.submitted += 480;
            Ok(())
        }
    }

    impl Encoder for Mock {
        type Error = io::Error;
        fn begin_drain(&mut self) -> io::Result<()> {
            self.drain = true;
            Ok(())
        }
        fn poll_output(&mut self) -> io::Result<EncoderOutput> {
            if self.drain && (self.truncate || self.emitted >= self.submitted) {
                return Ok(EncoderOutput::Drained);
            }
            if !self.drain && self.emitted + 1024 > self.submitted {
                return Ok(EncoderOutput::Pending);
            }
            let ticks = self.emitted;
            self.emitted += 1024;
            Ok(EncoderOutput::Packet(EncodedPacket {
                stream_id: 2,
                track: Track::Audio,
                config_version: 1,
                pts: Timestamp {
                    ticks,
                    ticks_per_second: NonZeroU32::new(SAMPLE_RATE).unwrap(),
                },
                dts_ticks: ticks,
                duration: NonZeroU32::new(FRAMES).unwrap(),
                keyframe: true,
                payload: vec![0x11, 0x22].into(),
            }))
        }
    }

    #[test]
    fn single_clip_combines_both_streams_and_requires_complete_audio() {
        use crate::{RecordingProfile, clip_probe};
        use studio_core::recording::RecordingSession;
        let dir = tempfile::tempdir().unwrap();
        for truncate in [true, false] {
            let path = dir.path().join("clip");
            let mut job =
                RecordingSession::single_clip(&path, RecordingProfile::Hd30, 2112).unwrap();
            let mut audio = Mock {
                emitted: -2112,
                truncate,
                ..Mock::default()
            };
            let mut count = 0;
            let report = clip_probe::feed(&mut job, &mut audio, 2112, |_, force| {
                count += 1;
                Ok(if force {
                    vec![
                        0, 0, 1, 0x67, 66, 0, 31, 0, 0, 1, 0x68, 0x80, 0, 0, 1, 0x65, 1,
                    ]
                } else {
                    vec![0, 0, 1, 0x41, 1]
                })
            });
            if truncate {
                assert!(report.is_err());
                assert!(!path.exists());
            } else {
                assert_eq!(report.unwrap(), (49, 64));
                assert_eq!(count, 30);
                assert_eq!(job.finish(30).unwrap(), 1);
                assert!(path.join("00001.mp4").is_file());
            }
        }
    }

    #[test]
    fn only_complete_output_is_published_and_never_replaced() {
        let directory = tempfile::tempdir().unwrap();
        let file = directory.path().join("check.aac");
        let mut broken = Mock {
            truncate: true,
            ..Mock::default()
        };
        assert!(generate(&file, &mut broken, 0).is_err());
        assert_eq!(std::fs::read_dir(directory.path()).unwrap().count(), 0);
        let mut encoder = Mock {
            emitted: -2112,
            ..Mock::default()
        };
        assert_eq!(generate(&file, &mut encoder, 2112).unwrap(), (96, 192));
        let original = std::fs::read(&file).unwrap();
        assert_eq!(original.len(), 96 * 9);
        assert_eq!(
            generate(&file, &mut Mock::default(), 0).unwrap_err().kind(),
            io::ErrorKind::AlreadyExists
        );
        assert_eq!(std::fs::read(&file).unwrap(), original);
    }
}
