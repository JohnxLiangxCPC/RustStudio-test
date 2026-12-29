//! Check independent GStreamer playback over the MP4 presentation interval.
use super::super::segment_decode::stereo;
use super::*;
use std::process::Command;

// Keep each decoder's raw frame count. Some qtdemux versions deliver
// one extra sample at the end of the first file after edit-list clipping.
fn play(path: &Path) -> io::Result<Vec<Stereo>> {
    let output = Command::new("gst-launch-1.0")
        .args(["-q", "filesrc"])
        .arg(format!("location={}", path.display()))
        .args([
            "!",
            "qtdemux",
            "name=reader",
            "reader.audio_0",
            "!",
            "avdec_aac",
            "!",
            "audioconvert",
            "!",
            "audio/x-raw,format=F32LE,layout=interleaved,rate=48000,channels=2",
            "!",
            "fdsink",
            "fd=1",
            "sync=false",
        ])
        .output()?;
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let pcm = stereo(&output.stdout);
    assert!(pcm.as_flattened().iter().all(|n| n.is_finite()));
    Ok(pcm)
}

#[test]
#[ignore = "requires OpenH264, VisualOn AAC, FFmpeg, gst-launch-1.0 and avdec_aac"]
fn verify_presented_audio_on_independent_gstreamer_starts() -> io::Result<()> {
    for mode in [
        RecordingMode::Hd30,
        RecordingMode::Hd60,
        RecordingMode::FullHd30,
        RecordingMode::FullHd60,
    ] {
        for gap in GAPS {
            let root = tempfile::tempdir()?;
            let dir = root.path().join("edited");
            let frames = publish(&dir, mode, &gap, true)?;
            let first = dir.join("00001.mp4");
            let second = dir.join("00002.mp4");
            let mut packets = Vec::new();
            decode(&first, &mut packets)?;
            let mut next = Vec::new();
            decode(&second, &mut next)?;
            let offsets = packet_offsets(&packets);
            let rejoin = packet_offsets(&next)[3];
            assert_eq!(&packets[offsets[offsets.len() - 3]..], &next[..rejoin]);
            packets.extend_from_slice(&next[rejoin..]);
            let path = root.path().join("original.aac");
            fs::write(&path, packets)?;
            let continuous = crate::aac::decode_fixture(&path, frames)?;
            let mut audio = play(&first)?;
            let rest = play(&second)?;
            let sizes = [audio.len(), rest.len()];
            assert!((CUT..=CUT + 1).contains(&sizes[0]));
            assert_eq!(sizes[1], frames + AAC_DELAY - CUT);
            // Use the identical reference window for both joins. Never
            // shift the reference to minimize the decoder's observed error.
            let mut append_peak = 0_f32;
            let end = gap.end + AAC_DELAY;
            let check = (gap.start + AAC_DELAY).min(CUT) - WIDTH
                ..end.max(CUT.next_multiple_of(AAC_FRAMES)) + WIDTH;
            for i in check.clone() {
                let pair = if i < sizes[0] {
                    audio[i]
                } else {
                    rest[i - sizes[0]]
                };
                for (a, b) in pair.into_iter().zip(continuous[i]) {
                    append_peak = append_peak.max((a - b).abs());
                }
            }
            audio.truncate(CUT);
            audio.extend(rest);
            let mut ratio = [0.; 2];
            let mut peak = 0_f32;
            for (side, level) in ratio.iter_mut().enumerate() {
                let baseline = rms(&continuous[end..end + WIDTH], side);
                assert!(baseline > 0.1);
                *level = rms(&audio[end..end + WIDTH], side) / baseline;
                for i in check.clone() {
                    let error = (audio[i][side] - continuous[i][side]).abs();
                    assert!(error.is_finite());
                    peak = peak.max(error);
                }
            }
            println!(
                "GST {} {}..{} raw {sizes:?} ratio {ratio:.6?} peak {peak:.7} appended {append_peak:.7}",
                mode.name(),
                gap.start,
                gap.end
            );
            assert!(peak < 0.01 && ratio.iter().all(|n| (0.95..1.05).contains(n)));
        }
    }
    Ok(())
}
