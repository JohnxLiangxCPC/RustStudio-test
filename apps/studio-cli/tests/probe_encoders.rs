use std::process::Command;

fn cli() -> Command {
    let mut cmd = Command::new(env!("CARGO_BIN_EXE_studio-cli"));
    cmd.arg("probe-encoders");
    cmd
}

#[cfg(not(all(target_os = "linux", feature = "linux-codecs")))]
#[test]
fn unsupported_build_names_the_required_feature() {
    let result = cli().output().unwrap();
    assert_eq!(result.status.code(), Some(1));
    assert!(result.stdout.is_empty());
    assert!(String::from_utf8_lossy(&result.stderr).contains("linux-codecs"));
}

#[cfg(all(target_os = "linux", feature = "linux-codecs"))]
#[test]
fn reject_unlisted_factories_and_profiles_before_testing() {
    for args in [
        vec!["--require"],
        vec!["--require", "openh264enc", "720p30"],
        vec!["--require", "nvh264enc", "4k120"],
        vec!["--require", "vah264enc", "1080p60", "extra"],
        vec!["--sample", "file.h264"],
        vec!["--require", "nvh264enc", "720p30", "--sample"],
        vec!["--require", "nvh264enc", "720p30", "--sample", ""],
        vec!["--seconds", "60"],
        vec!["--unknown"],
    ] {
        let output = cli().args(args).output().unwrap();
        assert_eq!(output.status.code(), Some(2));
        assert!(output.stdout.is_empty());
        assert!(String::from_utf8_lossy(&output.stderr).contains("Usage"));
    }
}

#[cfg(all(target_os = "linux", feature = "linux-codecs"))]
#[test]
fn reject_invalid_or_repeated_options_before_testing() {
    for args in [
        vec!["--seconds"],
        vec!["--seconds", "0"],
        vec!["--seconds", "61"],
        vec!["--seconds", "+5"],
        vec!["--seconds", "0.5"],
        vec!["--seconds", "4294967296"],
        vec!["--sample", "--seconds"],
        vec!["--sample", "a", "--sample", "b"],
        vec!["--seconds", "1", "--seconds", "2"],
    ] {
        let output = cli()
            .args(["--require", "vah264enc", "720p60"])
            .args(args)
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(2));
        assert!(output.stdout.is_empty());
        assert!(String::from_utf8_lossy(&output.stderr).contains("--seconds"));
    }
}

#[cfg(all(target_os = "linux", feature = "linux-codecs"))]
#[test]
fn missing_plugins_are_a_valid_inventory_but_fail_a_required_profile() {
    let dir = std::env::temp_dir().join(format!("ruststudio-gst-{}", std::process::id()));
    std::fs::create_dir(&dir).unwrap();
    let registry = dir.join("registry.bin");
    let run = |args: &[&str]| {
        cli()
            .args(args)
            .env("GST_PLUGIN_SYSTEM_PATH_1_0", "")
            .env("GST_PLUGIN_PATH_1_0", "")
            .env("GST_REGISTRY_1_0", &registry)
            .env("GST_REGISTRY", &registry)
            .output()
            .unwrap()
    };
    let result = run(&[]);
    assert!(result.status.success());
    let inventory = String::from_utf8(result.stdout).unwrap();
    for (name, plugin) in [
        ("vah264enc", "va"),
        ("vah264lpenc", "va"),
        ("nvh264enc", "nvcodec"),
    ] {
        assert!(inventory.contains(&format!("{name}: plugin {plugin} not found")));
        let required = run(&["--require", name, "1080p30"]);
        assert_eq!(required.status.code(), Some(1));
        assert!(required.stdout.is_empty());
        assert!(String::from_utf8_lossy(&required.stderr).contains("not registered"));
    }
    let sample = dir.join("test.h264");
    let required = run(&[
        "--require",
        "nvh264enc",
        "720p60",
        "--sample",
        sample.to_str().unwrap(),
        "--seconds",
        "60",
    ]);
    assert_eq!(required.status.code(), Some(1));
    assert!(!sample.exists());
    assert!(inventory.contains("Hardware profiles encoded: 0"));
    if registry.exists() {
        std::fs::remove_file(registry).unwrap();
    }
    std::fs::remove_dir(dir).unwrap();
}
