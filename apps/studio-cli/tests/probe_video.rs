use std::process::Command;

#[test]
fn unknown_picker_options_never_open_a_capture_session() {
    let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
        .args(["probe-video", "--unknown"])
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(2));
    assert!(String::from_utf8_lossy(&output.stderr).contains("Usage"));
}

#[cfg(not(any(
    windows,
    all(target_os = "macos", feature = "macos-capture"),
    all(target_os = "linux", feature = "linux-pipewire")
)))]
#[test]
fn unsupported_platform_reports_no_video_success() {
    let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
        .args(["probe-video", "--no-cursor"])
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(1));
    assert!(output.stdout.is_empty());
    assert!(String::from_utf8_lossy(&output.stderr).contains("Windows Graphics Capture"));
}

#[test]
fn audio_probe_requires_an_explicit_input_selection() {
    for args in [vec!["probe-audio"], vec!["probe-audio", "--unknown"]] {
        let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .args(args)
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(2));
        assert!(String::from_utf8_lossy(&output.stderr).contains("--system-and-mic"));
    }
}

#[test]
fn recording_requires_valid_duration_and_explicit_modes_before_selection() {
    for args in [
        vec!["1"],
        vec!["1", "--software"],
        vec!["1", "--system-and-mic"],
        vec!["0", "--software", "--system-and-mic"],
        vec!["-1", "--software", "--system-and-mic"],
        vec!["4294967295", "--software", "--system-and-mic"],
        vec!["1", "--software", "--system-and-mic", "--unknown"],
        vec![
            "1",
            "--software",
            "--system-and-mic",
            "--no-cursor",
            "--extra",
        ],
    ] {
        let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .args(["record-windows", "invalid-output"])
            .args(&args)
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(2), "{args:?}");
    }
}

#[cfg(not(windows))]
#[test]
fn windows_recording_never_substitutes_a_mock() {
    let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
        .args([
            "record-windows",
            "invalid-output",
            "60",
            "--software",
            "--system-and-mic",
            "--no-cursor",
        ])
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(1));
    assert!(String::from_utf8_lossy(&output.stderr).contains("requires Windows"));
}

#[test]
fn probe_rejects_invalid_durations_before_opening_audio_devices() {
    for seconds in ["-1", "0", "0.5", "4294967296"] {
        let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .args(["probe-audio", "--system-and-mic", "--seconds", seconds])
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(2));
    }
}

#[test]
fn portal_rejects_extra_arguments_before_creating_a_session() {
    let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
        .args(["probe-portal", "--no-cursor", "--unknown"])
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(2));
}

#[cfg(all(target_os = "linux", feature = "linux-portal"))]
#[test]
fn missing_session_bus_reports_an_unavailable_portal() {
    let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
        .arg("probe-portal")
        .env("DBUS_SESSION_BUS_ADDRESS", "unix:path=/dev/null/no-bus")
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(1));
    assert!(String::from_utf8_lossy(&output.stderr).contains("XDG ScreenCast portal unavailable"));
    assert!(output.stdout.is_empty());
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
#[test]
fn video_probe_cannot_bypass_the_portal() {
    let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
        .args(["probe-video", "--no-cursor"])
        .env("DBUS_SESSION_BUS_ADDRESS", "unix:path=/dev/null/no-bus")
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(1));
    assert!(String::from_utf8_lossy(&output.stderr).contains("XDG ScreenCast portal unavailable"));
    assert!(output.stdout.is_empty());
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
#[test]
fn software_video_requires_a_portal_and_exact_options() {
    for (arg, code) in [("--no-cursor", 1), ("--software", 2), ("--unknown", 2)] {
        let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .args(["probe-video", "--software", arg])
            .env("DBUS_SESSION_BUS_ADDRESS", "unix:path=/dev/null/no-bus")
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(code));
        assert!(output.stdout.is_empty());
    }
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
#[test]
fn timed_video_validates_options_before_the_portal() {
    for (args, code) in [
        (&["0"][..], 2),
        (&["0.5"], 2),
        (&["-1"], 2),
        (&["4294967296"], 2),
        (&["1", "--extra"], 2),
        (&["1", "--no-cursor", "--no-cursor"], 2),
        (&["60"], 1),
        (&["1", "--no-cursor"], 1),
    ] {
        let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .args(["probe-video", "--software", "--seconds"])
            .args(args)
            .env("DBUS_SESSION_BUS_ADDRESS", "unix:path=/dev/null/no-bus")
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(code), "{args:?}");
        assert!(output.stdout.is_empty());
    }
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
#[test]
fn av_requires_duration_and_explicit_devices_before_opening_the_portal() {
    for (args, code) in [
        (&["1"][..], 2),
        (&["1", "--software"], 2),
        (&["1", "--system-and-mic"], 2),
        (&["0", "--software", "--system-and-mic"], 2),
        (&["4294967295", "--software", "--system-and-mic"], 2),
        (&["2", "--software", "--system-and-mic", "--extra"], 2),
        (&["2", "--software", "--system-and-mic", "--no-cursor"], 1),
    ] {
        let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .arg("probe-av")
            .args(args)
            .env("DBUS_SESSION_BUS_ADDRESS", "unix:path=/dev/null/no-bus")
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(code), "{args:?}");
        assert!(output.stdout.is_empty());
        if code == 1 {
            assert!(String::from_utf8_lossy(&output.stderr).contains("portal unavailable"));
        }
    }
}

