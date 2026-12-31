//! Exercise both published audio timelines at the first one-second video cut.
mod playback;
mod sync;
mod withdrawal;
use super::segment_decode::decode;
use super::*;
use std::{f64::consts::TAU, fs, num::NonZeroU32, ops::Range};

// Measured long gaps straddle both cuts or only the picture cut.
// The short gap straddles only the raw AAC ownership boundary.
const GAPS: [Range<usize>; 3] = [44_244..46_804, 44_426..46_474, 46_464..46_592];
const CUT: usize = 48_000;
const WIDTH: usize = 128;

fn publish(
    path: &Path,
    mode: RecordingMode,
    gap: &Range<usize>,
    edited: bool,
) -> io::Result<usize> {
    let control = crate::Control::linux_recording_with_trace(mode, None, None, false);
    let control = if edited {
        control.with_linux_aac_edits().unwrap()
    } else {
        control
    };
    let slots = mode.fps() * 6 / 5;
    let step = mode.ticks_per_frame() as usize;
    let frames = slots as usize * step;
    let progress = crate::record_with_progress(path, NonZeroU32::MIN, &control, |session| {
        let progress = session.progress();
        let mut encoder = Encoder::open_with(session, None)?;
        let layout = encoder.codecs.layout();
        for slot in 0..slots {
            let (picture, mut pcm) = crate::test_signal::frame(slot, mode);
            for (offset, pair) in pcm[..step].iter_mut().enumerate() {
                let at = slot as usize * step + offset;
                *pair = if gap.contains(&at) {
                    [0.; 2]
                } else {
                    [660., 440.].map(|hz| (0.25 * (TAU * hz * at as f64 / CUT as f64).sin()) as f32)
                };
            }
            encoder.frame(layout, picture, &pcm[..step], Duration::ZERO)?;
        }
        assert_eq!(encoder.finish(slots)?, 2);
        Ok(progress)
    })?;
    assert_eq!(control.completed_segments(), 2);
    assert_eq!(fs::read_dir(path)?.count(), 2);
    assert_eq!(
        progress.published_video_ticks(),
        (frames + AAC_DELAY) as u64
    );
    if gap.is_empty() {
        return Ok(frames);
    }
    // Raw segments own whole access units. With edits the published audio
    // changes files exactly at the video cut, 128 samples earlier.
    let seam = if edited {
        CUT
    } else {
        CUT.next_multiple_of(AAC_FRAMES)
    };
    let start = gap.start + AAC_DELAY;
    let end = gap.end + AAC_DELAY;
    let span = progress
        .published_audio_span(start as u64..end as u64)
        .unwrap();
    let first = if start < seam { 1 } else { 2 };
    let last = if end <= seam { 1 } else { 2 };
    assert_eq!((span.first.get(), span.last.get()), (first, last));
    assert_eq!(
        span.start,
        (if first == 1 { start } else { start - seam }) as u64
    );
    assert_eq!(span.end, (if last == 1 { end } else { end - seam }) as u64);
    assert_eq!(span.frames, gap.len() as u64);
    control.submitted(slots);
    let mut report = String::new();
    control.append_stable_return(&mut report, gap.end as u64, frames as u64);
    assert!(report.contains("480 in published MP4s, 0 outside"));
    let overlap = (end..end + 480).filter(|p| (seam..seam + AAC_FRAMES).contains(p)).count();
    if !edited && overlap > 0 {
        assert!(report.contains(&format!(
            "The first packet of 00002.mp4 covers {overlap}/480 stable return frames"
        )));
    } else {
        assert!(!report.contains("Standalone AAC playback"));
    }
    Ok(frames)
}

// Locate the prefix that supplies three previous AAC access units to file two.
fn packet_offsets(mut stream: &[u8]) -> Vec<usize> {
    let mut offsets = Vec::new();
    let total = stream.len();
    while !stream.is_empty() {
        offsets.push(total - stream.len());
        assert!(stream.len() >= 7 && stream[0] == 0xff && stream[1] & 0xf6 == 0xf0);
        let length = (usize::from(stream[3] & 3) << 11)
            | (usize::from(stream[4]) << 3)
            | usize::from(stream[5] >> 5);
        assert!((8..=stream.len()).contains(&length));
        stream = &stream[length..];
    }
    offsets
}

fn rms(pcm: &[Stereo], side: usize) -> f64 {
    let sum = pcm.iter().map(|p| f64::from(p[side]).powi(2)).sum::<f64>();
    (sum / pcm.len() as f64).sqrt()
}

