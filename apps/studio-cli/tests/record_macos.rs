use std::process::Command;

fn cli() -> Command {
    let mut cmd = Command::new(env!("CARGO_BIN_EXE_studio-cli"));
    cmd.arg("record-macos");
    cmd
}

#[test]
fn reject_implicit_audio_invalid_durations_and_incompatible_options() {
    let temp = tempfile::tempdir().unwrap();
    let path = temp.path().join("out");
    for flags in [
        "",
        "10",
        "10 --microphone",
        "1 --system-audio",
        "0 --system-and-mic",
        "28801 --system-and-mic",
        "1.5 --system-and-mic",
        "1 --system-and-mic --profile",
        "1 --system-and-mic --profile 1080p60",
        "1 --system-and-mic --profile 720p30 --profile 720p30",
        "1 --system-and-mic --no-cursor --no-cursor",
        "1 --system-and-mic --require-hardware --require-hardware",
        "1 --system-and-mic --segment-seconds",
        "1 --system-and-mic --segment-seconds 0",
        "1 --system-and-mic --segment-seconds -1",
        "1 --system-and-mic --segment-seconds 1.5",
        "1 --system-and-mic --segment-seconds 4294967296",
        "1 --system-and-mic --segment-seconds 1 --segment-seconds 2",
        "1 --system-and-mic --stop-on-enter --stop-on-enter",
        "1 --system-and-mic --software",
        "1 --system-and-mic --same-microphone",
        "1 --same-microphone --retry-output other",
        "1 --system-and-mic --retry-output other --same-microphone --same-microphone",
        "1 --system-and-mic --retry-output",
        "1 --system-and-mic --retry-output --no-cursor",
        "1 --system-and-mic --retry-output a --retry-output b",
        "1 --system-and-mic --retry-output .",
    ] {
        let r = cli()
            .arg(&path)
            .args(flags.split_whitespace())
            .output()
            .unwrap();
        assert_eq!(r.status.code(), Some(2), "{flags}");
        assert!(r.stdout.is_empty());
        assert!(!path.exists());
    }
    for path in ["", "--profile"] {
        assert_eq!(
            cli()
                .args([path, "10", "--system-and-mic"])
                .output()
                .unwrap()
                .status
                .code(),
            Some(2)
        );
    }
}

#[test]
fn existing_destination_is_preserved() {
    let temp = tempfile::tempdir().unwrap();
    let file = temp.path().join("00001.mp4");
    std::fs::write(&file, b"keep").unwrap();
    let r = cli()
        .arg(temp.path())
        .args(["1", "--system-and-mic"])
        .output()
        .unwrap();
    assert_eq!(r.status.code(), Some(1));
    assert!(r.stdout.is_empty());
    assert_eq!(std::fs::read(file).unwrap(), b"keep");
    assert_eq!(std::fs::read_dir(temp.path()).unwrap().count(), 1);
}

#[cfg(not(all(
    target_os = "macos",
    feature = "macos-capture",
    feature = "macos-codecs"
)))]
#[test]
fn unsupported_build_never_falls_back_to_mock_capture() {
    let temp = tempfile::tempdir().unwrap();
    let path = temp.path().join("out");
    for profile in ["720p30", "1080p30"] {
        let r = cli()
            .arg(&path)
            .args([
                "1",
                "--system-and-mic",
                "--profile",
                profile,
                "--no-cursor",
                "--require-hardware",
                "--stop-on-enter",
                "--segment-seconds",
                "1",
            ])
            .output()
            .unwrap();
        assert_eq!(r.status.code(), Some(1));
        assert!(String::from_utf8_lossy(&r.stderr).contains("macos-capture,macos-codecs"));
        assert!(!path.exists());
    }
}

#[test]
fn segment_trial_rejects_capture_options_and_existing_destinations() {
    let temp = tempfile::tempdir().unwrap();
    let invoke = |args: &[&str]| {
        Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .current_dir(temp.path())
            .arg("test-segments-macos")
            .args(args)
            .output()
            .unwrap()
    };
    for args in [
        "720p30",
        "1080p60 out",
        "1080p30 --require-hardware",
        "720p30 out --system-and-mic",
        "1080p30 out --require-hardware --require-hardware",
    ] {
        assert_eq!(
            invoke(&args.split_whitespace().collect::<Vec<_>>())
                .status
                .code(),
            Some(2)
        );
    }
    std::fs::create_dir(temp.path().join("existing")).unwrap();
    let r = invoke(&["720p30", "existing"]);
    assert_eq!(r.status.code(), Some(1));
    assert!(r.stdout.is_empty());
    assert_eq!(
        std::fs::read_dir(temp.path().join("existing"))
            .unwrap()
            .count(),
        0
    );
    #[cfg(not(all(
        target_os = "macos",
        feature = "macos-capture",
        feature = "macos-codecs"
    )))]
    for profile in ["720p30", "1080p30"] {
        let r = invoke(&[profile, "out", "--require-hardware"]);
        assert_eq!(r.status.code(), Some(1));
        assert!(String::from_utf8_lossy(&r.stderr).contains("macos-capture,macos-codecs"));
    }
    assert!(!temp.path().join("out").exists());
}

#[test]
fn recovery_requires_a_separate_unused_directory_before_selection() {
    let dir = tempfile::tempdir().unwrap();
    let first = dir.path().join("first");
    let second = dir.path().join("second");
    std::fs::create_dir(&second).unwrap();
    let keep = second.join("00001.mp4");
    std::fs::write(&keep, b"keep").unwrap();
    for (path, code) in [(&first, 2), (&second, 1)] {
        for mic in [None, Some("--same-microphone")] {
            let result = cli()
                .arg(&first)
                .args(["60", "--system-and-mic", "--retry-output"])
                .arg(path)
                .args(mic)
                .output()
                .unwrap();
            assert_eq!(result.status.code(), Some(code));
            assert!(result.stdout.is_empty());
            assert!(!first.exists());
            assert_eq!(std::fs::read(&keep).unwrap(), b"keep");
        }
    }
}