#[cfg(all(
    target_os = "linux",
    feature = "linux-pipewire",
    feature = "linux-codecs"
))]
#[test]
fn linux_recording_checks_intent_and_storage_before_the_picker() {
    for (args, code) in [
        (&["1"][..], 2),
        (&["1", "--software"], 2),
        (&["1", "--system-and-mic"], 2),
        (&["0", "--software", "--system-and-mic"], 2),
        (&["4294967295", "--software", "--system-and-mic"], 2),
        (&["2", "--software", "--system-and-mic", "--extra"], 2),
        (
            &[
                "2",
                "--software",
                "--system-and-mic",
                "--no-cursor",
                "--extra",
            ],
            2,
        ),
        (&["2", "--software", "--system-and-mic"], 1),
    ] {
        let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .args(["record-linux", "."])
            .args(args)
            .env("DBUS_SESSION_BUS_ADDRESS", "unix:path=/dev/null/no-bus")
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(code), "{args:?}");
        assert!(output.stdout.is_empty());
        if code == 1 {
            assert!(String::from_utf8_lossy(&output.stderr).contains("recording directory exists"));
        }
    }
}

#[test]
fn validate_segment_duration_on_both_recording_commands_before_capture() {
    for command in ["record-linux", "record-windows"] {
        for flags in [
            &["--segment-seconds"][..],
            &["--profile"],
            &["--profile", "1080p59"],
            &["--profile", "720p30", "--profile", "1080p30"],
            &["--segment-seconds", "0"],
            &["--segment-seconds", "0.1"],
            &["--segment-seconds", "4294967296"],
            &["--segment-seconds", "1", "--segment-seconds", "2"],
            &["--no-cursor", "--segment-seconds", "1", "--unknown"],
        ] {
            let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
                .args([command, ".", "5", "--software", "--system-and-mic"])
                .args(flags)
                .output()
                .unwrap();
            assert_eq!(output.status.code(), Some(2), "{command} {flags:?}");
            assert!(output.stdout.is_empty());
        }
    }
}

#[test]
fn invalid_macos_access_arguments_never_prompt() {
    for extra in [
        &["--unknown"][..],
        &["--request", "--request"],
        &["--request", "display"],
    ] {
        let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .arg("probe-macos-access")
            .args(extra)
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(2));
        assert!(output.stdout.is_empty());
    }
}

#[cfg(not(target_os = "macos"))]
#[test]
fn macos_access_is_unavailable_off_platform() {
    for extra in [&[][..], &["--request"]] {
        let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .arg("probe-macos-access")
            .args(extra)
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(1));
        assert!(output.stdout.is_empty());
        assert!(String::from_utf8_lossy(&output.stderr).contains("require macOS"));
    }
}

#[test]
fn macos_selection_rejects_permission_and_source_overrides() {
    for flag in ["--request", "--no-cursor", "--display", "--window"] {
        let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .args(["probe-macos-source", flag])
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(2));
        assert!(output.stdout.is_empty());
    }
}

