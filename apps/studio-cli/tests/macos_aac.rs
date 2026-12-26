use std::process::Command;

#[test]
fn reject_unknown_arguments_before_encoding() {
    for args in [
        &[][..],
        &["out.mp4"],
        &["--request"],
        &["out.aac", "--microphone"],
    ] {
        let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .arg("test-aac-macos")
            .args(args)
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(2));
        assert!(output.stdout.is_empty());
    }
}

#[cfg(not(all(target_os = "macos", feature = "macos-codecs")))]
#[test]
fn unavailable_encoder_never_writes_a_substitute() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("test.aac");
    let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
        .arg("test-aac-macos")
        .arg(&path)
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(1));
    assert!(output.stdout.is_empty());
    assert!(String::from_utf8_lossy(&output.stderr).contains("macos-codecs"));
    assert!(!path.exists());
}
