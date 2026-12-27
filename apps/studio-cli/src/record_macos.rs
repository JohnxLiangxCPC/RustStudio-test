//! Segmented macOS recording. The microphone and system playback are
//! opt-in and cannot be enabled by a probe or by an implicit fallback.
use super::{RecordingProfile, macos_probe_seconds, recording_profile};
use std::{ffi::OsString, io, num::NonZeroU32, path::Path};
use studio_core::recording::RecordingConfig;

#[derive(Debug, PartialEq)]
pub(super) struct Options<'a> {
    output: &'a Path,
    same_microphone: bool,
    retry: Option<&'a Path>,
    seconds: u32,
    segment: NonZeroU32,
    cursor: bool,
    profile: RecordingProfile,
    hardware: bool,
    enter: bool,
}

pub(super) fn parse(args: &[OsString]) -> Option<Options<'_>> {
    let [output, duration, audio, rest @ ..] = args else {
        return None;
    };
    if output.is_empty()
        || output.as_encoded_bytes().starts_with(b"--")
        || audio != "--system-and-mic"
    {
        return None;
    }
    let seconds = macos_probe_seconds(duration)?;
    let mut cursor = true;
    let mut profile = None;
    let mut hardware = false;
    let mut enter = false;
    let mut segment = None;
    let mut retry = None;
    let mut same_microphone = false;
    let mut iter = rest.iter();
    while let Some(flag) = iter.next() {
        match flag.to_str()? {
            "--segment-seconds" if segment.is_none() => {
                segment = Some(iter.next()?.to_str()?.parse().ok()?)
            }
            "--retry-output" if retry.is_none() => {
                let path = Path::new(iter.next()?);
                if path.file_name().is_none()
                    || path.as_os_str().as_encoded_bytes().starts_with(b"--")
                    || path == Path::new(output)
                {
                    return None;
                }
                retry = Some(path);
            }
            "--same-microphone" if !same_microphone => same_microphone = true,
            "--stop-on-enter" if !enter => enter = true,
            "--no-cursor" if cursor => cursor = false,
            "--require-hardware" if !hardware => hardware = true,
            "--profile" if profile.is_none() => profile = Some(recording_profile(iter.next()?)?),
            _ => return None,
        }
    }
    if same_microphone && retry.is_none() {
        return None;
    }
    Some(Options {
        output: Path::new(output),
        retry,
        same_microphone,
        seconds,
        segment: segment.unwrap_or(RecordingConfig::DEFAULT_SEGMENT_SECONDS),
        cursor,
        profile: profile.unwrap_or_default(),
        hardware,
        enter,
    })
}

#[cfg(all(
    target_os = "macos",
    feature = "macos-capture",
    feature = "macos-codecs"
))]
pub(super) fn run(options: Options<'_>) -> io::Result<()> {
    let Options {
        output,
        retry,
        same_microphone,
        seconds,
        segment,
        cursor,
        profile,
        hardware,
        enter,
    } = options;
    let control = if same_microphone {
        studio_recorder::Control::with_fixed_microphone(profile)
    } else {
        studio_recorder::Control::with_profile(profile)
    };
    let control = super::listen_for_enter(enter, control)?;
    eprintln!(
        "Select one window or display to record up to {seconds} s of screen, system audio and default microphone. Playback may include other apps."
    );
    if let Some(path) = retry {
        eprintln!(
            "On a live input timeout, select a source again to retry once in {}.",
            path.display()
        );
        if same_microphone {
            eprintln!(
                "Retry requires the original Core Audio microphone. A different source will be rejected."
            );
        }
    }
    let Some((saved_path, (report, encoded))) = studio_recorder::macos_av::with_recovery(
        output,
        retry,
        seconds,
        &control,
        |path, limit, session| {
            eprintln!("{}", super::segment_notice(limit, segment));
            studio_recorder::macos_av::record_segmented(
                path, limit, segment, cursor, session, hardware,
            )
            .inspect(|saved| {
                if saved.is_some() {
                    super::report_saved_stop(session);
                }
            })
            .inspect_err(|_| super::report_interruption(session))
        },
        |error, remaining| {
            eprintln!("Recording interrupted: {error}");
            eprintln!("{}", recovery_budget(&options, control.frames(), remaining));
            eprintln!("{}", retry_notice(error, remaining, same_microphone));
        },
    )?
    else {
        if control.stop_requested() {
            println!("Stopped before the first complete interval. No recording created.");
        } else {
            println!("Selection cancelled. No recording created.");
        }
        return Ok(());
    };
    println!(
        "{}\n{}\n{}\n{}\n{}\n{}\n{}",
        report.capture.video,
        report.capture.playback,
        report.capture.microphone,
        report.capture.alignment,
        report.mix,
        report.conversion,
        report.playout
    );
    if saved_path != output {
        eprintln!(
            "Recovery completed separately. Saved counts cover only the new recording. The first directory may contain an incomplete segment."
        );
    }
    print_saved(saved_path, profile, report.playout.frames, encoded);
    Ok(())
}

#[cfg(all(
    target_os = "macos",
    feature = "macos-capture",
    feature = "macos-codecs"
))]
pub(super) fn trial(path: &Path, profile: RecordingProfile, hardware: bool) -> io::Result<()> {
    let (frames, encoded) = studio_recorder::macos_av::synthetic_segments(path, profile, hardware)?;
    print_saved(path, profile, frames, encoded);
    Ok(())
}