#[cfg(not(all(target_os = "macos", feature = "macos-capture")))]
#[test]
fn unavailable_macos_picker_does_not_choose_another_source() {
    let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
        .arg("probe-macos-source")
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(1));
    assert!(output.stdout.is_empty());
    assert!(String::from_utf8_lossy(&output.stderr).contains("macos-capture"));
}

#[test]
fn timed_screen_checks_validate_duration_and_options_before_selection() {
    for args in [
        &[][..],
        &["0"],
        &["-1"],
        &["0.5"],
        &["28801"],
        &["4294967296"],
        &["1", "--request"],
        &["1", "--no-cursor", "--no-cursor"],
        &["1", "--seconds", "2"],
    ] {
        let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .args(["probe-video", "--seconds"])
            .args(args)
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(2), "{args:?}");
        assert!(output.stdout.is_empty());
    }
}

#[cfg(not(all(target_os = "macos", feature = "macos-capture")))]
#[test]
fn valid_macos_durations_cannot_open_an_unrelated_backend() {
    for args in [&["1"][..], &["28800", "--no-cursor"]] {
        let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .args(["probe-video", "--seconds"])
            .args(args)
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(1));
        assert!(output.stdout.is_empty());
        assert!(String::from_utf8_lossy(&output.stderr).contains("macos-capture"));
    }
}

#[test]
fn system_playback_requires_explicit_consent_and_a_bounded_duration() {
    for args in [
        &["1"][..],
        &["--system-audio"],
        &["0", "--system-audio"],
        &["-1", "--system-audio"],
        &["0.5", "--system-audio"],
        &["28801", "--system-audio"],
        &["4294967296", "--system-audio"],
        &["1", "--system-audio", "--request"],
        &["1", "--system-audio", "--system-audio"],
        &["1", "--system-audio", "--system-and-mic"],
        &["1", "--system-audio", "--no-cursor", "--no-cursor"],
        &["1", "--software", "--system-audio"],
    ] {
        let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .arg("probe-av")
            .args(args)
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(2), "{args:?}");
        assert!(output.stdout.is_empty());
    }
}

#[cfg(not(all(target_os = "macos", feature = "macos-capture")))]
#[test]
fn system_playback_probe_never_substitutes_another_device_or_backend() {
    for args in [
        &["1", "--system-audio"][..],
        &["28800", "--system-audio", "--no-cursor"],
    ] {
        let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .arg("probe-av")
            .args(args)
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(1));
        assert!(output.stdout.is_empty());
        assert!(String::from_utf8_lossy(&output.stderr).contains("macos-capture"));
    }
}

#[test]
fn invalid_microphone_access_options_never_prompt() {
    for args in [
        &["--unknown"][..],
        &["--request", "--request"],
        &["--request", "--seconds", "2"],
    ] {
        let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .arg("probe-macos-mic-access")
            .args(args)
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(2));
        assert!(output.stdout.is_empty());
    }
}

#[cfg(not(all(target_os = "macos", feature = "macos-capture")))]
#[test]
fn unavailable_microphone_permission_check_cannot_prompt() {
    for args in [&[][..], &["--request"]] {
        let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .arg("probe-macos-mic-access")
            .args(args)
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(1));
        assert!(output.stdout.is_empty());
        assert!(String::from_utf8_lossy(&output.stderr).contains("macos-capture"));
    }
}

#[test]
fn microphone_purpose_covers_both_checks_and_saved_recordings() {
    let plist = include_str!("../Info.plist");
    let (_, purpose) = plist
        .split_once("<key>NSMicrophoneUsageDescription</key>")
        .unwrap();
    let text = purpose
        .trim_start()
        .strip_prefix("<string>")
        .unwrap()
        .split_once("</string>")
        .unwrap()
        .0;
    assert!(text.contains("MP4 recordings you start"));
    assert!(text.contains("Sound checks do not save audio"));
}

#[cfg(all(target_os = "macos", feature = "macos-capture"))]
#[test]
fn standalone_macos_cli_embeds_the_microphone_purpose() {
    let binary = std::fs::read(env!("CARGO_BIN_EXE_studio-cli")).unwrap();
    let plist = include_bytes!("../Info.plist");
    assert!(binary.windows(plist.len()).any(|w| w == plist));
    assert!(
        std::str::from_utf8(plist)
            .unwrap()
            .contains("<key>NSMicrophoneUsageDescription</key>")
    );
}

