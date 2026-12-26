use std::process::Command;

#[test]
fn requires_one_supported_profile_and_a_new_raw_stream_path() {
    for args in [
        &[][..],
        &["720p30"],
        &["720p60", "a.h264"],
        &["720p30", "a.mp4"],
        &["1080p30", "a.h264", "--software"],
        &[
            "720p30",
            "a.h264",
            "--require-hardware",
            "--require-hardware",
        ],
    ] {
        let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .arg("test-h264-macos")
            .args(args)
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(2));
        assert!(output.stdout.is_empty());
    }
}

#[cfg(not(all(target_os = "macos", feature = "macos-codecs")))]
#[test]
fn never_substitute_another_backend_for_videotoolbox() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("output.h264");
    for profile in ["720p30", "1080p30"] {
        for options in [&[][..], &["--require-hardware"]] {
            let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
                .args(["test-h264-macos", profile])
                .arg(&path)
                .args(options)
                .output()
                .unwrap();
            assert_eq!(output.status.code(), Some(1));
            assert!(String::from_utf8_lossy(&output.stderr).contains("macos-codecs"));
            assert!(output.stdout.is_empty());
            assert!(!path.exists());
        }
    }
}
