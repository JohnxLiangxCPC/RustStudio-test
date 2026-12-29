//! Optional loopback for generated tones only. Encode after capture teardown.
use std::{
    io::Write,
    ops::Range,
    process::{Command, Stdio},
};
use studio_media::Stereo;

fn rms(samples: &[f32]) -> f64 {
    (samples.iter().map(|&x| f64::from(x).powi(2)).sum::<f64>() / samples.len() as f64).sqrt()
}

fn levels(decoded: &[f32], gap: Range<usize>) -> [u64; 3] {
    // Use half the missing interval to avoid counting transform ringing
    // at the boundaries. Compare with two adjacent windows of the same size.
    let width = gap.len() / 2;
    let start = gap.start;
    let end = gap.end;
    [start - width, start + gap.len() / 4, end]
        .map(|first| (rms(&decoded[first * 2..(first + width) * 2]) * 1e6).round() as u64)
}

pub(super) fn report(samples: &[Stereo], origin: u64, longest: Option<Range<u64>>) {
    assert_eq!(
        std::env::current_dir().unwrap(),
        std::path::PathBuf::from(std::env::var_os("PIPEWIRE_RUNTIME_DIR").unwrap())
    );
    let file = "generated-mix.m4a";
    let mut child = Command::new("ffmpeg")
        .args([
            "-nostdin",
            "-v",
            "error",
            "-n",
            "-f",
            "f32le",
            "-ar",
            "48000",
            "-ac",
            "2",
            "-i",
            "pipe:0",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-movie_timescale",
            "48000",
            file,
        ])
        .stdin(Stdio::piped())
        .spawn()
        .unwrap();
    let mut pipe = std::io::BufWriter::new(child.stdin.take().unwrap());
    for value in samples.as_flattened() {
        pipe.write_all(&value.to_le_bytes()).unwrap();
    }
    pipe.flush().unwrap();
    drop(pipe);
    assert!(child.wait().unwrap().success());
    let probe = Command::new("ffprobe")
        .args([
            "-v",
            "error",
            "-show_entries",
            "stream=codec_name,channels,sample_rate,start_pts,time_base,duration_ts",
            "-of",
            "default=nw=1",
            file,
        ])
        .output()
        .unwrap();
    assert!(probe.status.success());
    let info = String::from_utf8(probe.stdout).unwrap();
    for field in [
        "codec_name=aac",
        "channels=2",
        "sample_rate=48000",
        "time_base=1/48000",
        "start_pts=0",
        &format!("duration_ts={}", samples.len()),
    ] {
        assert!(info.lines().any(|line| line == field), "missing {field}");
    }
    let output = Command::new("ffmpeg")
        .args([
            "-nostdin", "-v", "error", "-i", file, "-f", "f32le", "pipe:1",
        ])
        .output()
        .unwrap();
    assert!(output.status.success());
    let frames = output.stdout.len() / 8;
    assert!(
        output.stdout.len().is_multiple_of(8)
            && (samples.len()..samples.len() + 1024).contains(&frames)
    );
    let decoded: Vec<_> = output.stdout[..samples.len() * 8]
        .chunks_exact(4)
        .map(|x| f32::from_le_bytes(x.try_into().unwrap()))
        .collect();
    assert!(decoded.iter().all(|x| x.is_finite()));
    let error: Vec<_> = decoded
        .iter()
        .zip(samples.as_flattened())
        .map(|(a, b)| a - b)
        .collect();
    let relative = rms(&error) / rms(samples.as_flattened());
    assert!(
        relative.is_finite() && relative < 0.2,
        "AAC alignment or amplitude mismatch"
    );
    let mut window = [0; 4];
    if let Some(run) = longest {
        let gap = (run.start - origin) as usize..(run.end - origin) as usize;
        assert!(samples[gap.clone()].iter().all(|x| *x == [0.0; 2]));
        window[0] = gap.len() as u64;
        if gap.len() >= 4 && gap.start >= gap.len() / 2 && gap.end + gap.len() / 2 <= samples.len()
        {
            window[1..].copy_from_slice(&levels(&decoded, gap));
        }
    }
    let [length, before, center, after] = window;
    println!(
        "loopback {} {} {} {length} {before} {center} {after}",
        samples.len(),
        frames - samples.len(),
        (relative * 1e6).round() as u64
    );
}

#[test]
fn center_excludes_both_gap_boundaries() {
    let mut data = vec![0.25; 48];
    data[20..28].fill(0.0);
    data[32..].fill(0.5);
    assert_eq!(levels(&data, 8..16), [250000, 0, 500000]);
}