#[test]
fn microphone_probe_rejects_invalid_duration_and_combined_access_requests() {
    for args in [
        &["--seconds"][..],
        &["--seconds", "0"],
        &["--seconds", "-1"],
        &["--seconds", "0.5"],
        &["--seconds", "28801"],
        &["--seconds", "4294967296"],
        &["--seconds", "1", "--seconds", "2"],
        &["--seconds", "1", "--request"],
        &["--request"],
        &["--system-and-mic"],
        &["--system-audio"],
        &["--microphone"],
    ] {
        let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .args(["probe-audio", "--microphone"])
            .args(args)
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(2), "{args:?}");
        assert!(output.stdout.is_empty());
    }
}

#[cfg(not(all(target_os = "macos", feature = "macos-capture")))]
#[test]
fn microphone_probe_does_not_fall_back_to_dual_capture() {
    for args in [&[][..], &["--seconds", "1"], &["--seconds", "28800"]] {
        let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .args(["probe-audio", "--microphone"])
            .args(args)
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(1));
        assert!(output.stdout.is_empty());
        assert!(String::from_utf8_lossy(&output.stderr).contains("macos-capture"));
    }
}

#[test]
fn joint_macos_capture_requires_explicit_ordered_inputs_without_permission_requests() {
    for args in [
        &["1", "--microphone"][..],
        &["1", "--microphone", "--system-audio"],
        &["1", "--system-audio", "--no-cursor", "--microphone"],
        &["1", "--system-audio", "--microphone", "--request"],
        &["3", "--system-audio", "--compare-pulses"],
        &["3", "--system-audio", "--trace-pulses"],
        &["2", "--system-audio", "--microphone", "--trace-pulses"],
        &["28801", "--system-audio", "--microphone", "--trace-pulses"],
        &[
            "3",
            "--system-audio",
            "--microphone",
            "--compare-pulses",
            "--trace-pulses",
        ],
        &["2", "--system-audio", "--microphone", "--compare-pulses"],
        &[
            "3",
            "--system-audio",
            "--microphone",
            "--no-cursor",
            "--compare-pulses",
        ],
        &[
            "3",
            "--system-audio",
            "--microphone",
            "--compare-pulses",
            "--compare-pulses",
        ],
        &[
            "3",
            "--system-audio",
            "--microphone",
            "--compare-pulses",
            "--nv12",
            "720p30",
        ],
        &["1", "--system-audio", "--microphone", "--microphone"],
        &["1", "--system-audio", "--microphone", "--system-and-mic"],
        &[
            "1",
            "--system-audio",
            "--microphone",
            "--no-cursor",
            "--no-cursor",
        ],
        &["0", "--system-audio", "--microphone"],
        &["28801", "--system-audio", "--microphone"],
        &["1.5", "--system-audio", "--microphone"],
    ] {
        let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .arg("probe-av")
            .args(args)
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(2), "{args:?}");
        assert!(output.stdout.is_empty());
    }
}

#[cfg(not(all(target_os = "macos", feature = "macos-capture")))]
#[test]
fn joint_macos_capture_is_never_replaced_with_a_linux_or_windows_probe() {
    for args in [
        &["1", "--system-audio", "--microphone"][..],
        &["28800", "--system-audio", "--microphone", "--no-cursor"],
        &["3", "--system-audio", "--microphone", "--compare-pulses"],
        &[
            "3600",
            "--system-audio",
            "--microphone",
            "--trace-pulses",
            "--no-cursor",
        ],
        &[
            "28800",
            "--system-audio",
            "--microphone",
            "--compare-pulses",
            "--no-cursor",
        ],
    ] {
        let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .arg("probe-av")
            .args(args)
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(1));
        assert!(output.stdout.is_empty());
        assert!(String::from_utf8_lossy(&output.stderr).contains("macos-capture"));
    }
}

