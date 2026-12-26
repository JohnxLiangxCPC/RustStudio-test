use std::process::Command;

fn cli() -> Command {
    let mut trial = Command::new(env!("CARGO_BIN_EXE_studio-cli"));
    trial.arg("test-encode-macos");
    trial
}

#[test]
fn clip_requires_a_profile_directory_and_only_the_hardware_option() {
    for args in [
        &[][..],
        &["720p30"],
        &["1080p60", "dir"],
        &["720p30", "--require-hardware"],
        &["720p30", "dir", "--microphone"],
        &["720p30", "dir", "--require-hardware", "--require-hardware"],
    ] {
        let trial = cli().args(args).output().unwrap();
        assert_eq!(trial.status.code(), Some(2));
        assert!(trial.stdout.is_empty());
    }
}

#[test]
fn existing_directory_and_files_are_untouched() {
    let dir = tempfile::tempdir().unwrap();
    let file = dir.path().join("00001.mp4");
    std::fs::write(&file, b"original").unwrap();
    let trial = cli().arg("720p30").arg(dir.path()).output().unwrap();
    assert_eq!(trial.status.code(), Some(1));
    assert!(trial.stdout.is_empty());
    assert_eq!(std::fs::read(file).unwrap(), b"original");
    assert_eq!(std::fs::read_dir(dir.path()).unwrap().count(), 1);
}

#[cfg(not(all(target_os = "macos", feature = "macos-codecs")))]
#[test]
fn unsupported_build_cannot_publish_a_mock_clip() {
    let temp = tempfile::tempdir().unwrap();
    let dir = temp.path().join("trial");
    for profile in ["720p30", "1080p30"] {
        let trial = cli()
            .arg(profile)
            .arg(&dir)
            .arg("--require-hardware")
            .output()
            .unwrap();
        assert_eq!(trial.status.code(), Some(1));
        assert!(String::from_utf8_lossy(&trial.stderr).contains("macos-codecs"));
        assert!(!dir.exists());
    }
}
