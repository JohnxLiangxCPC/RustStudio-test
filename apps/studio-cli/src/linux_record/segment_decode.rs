//! Read the actual MP4s with fresh decoders and retain the original AAC stream.
use super::*;
use std::process::Command;

fn extract(path: &Path, args: &[&str]) -> io::Result<Vec<u8>> {
    let out = Command::new("ffmpeg")
        .args(["-nostdin", "-v", "error", "-xerror", "-i"])
        .arg(path)
        .args(["-map", "0:a:0"])
        .args(args)
        .output()?;
    assert!(
        out.status.success(),
        "{}",
        String::from_utf8_lossy(&out.stderr)
    );
    Ok(out.stdout)
}

// Decode each MP4 from a cold start. Also retain the AAC access units
// verbatim so the control can decode through the same cut without a reset.
pub(super) fn decode(path: &Path, stream: &mut Vec<u8>) -> io::Result<Vec<Stereo>> {
    stream.extend(extract(path, &["-c:a", "copy", "-f", "adts", "-"])?);
    let bytes = extract(
        path,
        &["-f", "f32le", "-", "-map", "0:v:0", "-f", "null", "-"],
    )?;
    Ok(stereo(&bytes))
}

pub(super) fn stereo(bytes: &[u8]) -> Vec<Stereo> {
    let (samples, tail) = bytes.as_chunks::<8>();
    assert!(tail.is_empty());
    samples
        .iter()
        .map(|pair| {
            let [a, b]: [[u8; 4]; 2] = pair.as_chunks::<4>().0.try_into().unwrap();
            [f32::from_le_bytes(a), f32::from_le_bytes(b)]
        })
        .collect()
}
