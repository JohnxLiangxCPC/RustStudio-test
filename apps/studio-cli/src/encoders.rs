//! Linux H.264 hardware inventory. Only an explicit sample request writes a file.
use std::{
    ffi::{OsStr, OsString},
    io,
    num::NonZeroU32,
    path::Path,
    process::ExitCode,
};
use studio_core::recording::RecordingMode;
use studio_platform::linux_codecs::hardware::{Backend, MAX_SECONDS, Profile, Registration, Trial};

fn describe(trial: &Trial) -> String {
    let latency = match &trial.latency {
        Some(times) => format!(
            "encoder p50 {:.3} ms, p95 {:.3} ms, max {:.3} ms at frame {}, over one period {}/{}",
            times.p50.as_secs_f64() * 1000.0,
            times.p95.as_secs_f64() * 1000.0,
            times.max.as_secs_f64() * 1000.0,
            times.max_index,
            times.over_period,
            trial.frames,
        ),
        None => "encoder latency unavailable".to_string(),
    };
    format!(
        "encoded {} frames, {} bytes, first {:.3} ms, total {:.3} ms, device {}, IDRs {}, max GOP {} frames, {latency}",
        trial.frames,
        trial.bytes,
        trial.first.as_secs_f64() * 1000.0,
        trial.elapsed.as_secs_f64() * 1000.0,
        trial.device.as_deref().unwrap_or("unreported"),
        trial.idrs,
        trial.max_gop
    )
}

fn check(
    backend: Backend,
    profile: Profile,
    seconds: u32,
    sample: Option<&Path>,
) -> io::Result<()> {
    let target = format!(
        "{} {} CBR {} kbps",
        backend.factory(),
        profile.name(),
        profile.kbps()
    );
    let trial = backend
        .probe_for(profile, seconds, sample)
        .map_err(|err| io::Error::new(err.kind(), format!("{target}: {err}")))?;
    println!("{target}: {}, {seconds} s of video", describe(&trial));
    Ok(())
}

fn inventory() -> io::Result<()> {
    println!("Linux H.264, 1 s generated NV12 per trial, one session at a time");
    let mut encoded = 0;
    for backend in Backend::ALL {
        let plugin = backend.plugin();
        let factory = backend.factory();
        match backend.registration()? {
            Registration::MissingPlugin => println!("{factory}: plugin {plugin} not found"),
            Registration::MissingFactory(version) => {
                println!("{factory}: plugin {plugin} {version} present, encoder not registered");
            }
            Registration::Registered(version) => {
                println!("{factory}: plugin {plugin} {version}, testing");
                for profile in Profile::ALL {
                    match check(backend, profile, 1, None) {
                        Ok(()) => encoded += 1,
                        Err(err) => println!("Failed: {err}"),
                    }
                }
            }
        }
    }
    println!("Hardware profiles encoded: {encoded}");
    if encoded == 0 {
        println!("Check the GStreamer plugins, GPU driver and device access.");
    }
    Ok(())
}

fn positive(value: &OsStr) -> Option<NonZeroU32> {
    let text = value.to_str()?;
    if !text.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    text.parse().ok()
}

fn duration(value: &OsStr) -> Option<u32> {
    positive(value)
        .map(NonZeroU32::get)
        .filter(|n| *n <= MAX_SECONDS)
}

fn options(args: &[OsString]) -> Option<(u32, Option<&Path>)> {
    let mut seconds = None;
    let mut sample = None;
    for pair in args.chunks(2) {
        let [key, value] = pair else { return None };
        if key == "--seconds" && seconds.is_none() {
            seconds = Some(duration(value)?);
        } else if key == "--sample"
            && sample.is_none()
            && !value.is_empty()
            && !value.as_encoded_bytes().starts_with(b"--")
        {
            sample = Some(Path::new(value));
        } else {
            return None;
        }
    }
    Some((seconds.unwrap_or(1), sample))
}