#[test]
fn nv12_requires_duration_profile_and_final_cursor_option_before_selection() {
    for args in [
        &["--nv12", "720p30"][..],
        &["--seconds", "0", "--nv12", "720p30"],
        &["--seconds", "28801", "--nv12", "1080p30"],
        &["--seconds", "1", "--nv12"],
        &["--seconds", "1", "--nv12", "1080p60"],
        &["--seconds", "1", "--no-cursor", "--nv12", "720p30"],
        &[
            "--seconds",
            "1",
            "--nv12",
            "720p30",
            "--no-cursor",
            "--no-cursor",
        ],
        &["--seconds", "1", "--nv12", "720p30", "--nv12", "1080p30"],
        &["--seconds", "1", "--nv12", "720p30", "--system-audio"],
        &["--seconds", "1", "--nv12", "720p30", "out.mp4"],
    ] {
        let out = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .arg("probe-video")
            .args(args)
            .output()
            .unwrap();
        assert_eq!(out.status.code(), Some(2), "{args:?}");
        assert!(out.stdout.is_empty());
    }
}

#[cfg(not(all(target_os = "macos", feature = "macos-capture")))]
#[test]
fn valid_nv12_requests_never_fall_back_to_another_capture_backend() {
    for args in [
        &["1", "--nv12", "720p30"][..],
        &["28800", "--nv12", "1080p30", "--no-cursor"],
    ] {
        let out = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .args(["probe-video", "--seconds"])
            .args(args)
            .output()
            .unwrap();
        assert_eq!(out.status.code(), Some(1));
        assert!(out.stdout.is_empty());
        assert!(String::from_utf8_lossy(&out.stderr).contains("macos-capture"));
    }
}

#[test]
fn macos_sync_requires_both_audio_choices_and_an_explicit_profile() {
    for args in [
        &["--nv12", "720p30"][..],
        &["--microphone", "--nv12"],
        &["--microphone", "--nv12", "1080p60"],
        &["--microphone", "--no-cursor", "--nv12", "720p30"],
        &["--microphone", "--nv12", "720p30", "--nv12", "1080p30"],
        &["--microphone", "--nv12", "720p30", "--request"],
        &[
            "--microphone",
            "--nv12",
            "1080p30",
            "--no-cursor",
            "--no-cursor",
        ],
        &["--microphone", "--nv12", "720p30", "out.mp4"],
    ] {
        let result = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .args(["probe-av", "1", "--system-audio"])
            .args(args)
            .output()
            .unwrap();
        assert_eq!(result.status.code(), Some(2), "{args:?}");
        assert!(result.stdout.is_empty());
    }
}

#[cfg(not(all(target_os = "macos", feature = "macos-capture")))]
#[test]
fn valid_macos_sync_options_require_native_support() {
    for options in [&["720p30"][..], &["1080p30", "--no-cursor"]] {
        let result = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .args(["probe-av", "1", "--system-audio", "--microphone", "--nv12"])
            .args(options)
            .output()
            .unwrap();
        assert_eq!(result.status.code(), Some(1));
        assert!(result.stdout.is_empty());
        assert!(String::from_utf8_lossy(&result.stderr).contains("macos-capture"));
    }
}

#[test]
fn recording_retry_needs_one_new_directory_on_linux_and_windows() {
    let tmp = tempfile::tempdir().unwrap();
    for (command, extra, expected) in [
        ("record-linux", "", 2),
        ("record-linux", "first", 2),
        ("record-linux", "--stop-on-enter", 2),
        ("record-linux", "next --retry-output other", 2),
        ("record-linux", ".", 2),
        ("record-linux", "existing", 1),
        ("record-windows", "", 2),
        ("record-windows", "first", 2),
        ("record-windows", "--stop-on-enter", 2),
        ("record-windows", "next --retry-output other", 2),
        ("record-windows", ".", 2),
        ("record-windows", "existing", 1),
    ] {
        std::fs::write(tmp.path().join("existing"), b"keep").unwrap();
        let r = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .current_dir(tmp.path())
            .args([
                command,
                "first",
                "4",
                "--software",
                "--system-and-mic",
                "--retry-output",
            ])
            .args(extra.split_whitespace())
            .env("DBUS_SESSION_BUS_ADDRESS", "unix:path=/dev/null/no-bus")
            .output()
            .unwrap();
        assert_eq!(r.status.code(), Some(expected), "{command} {extra}");
        assert!(r.stdout.is_empty());
        assert_eq!(std::fs::read(tmp.path().join("existing")).unwrap(), b"keep");
        assert_eq!(std::fs::read_dir(tmp.path()).unwrap().count(), 1);
    }
}

