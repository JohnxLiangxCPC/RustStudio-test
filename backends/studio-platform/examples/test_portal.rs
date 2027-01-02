//! Private-bus driver for benches/pipewire_av.py. No mock hooks in studio-cli.
#[cfg(target_os = "linux")]
#[path = "../tests/fixtures/folder.rs"]
mod folder;
#[cfg(target_os = "linux")]
#[path = "../tests/fixtures/portal.rs"]
mod portal;
#[cfg(target_os = "linux")]
#[path = "../tests/fixtures/requests.rs"]
mod requests;
#[cfg(target_os = "linux")]
#[path = "../tests/fixtures/reveal.rs"]
mod reveal;

#[cfg(target_os = "linux")]
#[path = "../tests/fixtures/shortcuts.rs"]
mod shortcuts;

/// Wait for the test window to display a preview and later reach its frame
/// target. Both commands go over the private bus, never through a local key.
#[cfg(target_os = "linux")]
fn drive_shortcut(
    bus: &ashpd::zbus::Connection,
    command: &mut std::process::Command,
) -> std::process::ExitStatus {
    use std::{
        io::{BufRead, BufReader},
        process::Stdio,
        sync::mpsc,
        time::Duration,
    };
    let (calls, log) = mpsc::channel();
    let portal = shortcuts::Desktop {
        case: "bind".into(),
        calls,
    };
    futures_lite::future::block_on(bus.object_server().at(requests::ROOT, portal)).unwrap();
    let mut child = command.stdout(Stdio::piped()).spawn().unwrap();
    let mut session = None;
    let mut presses = 0;
    for line in BufReader::new(child.stdout.take().unwrap()).lines() {
        let line = line.unwrap();
        println!("{line}");
        if line == "LITE_SHORTCUT" {
            let path = session.get_or_insert_with(|| {
                let call = || log.recv_timeout(Duration::from_secs(2)).unwrap();
                let path = call();
                assert_eq!(call(), "bind");
                path
            });
            for member in ["Activated", "Deactivated"] {
                shortcuts::key(bus, member, path, shortcuts::ID);
            }
            presses += 1;
        }
    }
    let status = child.wait().unwrap();
    if status.success() {
        assert_eq!(presses, 2);
    }
    status
}

/// Suspend only the private recorder, after its two GStreamer appsrc
/// streaming threads have started. No failure switches in the recorder.
#[cfg(target_os = "linux")]
fn delay_preflight(command: &mut std::process::Command) -> std::process::ExitStatus {
    use std::{
        fs, thread,
        time::{Duration, Instant},
    };
    let mut child = command.spawn().unwrap();
    let pid = child.id().to_string();
    let tasks = format!("/proc/{pid}/task");
    let start = Instant::now();
    loop {
        if let Some(status) = child.try_wait().unwrap() {
            return status;
        }
        let streams = fs::read_dir(&tasks)
            .into_iter()
            .flatten()
            .flatten()
            .filter_map(|task| fs::read_to_string(task.path().join("comm")).ok())
            .filter(|name| name.trim() == "input:src")
            .count();
        if streams >= 2 {
            // Give the producer time to enter the measured frame loop.
            thread::sleep(Duration::from_millis(40));
            break;
        }
        if start.elapsed() >= Duration::from_secs(4) {
            let _ = child.kill();
            let _ = child.wait();
            panic!("did not observe the two private GStreamer input threads");
        }
        thread::sleep(Duration::from_millis(5));
    }
    pause_recording(child, Duration::from_millis(1200))
}

#[cfg(target_os = "linux")]
fn pause_recording(
    mut child: std::process::Child,
    duration: std::time::Duration,
) -> std::process::ExitStatus {
    use std::{process::Command, thread};
    let pid = child.id().to_string();
    // Keep the child unreaped so neither signal can target a reused PID.
    let signal = |flag: &str| {
        Command::new("kill")
            .args([flag, &pid])
            .status()
            .is_ok_and(|s| s.success())
    };
    if signal("-STOP") {
        thread::sleep(duration);
        if signal("-CONT") {
            return child.wait().unwrap();
        }
    }
    let _ = child.kill();
    let _ = child.wait();
    panic!("could not pause and resume the private recording");
}

