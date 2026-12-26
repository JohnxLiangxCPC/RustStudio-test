use std::{fs, process::Command};

#[test]
fn reject_invalid_arguments_before_opening_the_encoder() {
    let temp = tempfile::tempdir().unwrap();
    for args in [
        "720p30",
        "1080p60 out",
        "720p30 --no-cursor",
        "720p30 out --system-and-mic",
        "1080p30 out --segment-seconds 1",
        "720p30 .",
    ] {
        let result = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .current_dir(temp.path())
            .arg("test-segments-windows")
            .args(args.split_whitespace())
            .output()
            .unwrap();
        assert_eq!(result.status.code(), Some(2), "{args}");
        assert!(result.stdout.is_empty());
    }
    assert_eq!(fs::read_dir(temp.path()).unwrap().count(), 0);
}

#[test]
fn preserve_existing_files_and_never_fall_back_to_a_mock_encoder() {
    let temp = tempfile::tempdir().unwrap();
    let directory = temp.path().join("existing");
    fs::create_dir(&directory).unwrap();
    let sentinel = directory.join("00001.mp4");
    fs::write(&sentinel, b"original").unwrap();
    for profile in ["720p30", "1080p30"] {
        let run = |path: &std::path::Path| {
            Command::new(env!("CARGO_BIN_EXE_studio-cli"))
                .args(["test-segments-windows", profile])
                .arg(path)
                .output()
                .unwrap()
        };
        let result = run(&directory);
        assert_eq!(result.status.code(), Some(1));
        assert!(result.stdout.is_empty());
        assert_eq!(fs::read(&sentinel).unwrap(), b"original");
        assert_eq!(fs::read_dir(&directory).unwrap().count(), 1);
        #[cfg(not(windows))]
        {
            let new = temp.path().join("new");
            let result = run(&new);
            assert_eq!(result.status.code(), Some(1));
            assert!(
                String::from_utf8_lossy(&result.stderr)
                    .contains("requires Windows Media Foundation")
            );
            assert!(result.stdout.is_empty() && !new.exists());
        }
    }
}
