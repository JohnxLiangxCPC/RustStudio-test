//! Exercise the native command up to destination validation, without a picker.
#![cfg(any(
    windows,
    all(
        target_os = "linux",
        feature = "linux-codecs",
        feature = "linux-pipewire"
    ),
    all(
        target_os = "macos",
        feature = "macos-codecs",
        feature = "macos-capture"
    )
))]

#[test]
fn interruption_notice_precedes_preflight_and_stays_out_of_the_saved_report() {
    let dir = tempfile::tempdir().unwrap();
    let file = dir.path().join("00001.mp4");
    std::fs::write(&file, b"keep").unwrap();
    for (seconds, notice) in [
        ("9", "entire 9 s recording"),
        ("10", "entire 10 s recording"),
        ("11", "MP4 split target: 10 s"),
    ] {
        let mut cmd = std::process::Command::new(env!("CARGO_BIN_EXE_studio-cli"));
        cmd.arg(format!("record-{}", std::env::consts::OS))
            .arg(dir.path())
            .arg(seconds);
        if !cfg!(target_os = "macos") {
            cmd.arg("--software");
        }
        let output = cmd
            .args(["--system-and-mic", "--segment-seconds", "10"])
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(1));
        let error = String::from_utf8_lossy(&output.stderr);
        let notices: Vec<_> = error
            .lines()
            .filter(|line| line.contains("An interruption"))
            .collect();
        assert_eq!(notices.len(), 1, "{error}");
        assert!(notices[0].contains(notice), "{error}");
        assert!(output.stdout.is_empty());
        assert_eq!(std::fs::read(&file).unwrap(), b"keep");
        assert_eq!(dir.path().read_dir().unwrap().count(), 1);
    }
}