pub fn run(args: &[OsString]) -> ExitCode {
    let result = if args.is_empty() {
        inventory()
    } else if let [flag, name, mode, extra @ ..] = args
        && flag == "--require"
        && let Some(backend) = Backend::ALL.into_iter().find(|b| name == b.factory())
        && let Some(profile) = Profile::ALL.into_iter().find(|p| mode == p.name().as_str())
        && let Some((seconds, sample)) = options(extra)
    {
        check(backend, profile, seconds, sample)
    } else {
        eprintln!(
            "Usage: studio-cli probe-encoders [--require <vah264enc|vah264lpenc|nvh264enc> <720p30|720p60|1080p30|1080p60> [--seconds 1..=60] [--sample <new-file.h264>]]"
        );
        return ExitCode::from(2);
    };
    match result {
        Ok(()) => ExitCode::SUCCESS,
        Err(err) => {
            eprintln!("probe-encoders: {err}");
            ExitCode::FAILURE
        }
    }
}

#[test]
fn report_cold_start_and_total_duration_separately() {
    use std::time::Duration;
    let mut trial = Trial {
        latency: None,
        frames: 60,
        bytes: 4096,
        idrs: 1,
        max_gop: 60,
        first: std::time::Duration::from_micros(500),
        elapsed: std::time::Duration::from_millis(1100),
        device: Some("CUDA 2".into()),
    };
    assert!(describe(&trial).contains("encoder latency unavailable"));
    trial.latency = Some(studio_platform::linux_codecs::hardware::Latency {
        p50: Duration::from_millis(2),
        p95: Duration::from_millis(5),
        max: Duration::from_millis(27),
        max_index: 42,
        over_period: 2,
    });
    let result = describe(&trial);
    assert!(result.contains(
        "encoder p50 2.000 ms, p95 5.000 ms, max 27.000 ms at frame 42, over one period 2/60"
    ));
    assert!(result.contains("60 frames, 4096 bytes"));
    assert!(result.contains("first 0.500 ms, total 1100.000 ms"));
    assert!(result.contains("device CUDA 2"));
    assert!(result.contains("IDRs 1, max GOP 60 frames"));
}

#[test]
fn accept_sample_and_duration_in_either_order() {
    let sample = Path::new("result.h264");
    assert_eq!(options(&[]), Some((1, None)));
    for args in [
        ["--sample", "result.h264", "--seconds", "60"],
        ["--seconds", "60", "--sample", "result.h264"],
    ] {
        assert_eq!(options(&args.map(OsString::from)), Some((60, Some(sample))));
    }
}

pub fn trial_options(args: &[OsString]) -> Option<(RecordingMode, Option<Backend>)> {
    let options = diagnostic_options(args)?;
    (!options.scheduler && options.seconds.is_none() && options.segment_seconds.is_none())
        .then_some((options.profile, options.hardware))
}

#[derive(Debug, PartialEq)]
pub struct DiagnosticOptions {
    pub profile: RecordingMode,
    pub hardware: Option<Backend>,
    pub scheduler: bool,
    pub seconds: Option<u32>,
    pub segment_seconds: Option<NonZeroU32>,
}

pub fn diagnostic_options(args: &[OsString]) -> Option<DiagnosticOptions> {
    let mut seconds = None;
    let mut segment_seconds = None;
    let mut profile = None;
    let mut hardware = None;
    let mut scheduler = false;
    let mut args = args.iter();
    while let Some(flag) = args.next() {
        if flag == "--trace-scheduler" && !scheduler {
            scheduler = true;
            continue;
        }
        let value = args.next()?;
        if flag == "--seconds" && seconds.is_none() {
            seconds = Some(duration(value)?);
        } else if flag == "--segment-seconds" && segment_seconds.is_none() {
            segment_seconds = Some(positive(value)?);
        } else if flag == "--profile" && profile.is_none() {
            profile = Some(
                RecordingMode::ALL
                    .into_iter()
                    .find(|mode| value == mode.name())?,
            );
        } else if flag == "--require" && hardware.is_none() {
            hardware = Some(Backend::ALL.into_iter().find(|b| value == b.factory())?);
        } else {
            return None;
        }
    }
    (!(scheduler && hardware.is_some())).then_some(DiagnosticOptions {
        profile: profile.unwrap_or_default(),
        hardware,
        scheduler,
        seconds,
        segment_seconds,
    })
}