/// Only target our own child after the requested file opens. The child
/// remains unreaped while applying a limit, so its PID cannot be reused.
#[cfg(target_os = "linux")]
fn interrupt_segment(
    command: &mut std::process::Command,
    scenario: &std::ffi::OsStr,
    directory: &std::path::Path,
) -> std::process::ExitStatus {
    use std::{
        process::Command,
        thread,
        time::{Duration, Instant},
    };
    let mut child = command.spawn().unwrap();
    let early = scenario == "lite-rate-early-cancel";
    let lite = early
        || matches!(
            scenario.to_str(),
            Some(
                "lite-rate-live"
                    | "lite-rate-live-cancel"
                    | "lite-rate-preview-cancel"
                    | "lite-file-limit"
            )
        );
    let segment_open = || {
        if lite {
            // Lite creates a timestamped take inside the private, initially empty root.
            std::fs::read_dir(directory)
                .unwrap()
                .flatten()
                .any(|entry| {
                    entry
                        .file_name()
                        .as_encoded_bytes()
                        .starts_with(b"RustStudio-")
                        && if early {
                            entry.path().join("00001.partial.mp4").is_file()
                        } else {
                            entry.path().join("00001.mp4").is_file()
                                && entry.path().join("00002.partial.mp4").is_file()
                        }
                })
        } else {
            directory.join("00002.partial.mp4").is_file()
        }
    };
    let start = Instant::now();
    while !segment_open() {
        if let Some(status) = child.try_wait().unwrap() {
            assert!(
                !status.success(),
                "recording ended before the requested interruption"
            );
            return status;
        }
        if start.elapsed() >= Duration::from_secs(8) {
            let _ = child.kill();
            let _ = child.wait();
            panic!("requested recording segment did not open");
        }
        thread::sleep(Duration::from_millis(10));
    }
    if (lite && scenario != "lite-file-limit")
        || matches!(scenario.to_str(), Some("rate-live" | "rate-live-cancel"))
    {
        if scenario == "rate-live-cancel" {
            // Leave a full 50 ms analysis window beyond the AAC cut and
            // decoder overlap in the second file before pausing the child.
            thread::sleep(Duration::from_millis(120));
        }
        // Exceed the playout limit without exhausting the 200 ms clock history.
        return pause_recording(child, Duration::from_millis(145));
    }
    if scenario == "forced-stop" {
        child.kill().unwrap();
        return child.wait().unwrap();
    }
    let status = Command::new("prlimit")
        .args(["--pid", &child.id().to_string(), "--fsize=4096:"])
        .status();
    let result = child.wait().unwrap();
    assert!(
        status.unwrap().success(),
        "could not limit the private recording"
    );
    result
}