#[cfg(not(all(
    target_os = "macos",
    feature = "macos-capture",
    feature = "macos-codecs"
)))]
pub(super) fn trial(_: &Path, _: RecordingProfile, _: bool) -> io::Result<()> {
    Err(io::Error::new(
        io::ErrorKind::Unsupported,
        "test-segments-macos requires macOS 14+ with --features macos-capture,macos-codecs",
    ))
}

#[cfg(all(
    target_os = "macos",
    feature = "macos-capture",
    feature = "macos-codecs"
))]
fn print_saved(
    output: &Path,
    profile: RecordingProfile,
    frames: u32,
    encoded: studio_recorder::macos_av::Encoded,
) {
    if let Some(timing) = encoded.timing {
        println!(
            "VideoToolbox frames={} nv12_bytes={} prepare_ns={} encode_ns={} peak_ns={} over_budget={}",
            timing.frames,
            timing.copied_bytes,
            timing.prepare.as_nanos(),
            timing.encode.as_nanos(),
            timing.peak.as_nanos(),
            timing.over_budget
        );
    }
    let saved = if encoded.segments == 1 {
        output.join("00001.mp4")
    } else {
        output.to_owned()
    };
    println!(
        "Saved {} {} hardware={} frames={} packets={} leading={} padding={} segments={}",
        saved.display(),
        profile.name(),
        encoded.hardware,
        frames,
        encoded.packets,
        encoded.leading,
        encoded.padding,
        encoded.segments
    );
}

#[cfg(not(all(
    target_os = "macos",
    feature = "macos-capture",
    feature = "macos-codecs"
)))]
pub(super) fn run(_: Options<'_>) -> io::Result<()> {
    Err(io::Error::new(
        io::ErrorKind::Unsupported,
        "record-macos requires macOS 14+ with --features macos-capture,macos-codecs",
    ))
}

#[cfg(any(
    test,
    all(
        target_os = "macos",
        feature = "macos-capture",
        feature = "macos-codecs"
    )
))]
fn recovery_budget(options: &Options<'_>, submitted: u32, remaining: u32) -> String {
    let mic = if options.same_microphone {
        "original"
    } else {
        "default"
    };
    format!(
        "Recovery budget: profile={} total_seconds={} segment_seconds={} submitted_frames={submitted} remaining_seconds={remaining} microphone={mic}",
        options.profile.name(),
        options.seconds,
        options.segment,
    )
}

#[cfg(any(
    test,
    all(
        target_os = "macos",
        feature = "macos-capture",
        feature = "macos-codecs"
    )
))]
fn retry_notice(error: &io::Error, remaining: u32, fixed: bool) -> String {
    use studio_recorder::DeliveryStall;
    let hint = if fixed && DeliveryStall::from_error(error) == Some(DeliveryStall::Microphone) {
        "Check that the original microphone is connected."
    } else {
        studio_recorder::input_retry_hint(error).unwrap_or("Check the inputs.")
    };
    let microphone = if fixed { "original" } else { "default" };
    format!(
        "{hint} Select a window or display again for up to {remaining} s. System audio and the {microphone} microphone will be recorded. Cancel the picker to stop."
    )
}

#[test]
fn recovery_budget_reports_all_submissions_including_an_unpublished_tail() {
    let mut args = [
        "out",
        "90",
        "--system-and-mic",
        "--segment-seconds",
        "10",
        "--profile",
        "1080p30",
        "--retry-output",
        "second",
    ]
    .map(OsString::from)
    .to_vec();
    for mode in ["default", "original"] {
        let options = parse(&args).unwrap();
        assert_eq!(
            recovery_budget(&options, 401, 76),
            format!(
                "Recovery budget: profile=1080p30 total_seconds=90 segment_seconds=10 submitted_frames=401 remaining_seconds=76 microphone={mode}"
            )
        );
        args.push("--same-microphone".into());
    }
}

#[test]
fn pinned_retry_preserves_input_specific_advice_and_consent() {
    use studio_recorder::DeliveryStall;
    for (stall, hint) in [
        (DeliveryStall::Screen, "screen sharing"),
        (DeliveryStall::Playback, "default playback device"),
        (
            DeliveryStall::Microphone,
            "original microphone is connected",
        ),
    ] {
        let error = io::Error::new(io::ErrorKind::TimedOut, stall);
        let message = retry_notice(&error, 27, true);
        assert!(message.contains(hint) && message.contains("27 s"));
        assert!(message.contains("System audio and the original microphone"));
        assert!(!message.contains("default input"));
        assert!(retry_notice(&error, 27, false).contains("the default microphone"));
    }
}

#[test]
fn profile_and_hardware_are_fixed_before_selection() {
    let args = ["out", "1", "--system-and-mic"].map(OsString::from);
    let default = parse(&args).unwrap();
    assert_eq!(
        default,
        Options {
            output: Path::new("out"),
            retry: None,
            same_microphone: false,
            seconds: 1,
            segment: NonZeroU32::new(300).unwrap(),
            cursor: true,
            profile: RecordingProfile::Hd30,
            hardware: false,
            enter: false,
        }
    );
    let full = [
        "out",
        "28800",
        "--system-and-mic",
        "--require-hardware",
        "--segment-seconds",
        "20",
        "--same-microphone",
        "--retry-output",
        "second take",
        "--stop-on-enter",
        "--profile",
        "1080p30",
        "--no-cursor",
    ]
    .map(OsString::from);
    assert_eq!(
        parse(&full).unwrap(),
        Options {
            output: Path::new("out"),
            retry: Some(Path::new("second take")),
            same_microphone: true,
            seconds: 28800,
            segment: NonZeroU32::new(20).unwrap(),
            cursor: false,
            profile: RecordingProfile::FullHd30,
            hardware: true,
            enter: true,
        }
    );
}