#[test]
fn named_trials_keep_the_requested_encoder_and_profile() {
    for backend in Backend::ALL {
        let require = ["--require", backend.factory()];
        for mode in RecordingMode::ALL {
            let profile = ["--profile", mode.name()];
            for order in [[require, profile], [profile, require]] {
                let args: Vec<_> = order.into_iter().flatten().map(OsString::from).collect();
                assert_eq!(trial_options(&args), Some((mode, Some(backend))));
            }
        }
    }
}

#[test]
fn scheduler_tracing_is_exclusive_to_offline_software_trials() {
    let options = |args: &[&str]| args.iter().map(OsString::from).collect::<Vec<_>>();
    for args in [
        options(&["--trace-scheduler", "--profile", "720p60"]),
        options(&["--profile", "720p60", "--trace-scheduler"]),
    ] {
        assert_eq!(
            diagnostic_options(&args),
            Some(DiagnosticOptions {
                profile: RecordingMode::Hd60,
                hardware: None,
                scheduler: true,
                seconds: None,
                segment_seconds: None,
            })
        );
        assert_eq!(trial_options(&args), None);
    }
    for args in [
        &["--trace-scheduler", "--require", "vah264enc"][..],
        &["--require", "nvh264enc", "--trace-scheduler"],
        &["--trace-scheduler", "--trace-scheduler"],
        &["--trace-scheduler", "--profile"],
    ] {
        assert_eq!(diagnostic_options(&options(args)), None);
    }
}

#[test]
fn recording_duration_is_bounded_and_does_not_change_preflight() {
    let args = |values: &[&str]| values.iter().map(OsString::from).collect::<Vec<_>>();
    assert_eq!(diagnostic_options(&[]).unwrap().seconds, None);
    let full = args(&[
        "--seconds",
        "60",
        "--trace-scheduler",
        "--profile",
        "720p60",
    ]);
    let options = diagnostic_options(&full).unwrap();
    assert_eq!(options.seconds, Some(60));
    assert_eq!(options.profile, RecordingMode::Hd60);
    assert!(options.scheduler);
    let brief = args(&["--require", "vah264enc", "--seconds", "1"]);
    assert_eq!(diagnostic_options(&brief).unwrap().seconds, Some(1));
    assert_eq!(trial_options(&brief), None);
    for value in ["", "0", "61", "-1", "+1", "2.0", " 2", "4294967296"] {
        assert!(diagnostic_options(&args(&["--seconds", value])).is_none());
    }
    assert!(diagnostic_options(&args(&["--seconds"])).is_none());
    assert!(diagnostic_options(&args(&["--seconds", "2", "--seconds", "2"])).is_none());
}

#[test]
fn rotation_is_independent_of_clip_length_and_preflight() {
    let args = ["--segment-seconds", "10", "--seconds", "60"].map(OsString::from);
    let trial = diagnostic_options(&args).unwrap();
    assert_eq!(trial.seconds, Some(60));
    assert_eq!(trial.segment_seconds, NonZeroU32::new(10));
    assert_eq!(trial_options(&args[..2]), None);
    for value in ["0", "+2", "2.5", "4294967296"] {
        assert!(diagnostic_options(&["--segment-seconds", value].map(OsString::from)).is_none());
    }
    let repeated = ["--segment-seconds", "2", "--segment-seconds", "3"].map(OsString::from);
    assert!(diagnostic_options(&repeated).is_none());
}