#[test]
fn delay_comparison_requires_consent_and_a_bounded_duration_before_access() {
    for options in [
        "--compare-delays",
        "--microphone --seconds 1 --compare-delays",
        "--system-and-mic --compare-delays",
        "--system-and-mic --seconds 0 --compare-delays",
        "--system-and-mic --seconds 61 --compare-delays",
        "--system-and-mic --seconds 4294967296 --compare-delays",
        "--system-and-mic --seconds 1 --compare-delays --compare-delays",
        "--system-and-mic --seconds 1 --trace-gaps --compare-delays",
        "--system-and-mic --seconds 1 --compare-delays --trace-gaps",
    ] {
        let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .arg("probe-audio")
            .args(options.split_whitespace())
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(2), "{options}");
        assert!(output.stdout.is_empty());
        assert!(!String::from_utf8_lossy(&output.stderr).contains("Checking system audio"));
    }
}

#[cfg(not(all(target_os = "linux", feature = "linux-pipewire")))]
#[test]
fn delay_comparison_never_uses_an_unrelated_capture_backend() {
    for seconds in ["1", "60"] {
        let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .args([
                "probe-audio",
                "--system-and-mic",
                "--seconds",
                seconds,
                "--compare-delays",
            ])
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(1));
        assert!(output.stdout.is_empty());
        assert!(String::from_utf8_lossy(&output.stderr).contains("linux-pipewire"));
    }
}

#[test]
fn reject_malformed_gap_trace_before_opening_audio_devices() {
    for args in [
        vec!["--trace-gaps"],
        vec!["--seconds", "0", "--trace-gaps"],
        vec!["--seconds", "1", "--trace-gaps", "--trace-gaps"],
        vec!["--seconds", "1", "--unexpected"],
    ] {
        let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .args(["probe-audio", "--system-and-mic"])
            .args(args)
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(2));
        assert!(output.stdout.is_empty());
    }
}

#[cfg(not(all(target_os = "linux", feature = "linux-pipewire")))]
#[test]
fn gap_trace_requires_pipewire_without_opening_other_inputs() {
    let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
        .args([
            "probe-audio",
            "--system-and-mic",
            "--seconds",
            "1",
            "--trace-gaps",
        ])
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(1));
    assert!(String::from_utf8_lossy(&output.stderr).contains("linux-pipewire"));
}

#[test]
fn hardware_requires_one_known_linux_encoder_and_explicit_dual_audio() {
    for (command, flags) in [
        ("record-linux", "--require vah264enc"),
        ("record-linux", "--require vah264enc --system-audio"),
        ("record-linux", "--require openh264enc --system-and-mic"),
        (
            "record-linux",
            "--require vah264enc --system-and-mic --software",
        ),
        (
            "record-linux",
            "--software --system-and-mic --require vah264enc",
        ),
        (
            "record-linux",
            "--require nvh264enc --system-and-mic --require vah264enc",
        ),
        ("record-windows", "--require vah264enc --system-and-mic"),
    ] {
        let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .args([command, ".", "3"])
            .args(flags.split_whitespace())
            .env("DBUS_SESSION_BUS_ADDRESS", "unix:path=/dev/null/no-bus")
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(2), "{flags}");
        assert!(output.stdout.is_empty());
    }
}

#[cfg(all(
    target_os = "linux",
    feature = "linux-pipewire",
    feature = "linux-codecs"
))]
#[test]
fn missing_required_hardware_stops_before_a_portal_request_without_retry_or_fallback() {
    use studio_platform::linux_codecs::hardware::Backend;
    let root = tempfile::tempdir().unwrap();
    for backend in Backend::ALL {
        for profile in ["720p30", "1080p30", "720p60", "1080p60"] {
            let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
                .current_dir(root.path())
                .args([
                    "record-linux",
                    "first",
                    "3",
                    "--require",
                    backend.factory(),
                    "--system-and-mic",
                    "--no-cursor",
                    "--profile",
                    profile,
                    "--segment-seconds",
                    "1",
                    "--retry-output",
                    "second",
                ])
                .env("GST_PLUGIN_SYSTEM_PATH_1_0", "")
                .env("GST_PLUGIN_PATH_1_0", "")
                .env("GST_REGISTRY_1_0", root.path().join("registry"))
                .env("DBUS_SESSION_BUS_ADDRESS", "unix:path=/dev/null/no-bus")
                .output()
                .unwrap();
            let error = String::from_utf8_lossy(&output.stderr);
            assert_eq!(output.status.code(), Some(1), "{error}");
            assert!(output.stdout.is_empty());
            assert!(
                error.contains(&format!("{} is not registered", backend.factory())),
                "{error}"
            );
            assert!(error.contains("No MP4 published."), "{error}");
            for unexpected in [
                "Select video",
                "portal unavailable",
                "openh264enc",
                "Retry after",
            ] {
                assert!(!error.contains(unexpected), "{error}");
            }
            for path in ["first", "second"] {
                assert!(!root.path().join(path).exists());
            }
        }
    }
}

