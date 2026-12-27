//! Use the same offline content and independent checks on both native workers.
use super::*;
use std::{path::Path, process::Command};

pub const FRAMES: u32 = 60 * 30;

pub fn feed(
    profile: RecordingProfile,
    mut write: impl FnMut(u32, &[u8], &[Stereo; 1600]) -> io::Result<()>,
) -> io::Result<()> {
    let mut submitted = 0;
    while submitted < FRAMES {
        generate(profile, |_, image, pcm| {
            if submitted < FRAMES {
                write(submitted, image, pcm)?;
                submitted += 1;
            }
            Ok(())
        })?;
    }
    Ok(())
}

pub fn verify(path: &Path, profile: RecordingProfile) -> serde_json::Value {
    let (python, script) = if cfg!(windows) {
        ("python", "windows_segments.py")
    } else {
        ("python3", "macos_segments.py")
    };
    let output = Command::new(python)
        .current_dir(Path::new(env!("CARGO_MANIFEST_DIR")).join("../../benches"))
        .args([
            "-B",
            script,
            "--profile",
            profile.name(),
            "--segment-seconds",
            "30",
            "--expect-seconds",
            "60",
            "--check-seeks",
        ])
        .arg(path)
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let verified: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(verified["frames"], FRAMES);
    assert_eq!(verified["segments"], 2);
    assert_eq!(verified["verified_seeks"], 14);
    verified
}