fn compare(mode: RecordingMode, gap: Range<usize>) -> io::Result<()> {
    let root = tempfile::tempdir()?;
    let plain = root.path().join("plain");
    let edited = root.path().join("edited");
    let frames = publish(&plain, mode, &gap, false)?;
    assert_eq!(publish(&edited, mode, &gap, true)?, frames);
    let mut packets = Vec::new();
    let mut cold = decode(&plain.join("00001.mp4"), &mut packets)?;
    let split = packets.len();
    assert_eq!(cold.len(), CUT.next_multiple_of(AAC_FRAMES));
    cold.extend(decode(&plain.join("00002.mp4"), &mut packets)?);
    let offsets = packet_offsets(&packets);
    assert_eq!(offsets.len(), (frames + AAC_DELAY).div_ceil(AAC_FRAMES));
    let cut = CUT.div_ceil(AAC_FRAMES);
    assert_eq!(offsets[cut], split);
    let adts = root.path().join("joined.aac");
    fs::write(&adts, &packets)?;
    let reference = crate::aac::decode_fixture(&adts, frames)?;
    assert_eq!(cold.len(), reference.len());

    let mut history = Vec::new();
    let mut warm = decode(&edited.join("00001.mp4"), &mut history)?;
    assert_eq!(history, packets[..split]);
    assert!((CUT..=cut * AAC_FRAMES).contains(&warm.len()));
    warm.truncate(CUT);
    warm.extend(decode(&edited.join("00002.mp4"), &mut history)?);
    assert_eq!(history[split..], packets[offsets[cut - 3]..]);
    assert!((frames + AAC_DELAY..=reference.len()).contains(&warm.len()));

    let start = gap.start + AAC_DELAY;
    let end = gap.end + AAC_DELAY;
    let mut cold_ratio = [0.; 2];
    let mut edited_ratio = [0.; 2];
    let mut peak = 0_f32;
    for side in 0..2 {
        let level = |audio: &[Stereo]| rms(&audio[end..end + WIDTH], side);
        let baseline = level(&reference);
        assert!(baseline > 0.1);
        let loss = rms(&reference[start..end], side);
        assert!(loss < 0.35 * baseline);
        cold_ratio[side] = level(&cold) / baseline;
        edited_ratio[side] = level(&warm) / baseline;
        assert!(cold_ratio[side].is_finite());
        assert!((0.95..1.05).contains(&edited_ratio[side]));
        // Include both possible cut points and the entire gap, plus flanks.
        for i in start.min(CUT) - WIDTH..end.max(cut * AAC_FRAMES) + WIDTH {
            let error = (warm[i][side] - reference[i][side]).abs();
            assert!(error.is_finite());
            peak = peak.max(error);
        }
    }
    println!(
        "MP4 {} {}..{} cold {cold_ratio:.6?} edited {edited_ratio:.6?} peak {peak:.7}",
        mode.name(),
        gap.start,
        gap.end
    );
    assert!(peak < 0.01);
    let stable = end..end + 480;
    let ratio = |audio: &[Stereo]| {
        [0, 1].map(|side| rms(&audio[stable.clone()], side) / rms(&reference[stable.clone()], side))
    };
    let standalone = ratio(&cold);
    let with_history = ratio(&warm);
    assert!(standalone.iter().all(|v| v.is_finite()));
    assert!(with_history.iter().all(|v| (0.95..1.05).contains(v)));
    let seam = cut * AAC_FRAMES;
    let overlap = stable.filter(|p| (seam..seam + AAC_FRAMES).contains(p)).count();
    println!(
        "Stable {} {} overlap {overlap} standalone {standalone:.6?} edited {with_history:.6?}",
        mode.name(), gap.end
    );
    Ok(())
}

#[test]
#[ignore = "requires OpenH264, VisualOn AAC and FFmpeg"]
fn decoded_loss_across_published_segments() -> io::Result<()> {
    for mode in [
        RecordingMode::Hd30,
        RecordingMode::Hd60,
        RecordingMode::FullHd30,
        RecordingMode::FullHd60,
    ] {
        for gap in GAPS {
            compare(mode, gap)?;
        }
    }
    Ok(())
}

#[test]
#[ignore = "requires OpenH264, VisualOn AAC, Python, FFmpeg, mpv and GStreamer with avdec_aac"]
fn recover_inside_carried_packet_tail() -> io::Result<()> {
    check_carried(false)
}

#[test]
#[ignore = "requires OpenH264, VisualOn AAC, Python, FFmpeg and mpv"]
fn mpv_full_track_edits() -> io::Result<()> {
    check_carried(true)
}

fn check_carried(full_track: bool) -> io::Result<()> {
    let check = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../benches/linux_cut_carried.py");
    let carried = CUT.next_multiple_of(AAC_FRAMES) - CUT;
    assert_eq!(carried, 128);
    for mode in [
        RecordingMode::Hd30,
        RecordingMode::Hd60,
        RecordingMode::FullHd30,
        RecordingMode::FullHd60,
    ] {
        let cases: &[(usize, usize)] = if full_track {
            &[(0, 0), (0, 128), (0, 512), (0, 1024), (0, 2048)]
        } else {
            &[(0, 2048), (carried / 2, 2048), (carried - 1, 2048)]
        };
        for &(offset, silence) in cases {
            let root = tempfile::tempdir()?;
            let folder = root.path().join("edited");
            let end = CUT - AAC_DELAY + offset;
            let gap = end - silence..end;
            let frames = publish(&folder, mode, &gap, true)?;
            let mut command = std::process::Command::new("python3");
            command
                .arg("-B")
                .arg(&check)
                .arg(&folder)
                .arg(mode.name())
                .arg(frames.to_string())
                .arg(offset.to_string());
            if full_track {
                command.arg("--silence").arg(silence.to_string());
            }
            let result = command.output()?;
            assert!(
                result.status.success(),
                "{}",
                String::from_utf8_lossy(&result.stderr)
            );
            println!("Carried {}", String::from_utf8_lossy(&result.stdout).trim());
        }
    }
    Ok(())
}