#[cfg(target_os = "linux")]
fn main() -> std::process::ExitCode {
    use std::{
        env,
        path::Path,
        process::{Command, ExitCode},
    };
    let mut args = env::args_os().skip(1);
    let cli = args.next().expect("CLI path");
    let node: u32 = args.next().unwrap().to_str().unwrap().parse().unwrap();
    let duration = args.next().expect("seconds");
    let scenario = args.next().unwrap();
    let (scenario, lock_retry) = match scenario.to_str() {
        Some("lock-retry-fixed-mic") => ("retry-fixed-mic".into(), true),
        Some("lock-retry-fixed-mic-cancel") => ("retry-fixed-mic-cancel".into(), true),
        _ => (scenario, false),
    };
    let cancel = scenario == "cancel";
    let rate_retry = matches!(scenario.to_str(), Some("rate-live" | "rate-live-cancel"));
    let retry = matches!(
        scenario.to_str(),
        Some(
            "retry-mic"
                | "retry-policy-fixed"
                | "retry-policy-default"
                | "retry-fixed-mic"
                | "retry-fixed-mic-edits"
                | "retry-fixed-mic-stop"
                | "retry-fixed-mic-edits-stop"
                | "retry-fixed-mic-cancel"
                | "retry-fixed-mic-edits-cancel"
                | "retry-wrong-mic"
                | "retry-missing-mic"
                | "retry-system"
                | "retry-overlap"
                | "retry-video"
                | "retry-cancel"
                | "retry-loss"
                | "retry-video-loss"
        )
    );
    let lite_multiple_attempts = matches!(
        scenario.to_str(),
        Some(
            "lite-repeat"
                | "lite-repeat-fixed-mic"
                | "lite-rate-live"
                | "lite-rate-preview-cancel"
                | "lite-rate-live-cancel"
                | "lite-rate-early-cancel"
                | "lite-retry-fixed-mic"
                | "lite-retry-source-hidden"
                | "lite-retry-audio-server"
                | "lite-retry-server-fixed-mic"
                | "lite-retry-missing-mic"
                | "lite-mic-picker-cancel"
                | "lite-mic-preview-cancel"
                | "lite-repeat-reopen"
                | "lite-repeat-key-reopen"
                | "lite-repeat-key-edit-reopen"
                | "lite-repeat-key-cancel"
                | "lite-repeat-cancel"
                | "lite-retry"
                | "lite-retry-loss"
                | "lite-retry-overlap"
                | "lite-retry-video"
                | "lite-retry-system"
                | "lite-retry-cancel"
        )
    );
    let runtime = env::var_os("PIPEWIRE_RUNTIME_DIR").unwrap();
    assert_eq!(
        env::var("PIPEWIRE_REMOTE").unwrap(),
        "ruststudio-audio-test"
    );
    let socket = Path::new(&runtime).join("video/pipewire-0");
    let log = portal::Log::default();
    let gated_cancel = matches!(
        scenario.to_str(),
        Some("retry-fixed-mic-cancel" | "retry-fixed-mic-edits-cancel")
    );
    let cancel_retry = matches!(
        scenario.to_str(),
        Some(
            "retry-cancel"
                | "rate-live-cancel"
                | "lite-retry-cancel"
                | "lite-rate-live-cancel"
                | "lite-rate-early-cancel"
                | "lite-repeat-cancel"
                | "lite-repeat-key-cancel"
        )
    );
    let cancel_on = if scenario == "lite-mic-picker-cancel" {
        Some(3)
    } else if cancel_retry || gated_cancel {
        Some(2)
    } else {
        cancel.then_some(1)
    };
    let cursors = match scenario.to_str() {
        Some("lite-cursor-hide") => portal::CursorMode::HIDDEN,
        Some("lite-cursor-show") => portal::CursorMode::EMBEDDED,
        _ => portal::CursorMode::HIDDEN | portal::CursorMode::EMBEDDED,
    };
    let service = if gated_cancel {
        // Keep the picker open while the driver hashes the interrupted files.
        portal::serve_with_cancel_hook(log.clone(), node, Some(socket), cancel_on, cursors, || {
            eprintln!("Second picker pending.");
            let mut answer = String::new();
            std::io::stdin().read_line(&mut answer).unwrap();
            assert_eq!(answer, "cancel\n");
        })
    } else {
        portal::serve(log.clone(), node, Some(socket), cancel_on, cursors)
    };
    let (opened, folders) = std::sync::mpsc::channel();
    let viewer = matches!(
        scenario.to_str(),
        Some("lite" | "lite-replaced" | "lite-retry-cancel" | "lite-file-limit" | "lite-cut-gap")
    );
    let first_cut = matches!(scenario.to_str(), Some("lite-paced" | "lite-720p60"))
        && std::env::var_os("RUSTSTUDIO_PRIVATE_FIRST_CUT").is_some();
    let viewer = viewer || first_cut;
    let (shown, files) = std::sync::mpsc::channel();
    if viewer {
        let desktop = reveal::Viewer {
            case: "success".into(),
            shown,
        };
        futures_lite::future::block_on(service.object_server().at(requests::ROOT, desktop))
            .unwrap();
    }
    let mut destination = None;
    let limit_file = scenario == "file-limit" || scenario == "lite-file-limit";
    let mut command = if limit_file {
        // Ignore SIGXFSZ only in this child so write(2) reports EFBIG.
        let mut cmd = Command::new("env");
        cmd.args(["--ignore-signal=XFSZ", "--"]).arg(cli);
        cmd
    } else {
        Command::new(cli)
    };
    let folder_picker = matches!(
        scenario.to_str(),
        Some("lite" | "lite-folder-repair" | "lite-folder-cancel" | "lite-file-limit")
    );
    if lite_multiple_attempts
        || folder_picker
        || matches!(
            scenario.to_str(),
            Some(
                "lite-publication"
                    | "lite-close"
                    | "lite-shorter-split"
                    | "lite-slow-reader"
                    | "lite-cadence"
                    | "lite-paced"
                    | "lite-cadence-full-hd"
                    | "lite-paced-full-hd"
                    | "lite-shortcut"
                    | "lite-gap"
                    | "lite-both-gap"
                    | "lite-cut-gap"
                    | "lite-bursts"
                    | "lite-activity"
                    | "lite-full-hd"
                    | "lite-720p60"
                    | "lite-1080p60"
                    | "lite-720p-retry"
                    | "lite-cursor-hide"
                    | "lite-cursor-show"
                    | "lite-space-retry"
                    | "lite-space-change"
                    | "lite-hardware-retry"
                    | "lite-rate-retry"
                    | "lite-parent-moved"
                    | "lite-moved"
                    | "lite-replaced"
                    | "lite-denied"
            )
        )
    {
        let parent = args.next().unwrap();
        command
            .env("RUSTSTUDIO_PRIVATE_LITE", &parent)
            .env("RUSTSTUDIO_PRIVATE_CASE", &scenario)
            .args(["--exact", "lite_session", "--nocapture"]);
        destination = Some(parent);
        if folder_picker {
            let chooser = folder::Chooser {
                case: if scenario == "lite-folder-cancel" {
                    "cancel"
                } else {
                    "success"
                }
                .into(),
                uri: args
                    .next()
                    .expect("private destination URI")
                    .into_string()
                    .unwrap(),
                opened,
            };
            futures_lite::future::block_on(service.object_server().at(requests::ROOT, chooser))
                .unwrap();
        }
    } else if scenario == "preview" || scenario == "preview-cancel" {
        command.arg(args.next().unwrap()).arg(&scenario);
    } else {
        if let Some(directory) = args.next() {
            command.arg("record-linux").arg(&directory);
            destination = Some(directory);
        } else {
            command.arg("probe-av");
        }
        command.arg(duration);
        if scenario == "hardware" || scenario == "trace-hardware" {
            assert!(destination.is_some(), "hardware requires a recording");
            let factory = args.next().expect("required hardware encoder");
            command.arg("--require").arg(factory);
        } else {
            command.arg("--software");
        }
        command.args(["--system-and-mic", "--no-cursor"]);
        if lock_retry {
            command.arg("--lock-quantum");
        }
        if matches!(
            scenario.to_str(),
            Some("short-audio-slice" | "trace-short-audio" | "trace-short-audio-edits")
        ) {
            assert!(destination.is_some(), "audio slice requires a recording");
            command.arg("--short-audio-slice");
        }
        if scenario == "trace-stop" || scenario == "trace-stop-edits" {
            assert!(destination.is_some(), "traced stop requires a recording");
            command.args(["--trace-gaps", "--stop-on-enter"]);
            if scenario == "trace-stop-edits" {
                command.arg("--aac-edits");
            }
        }
        if scenario == "trace-nice" || scenario == "trace-nice-edits" {
            let nice = args.next().expect("OpenH264 nice level");
            assert!(nice == "0" || nice == "5");
            command.arg("--encoder-nice").arg(nice);
        }
        if scenario == "slices" || scenario == "trace-slices" {
            assert!(destination.is_some(), "slices require a recording");
            let count = args.next().expect("fixed software slice count");
            assert!(count == "2" || count == "4");
            command.arg("--slices").arg(count);
        }
        if matches!(
            scenario.to_str(),
            Some(
                "trace-segments"
                    | "trace-edits"
                    | "trace-lock"
                    | "trace-lock-edits"
                    | "trace-short-audio"
                    | "trace-short-audio-edits"
                    | "trace-slices"
                    | "trace-hardware"
                    | "trace-nice"
                    | "trace-nice-edits"
            )
        ) {
            assert!(destination.is_some(), "gap tracing requires a recording");
            command.arg("--trace-gaps");
            if scenario == "trace-lock" || scenario == "trace-lock-edits" {
                command.arg("--lock-quantum");
            }
            if scenario == "trace-edits"
                || scenario == "trace-nice-edits"
                || scenario == "trace-lock-edits"
                || scenario == "trace-short-audio-edits"
            {
                command.arg("--aac-edits");
            }
        }
        if destination.is_none()
            && let Some(mode) = scenario.to_str().and_then(|s| s.strip_prefix("probe-"))
        {
            assert!(matches!(mode, "720p30" | "720p60" | "1080p30" | "1080p60"));
            command.arg("--profile").arg(mode);
        }
        if let Some(segment) = args.next() {
            command.arg("--segment-seconds").arg(segment);
        }
        if let Some(profile) = args.next() {
            command.arg("--profile").arg(profile);
        }
        if scenario == "rate-preflight" || rate_retry {
            let output = Path::new(destination.as_ref().unwrap()).with_file_name("recovered");
            command
                .args(["--same-microphone", "--retry-at-30fps"])
                .arg(output);
        }
        // A service disconnect must close the first portal session even with
        // timeout recovery enabled. The expected call sequence stays at one.
        if retry || scenario == "audio-server-fixed" {
            let output = Path::new(destination.as_ref().unwrap()).with_file_name("recovered");
            command.arg("--retry-output").arg(output);
            if matches!(
                scenario.to_str(),
                Some(
                    "retry-fixed-mic-edits"
                        | "retry-fixed-mic-edits-stop"
                        | "retry-fixed-mic-edits-cancel"
                )
            ) {
                command.arg("--aac-edits");
            }
            if matches!(
                scenario.to_str(),
                Some(
                    "audio-server-fixed"
                        | "retry-fixed-mic"
                        | "retry-fixed-mic-edits"
                        | "retry-fixed-mic-stop"
                        | "retry-fixed-mic-edits-stop"
                        | "retry-fixed-mic-cancel"
                        | "retry-fixed-mic-edits-cancel"
                        | "retry-wrong-mic"
                        | "retry-missing-mic"
                        | "retry-policy-fixed"
                )
            ) {
                command.arg("--same-microphone");
            }
        }
        if matches!(
            scenario.to_str(),
            Some("stop" | "stop-full-hd" | "retry-fixed-mic-stop" | "retry-fixed-mic-edits-stop")
        ) {
            command.arg("--stop-on-enter");
        }
    }
    let force_stop = scenario == "forced-stop";
    let result = if scenario == "lite-shortcut" {
        drive_shortcut(&service, &mut command)
    } else if matches!(
        scenario.to_str(),
        Some("lite-repeat-reopen" | "lite-repeat-key-reopen" | "lite-repeat-key-edit-reopen")
    ) {
        let config = tempfile::tempdir().unwrap();
        let first = command
            .env("XDG_CONFIG_HOME", config.path())
            .env("RUSTSTUDIO_PRIVATE_CONFIG", config.path())
            .status()
            .unwrap();
        if first.success() {
            assert_eq!(
                *log.lock().unwrap(),
                ["create", "select", "start", "remote", "close"]
            );
            let settings = config.path().join("RustStudio/lite.json");
            let saved = std::fs::read(&settings).unwrap();
            let next = match scenario.to_str().unwrap() {
                "lite-repeat-key-edit-reopen" => "lite-key-edit-reopened",
                "lite-repeat-key-reopen" => "lite-key-reopened",
                _ => "lite-reopened",
            };
            let status = command
                .env("RUSTSTUDIO_PRIVATE_CASE", next)
                .status()
                .unwrap();
            assert_eq!(std::fs::read(settings).unwrap(), saved);
            status
        } else {
            first
        }
    } else if scenario == "rate-preflight" || scenario == "lite-rate-retry" {
        delay_preflight(&mut command)
    } else if force_stop
        || limit_file
        || rate_retry
        || scenario == "lite-rate-live"
        || scenario == "lite-rate-preview-cancel"
        || scenario == "lite-rate-live-cancel"
        || scenario == "lite-rate-early-cancel"
    {
        interrupt_segment(
            &mut command,
            &scenario,
            Path::new(destination.as_ref().unwrap()),
        )
    } else {
        command.status().unwrap()
    };
    if folder_picker && result.success() {
        let initial = (scenario == "lite-file-limit").then(|| {
            let mut bytes = destination.as_ref().unwrap().as_encoded_bytes().to_vec();
            bytes.push(0);
            bytes
        });
        assert_eq!(folders.try_iter().collect::<Vec<_>>(), [initial]);
    }
    if viewer && result.success() {
        let mut takes = std::fs::read_dir(destination.as_ref().unwrap()).unwrap();
        let take = takes.next().unwrap().unwrap().path();
        assert!(takes.next().is_none());
        // Count only numbered files, never an active or displaced partial.
        let count = std::fs::read_dir(&take)
            .unwrap()
            .filter_map(|entry| {
                let path = entry.ok()?.path();
                path.file_name()?
                    .to_str()?
                    .strip_suffix(".mp4")?
                    .parse::<u32>()
                    .ok()
            })
            .max()
            .unwrap();
        if first_cut {
            assert!(count > 2);
        } else if scenario == "lite" || scenario == "lite-cut-gap" {
            assert!(count >= 2);
        } else {
            assert_eq!(count, 1);
        }
        // Link removal can finish after the first cut. The Python driver
        // checks the actual selection against independently inspected AAC
        // tracks, then requires the outage to span the intended cut.
        let [path]: [_; 1] = files.try_iter().collect::<Vec<_>>().try_into().unwrap();
        let selected = (1..=count)
            .find(|number| path == take.join(format!("{number:05}.mp4")))
            .expect("expected a numbered MP4 in the saved take");
        assert!(path.is_file());
        if first_cut {
            assert_eq!(selected, 2);
        } else if scenario != "lite-cut-gap" {
            assert_eq!(selected, count);
        }
        println!("Lite revealed {selected:05}.mp4 through OpenDirectory.");
    }
    let calls = log.lock().unwrap();
    if force_stop {
        use std::os::unix::process::ExitStatusExt;
        assert_eq!(
            result.signal(),
            Some(9),
            "expected SIGKILL during second segment"
        );
        assert_eq!(*calls, ["create", "select", "start", "remote"]);
        return ExitCode::from(137);
    }
    if !result.success()
        && (calls.is_empty()
            || scenario == "lite-shortcut"
            || lite_multiple_attempts
            || scenario == "rate-live")
    {
        // A failed child may exit between selections. Preserve its failure
        // instead of a second panic over an incomplete portal sequence.
        return ExitCode::from(result.code().unwrap_or(2) as u8);
    }
    if rate_retry
        && !Path::new(destination.as_ref().unwrap())
            .join("00001.mp4")
            .is_file()
    {
        eprintln!("The first 60 fps segment did not finish before recovery.");
        return ExitCode::FAILURE;
    }
    if scenario == "no-codecs" || scenario == "lite-folder-cancel" {
        assert!(calls.is_empty(), "unexpected portal access: {calls:?}");
    } else if scenario == "lite-shortcut" {
        assert_eq!(
            *calls,
            ["create", "select", "start", "remote", "close", "close"]
        );
    } else if let Some(attempt) = cancel_on {
        let mut expected = ["create", "select", "start", "remote", "close"].repeat(attempt - 1);
        expected.extend(["create", "select", "start", "close"]);
        assert_eq!(*calls, expected);
    } else if retry || lite_multiple_attempts || scenario == "rate-live" {
        let cancelled_retry =
            scenario == "lite-repeat" && env::var_os("RUSTSTUDIO_PRIVATE_COMPARE_CANCEL").is_some();
        let attempts = if cancelled_retry {
            4
        } else if (scenario == "lite-repeat"
            && (env::var_os("RUSTSTUDIO_PRIVATE_COMPARE_RETRY").is_some()
                || env::var_os("RUSTSTUDIO_PRIVATE_SLICE_RETRY").is_some()))
            || matches!(
                scenario.to_str(),
                Some(
                    "lite-retry-server-fixed-mic"
                        | "lite-retry-missing-mic"
                        | "lite-mic-preview-cancel"
                )
            )
        {
            3
        } else {
            2
        };
        assert_eq!(
            *calls,
            ["create", "select", "start", "remote", "close"].repeat(attempts)
        );
    } else {
        assert_eq!(*calls, ["create", "select", "start", "remote", "close"]);
    }
    ExitCode::from(result.code().unwrap_or(2) as u8)
}

#[cfg(not(target_os = "linux"))]
fn main() {}
