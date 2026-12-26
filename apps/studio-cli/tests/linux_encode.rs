#![cfg(all(target_os = "linux", feature = "linux-codecs"))]
use std::process::Command;

#[test]
fn reject_invalid_diagnostic_profiles_before_opening_the_output() {
    let tmp = tempfile::tempdir().unwrap();
    for args in [
        &["--profile"][..],
        &["--profile", "1080p59"],
        &["--profile", "720p30", "--profile", "1080p30"],
        &["--no-cursor"],
        &["--require"],
        &["--require", "openh264enc"],
        &["--require", "vah264enc ! fakesink"],
        &["--require", "nvh264enc", "--require", "vah264enc"],
    ] {
        let result = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .current_dir(tmp.path())
            .args(["test-encode-linux", "sample"])
            .args(args)
            .output()
            .unwrap();
        assert_eq!(result.status.code(), Some(2));
        assert!(result.stdout.is_empty());
        assert_eq!(tmp.path().read_dir().unwrap().count(), 0);
    }
}

#[test]
fn missing_hardware_never_falls_back_or_publishes() {
    let tmp = tempfile::tempdir().unwrap();
    for name in ["vah264enc", "vah264lpenc", "nvh264enc"] {
        let result = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .current_dir(tmp.path())
            .env("GST_PLUGIN_SYSTEM_PATH_1_0", "")
            .env("GST_PLUGIN_PATH_1_0", "")
            .env("GST_REGISTRY_1_0", tmp.path().join("empty.bin"))
            .args([
                "test-encode-linux",
                "sample",
                "--profile",
                "1080p60",
                "--require",
                name,
            ])
            .output()
            .unwrap();
        assert_eq!(result.status.code(), Some(1));
        assert!(
            String::from_utf8_lossy(&result.stderr).contains(&format!("{name} is not registered"))
        );
        assert!(result.stdout.is_empty());
        assert!(!tmp.path().join("sample").exists());
    }
}

#[test]
fn encoder_check_requires_no_destination_and_never_replaces_missing_hardware() {
    let tmp = tempfile::tempdir().unwrap();
    for (args, code) in [
        ("out", 2),
        ("--require openh264enc", 2),
        ("--profile 720p60 --profile 720p30", 2),
        ("--profile 1080p60 --require vah264enc", 1),
        ("--require nvh264enc --profile 720p60", 1),
    ] {
        let result = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .current_dir(tmp.path())
            .env("GST_PLUGIN_SYSTEM_PATH_1_0", "")
            .env("GST_PLUGIN_PATH_1_0", "")
            .env("GST_REGISTRY_1_0", tmp.path().join("registry"))
            .env("DBUS_SESSION_BUS_ADDRESS", "unix:path=/dev/null/no-bus")
            .arg("check-encode-linux")
            .args(args.split_whitespace())
            .output()
            .unwrap();
        assert_eq!(result.status.code(), Some(code), "{args}");
        assert!(result.stdout.is_empty());
        let error = String::from_utf8_lossy(&result.stderr);
        assert!(!error.contains("portal"));
        if code == 1 {
            assert!(error.contains("is not registered"), "{error}");
        }
    }
    assert!(!tmp.path().join("out").exists());
}