#[cfg(not(windows))]
#[test]
fn valid_windows_retry_needs_the_native_recorder() {
    let tmp = tempfile::tempdir().unwrap();
    let r = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
        .current_dir(tmp.path())
        .args([
            "record-windows",
            "first",
            "4",
            "--software",
            "--system-and-mic",
            "--retry-output",
            "second take",
        ])
        .output()
        .unwrap();
    assert_eq!(r.status.code(), Some(1));
    assert!(String::from_utf8_lossy(&r.stderr).contains("requires Windows"));
    assert_eq!(std::fs::read_dir(tmp.path()).unwrap().count(), 0);
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
#[test]
fn linux_av_mode_determines_the_frame_limit_before_the_picker() {
    for (duration, options, expected) in [
        ("2", "--profile 720p60 --no-cursor", 1),
        ("2", "--no-cursor --profile 1080p60", 1),
        ("2", "--profile 1080p30", 1),
        ("71582789", "--profile 720p30", 1),
        ("71582789", "--profile 720p60", 2),
        ("2", "--profile", 2),
        ("2", "--profile 1080p59", 2),
        ("2", "--profile 720p60 --profile 720p30", 2),
        ("2", "--no-cursor --no-cursor", 2),
    ] {
        let result = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .args(["probe-av", duration, "--software", "--system-and-mic"])
            .args(options.split_whitespace())
            .env("DBUS_SESSION_BUS_ADDRESS", "unix:path=/dev/null/no-bus")
            .output()
            .unwrap();
        assert_eq!(result.status.code(), Some(expected), "{options}");
        assert!(result.stdout.is_empty());
        let error = String::from_utf8_lossy(&result.stderr);
        assert_eq!(
            error.contains("portal unavailable"),
            expected == 1,
            "{error}"
        );
        if expected == 1 {
            let mode = options
                .split_whitespace()
                .find(|s| s.contains('p') && !s.starts_with('-'))
                .unwrap();
            assert!(error.contains(mode));
        }
    }
}

#[test]
fn high_rate_recording_requires_a_linux_recording_build_and_valid_duration() {
    let enabled = cfg!(all(
        target_os = "linux",
        feature = "linux-pipewire",
        feature = "linux-codecs"
    ));
    for command in ["record-linux", "record-windows"] {
        for profile in ["720p60", "1080p60"] {
            for seconds in ["2", "71582789"] {
                // An existing directory stops a valid request before codec or device access.
                let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
                    .args([
                        command,
                        ".",
                        seconds,
                        "--software",
                        "--system-and-mic",
                        "--profile",
                        profile,
                    ])
                    .output()
                    .unwrap();
                let native = enabled && command == "record-linux";
                let code = if native && seconds == "2" { 1 } else { 2 };
                assert_eq!(
                    output.status.code(),
                    Some(code),
                    "{command} {profile} {seconds}"
                );
                let error = String::from_utf8_lossy(&output.stderr);
                if native && seconds != "2" {
                    assert!(error.contains("duration overflow at 60 fps"), "{error}");
                }
                assert!(!error.contains("Select video"));
            }
        }
    }
}

#[test]
fn rate_retry_requires_linux_software_sixty_and_a_distinct_unused_path() {
    let native = cfg!(all(
        target_os = "linux",
        feature = "linux-pipewire",
        feature = "linux-codecs"
    ));
    let dir = tempfile::tempdir().unwrap();
    let saved = dir.path().join("saved");
    std::fs::write(&saved, b"original").unwrap();
    for (command, options, valid) in [
        (
            "record-linux",
            "--software --system-and-mic --profile 720p60 --retry-at-30fps saved",
            true,
        ),
        (
            "record-linux",
            "--software --system-and-mic --retry-at-30fps saved --same-microphone --profile 1080p60 --stop-on-enter --segment-seconds 1",
            true,
        ),
        (
            "record-linux",
            "--software --system-and-mic --retry-at-30fps saved",
            false,
        ),
        (
            "record-linux",
            "--software --system-and-mic --profile 1080p30 --retry-at-30fps saved",
            false,
        ),
        (
            "record-linux",
            "--software --system-and-mic --profile 720p60 --retry-at-30fps first",
            false,
        ),
        (
            "record-linux",
            "--software --system-and-mic --profile 720p60 --retry-at-30fps",
            false,
        ),
        (
            "record-linux",
            "--software --system-and-mic --profile 720p60 --retry-at-30fps --same-microphone",
            false,
        ),
        (
            "record-linux",
            "--software --system-and-mic --profile 720p60 --retry-at-30fps saved --retry-output second",
            false,
        ),
        (
            "record-linux",
            "--software --system-and-mic --profile 720p60 --retry-output second --retry-at-30fps saved",
            false,
        ),
        (
            "record-linux",
            "--software --system-and-mic --profile 720p60 --retry-at-30fps saved --retry-at-30fps second",
            false,
        ),
        (
            "record-linux",
            "--require vah264enc --system-and-mic --profile 720p60 --retry-at-30fps saved",
            false,
        ),
        (
            "record-linux",
            "--software --profile 720p60 --retry-at-30fps saved",
            false,
        ),
        (
            "record-windows",
            "--software --system-and-mic --profile 720p60 --retry-at-30fps saved",
            false,
        ),
    ] {
        let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .current_dir(dir.path())
            .args([command, "first", "5"])
            .args(options.split_whitespace())
            .output()
            .unwrap();
        let error = String::from_utf8_lossy(&output.stderr);
        let accepted = valid && native;
        assert_eq!(
            output.status.code(),
            Some(if accepted { 1 } else { 2 }),
            "{options}: {error}"
        );
        if accepted {
            let profile = if options.contains("1080p60") {
                "1080p30"
            } else {
                "720p30"
            };
            assert!(
                error.contains(&format!("retry once at {profile} in saved")),
                "{error}"
            );
            assert!(error.contains("already exists"), "{error}");
        }
        assert!(!error.contains("Select video"));
        assert_eq!(std::fs::read(&saved).unwrap(), b"original");
        assert_eq!(std::fs::read_dir(dir.path()).unwrap().count(), 1);
    }
}

#[test]
fn pulse_comparison_requires_both_inputs_and_explicit_bounded_seconds() {
    for options in [
        "--compare-pulses",
        "--microphone --seconds 3 --compare-pulses",
        "--system-and-mic --compare-pulses",
        "--system-and-mic --seconds 2 --compare-pulses",
        "--system-and-mic --seconds 28801 --compare-pulses",
        "--system-and-mic --seconds 4294967296 --compare-pulses",
        "--system-and-mic --seconds 3 --compare-pulses --trace-gaps",
        "--system-and-mic --seconds 2 --trace-pulses",
        "--system-and-mic --seconds 2 --same-microphone --trace-pulses",
        "--system-and-mic --seconds 28801 --same-microphone --trace-pulses --trace-gaps",
        "--system-and-mic --seconds 3 --same-microphone --trace-gaps --trace-pulses",
        "--system-and-mic --seconds 3 --same-microphone --trace-pulses --trace-pulses",
        "--system-and-mic --seconds 28801 --trace-pulses",
        "--system-and-mic --seconds 3 --compare-pulses --trace-pulses",
        "--microphone --seconds 3 --trace-pulses",
        "--system-and-mic --seconds 3 --compare-pulses --compare-delays",
    ] {
        let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .arg("probe-audio")
            .args(options.split_whitespace())
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(2), "{options}");
        assert!(output.stdout.is_empty());
        assert!(!String::from_utf8_lossy(&output.stderr).contains("Checking default"));
    }
}
