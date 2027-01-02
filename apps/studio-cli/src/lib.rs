//! Native recording sessions shared by the desktop and command line.
#[cfg(any(windows, test, all(target_os = "linux", feature = "linux-codecs")))]
mod aac;
#[cfg(all(test, target_os = "linux", feature = "linux-codecs"))]
mod adts;
mod audio_probe;
mod control;
pub mod still;
#[cfg(any(
    test,
    windows,
    all(
        target_os = "linux",
        feature = "linux-codecs",
        feature = "linux-pipewire"
    )
))]
mod encoder_queue;
mod recovery;
#[cfg(any(
    test,
    windows,
    all(
        target_os = "macos",
        feature = "macos-capture",
        feature = "macos-codecs"
    )
))]
mod segment_trial;
pub use recovery::{
    PlayoutDeadline, Retry, input_retry_hint, suggested_profile, with_recovery, with_retry_policy,
};
#[cfg(any(test, all(target_os = "macos", feature = "macos-capture")))]
pub mod macos_av;
mod preview;
pub use preview::PREVIEW_SIZE;
#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
mod linux_av;
#[cfg(all(target_os = "linux", feature = "linux-codecs"))]
mod linux_record;
#[cfg(any(windows, test, all(target_os = "linux", feature = "linux-pipewire")))]
mod playout;
#[cfg(any(test, windows, all(target_os = "linux", feature = "linux-codecs")))]
mod software_check;
#[cfg(any(test, windows, all(target_os = "linux", feature = "linux-codecs")))]
pub use software_check::preflight_counts;
#[cfg(any(test, windows, all(target_os = "linux", feature = "linux-codecs")))]
mod test_signal;
#[cfg(windows)]
mod windows_record;

#[cfg(any(windows, all(target_os = "linux", feature = "linux-pipewire")))]
pub use audio_probe::compare_pulses as compare_audio_pulses;
#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
pub use audio_probe::delays::run as compare_audio_delays;
#[cfg(any(test, all(target_os = "macos", feature = "macos-capture")))]
pub use audio_probe::host_mix;
pub use audio_probe::run as probe_audio;
#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
pub use audio_probe::{
    run_fixed_microphone as probe_audio_fixed_microphone,
    run_fixed_with_latency as probe_audio_fixed_with_latency,
    run_short_slice as probe_audio_short_slice,
    trace_fixed_microphone as trace_audio_fixed_microphone,
    trace_fixed_pulses as trace_audio_fixed_pulses,
    trace_fixed_pulses_with_latency as trace_audio_fixed_pulses_with_latency,
};

/// Optional timing evidence for the dual-input host probe.
#[derive(Clone, Copy, PartialEq, Eq)]
pub enum PulseMode {
    Off,
    Compare,
    Trace,
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
pub use audio_probe::run_traced as probe_audio_traced;
#[cfg(any(windows, all(target_os = "linux", feature = "linux-pipewire")))]
pub use audio_probe::trace_pulses as trace_audio_pulses;
pub use control::{GapPackets, PreviewLoss, PreviewRun, PreviewGapCounts, PreviewSharedGap, incomplete_frames};
#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
pub use control::{InputPacketLength, LinuxAudio};
pub use control::{
    Control, DequeueTiming, DropoutWindow, EncoderBacklog, GraphGaps, InputActivity,
    InputDiagnostics, InputGapPublication, InputPacketSizes, InputTiming, PictureUse, PreviewImage, PreviewPause,
    PreviewRead, RecordingEncoder, RepeatComparison, RepeatDispatch, RepeatTiming, ZeroReturnRead,
};
#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
pub use linux_av::{probe as probe_av, probe_mode as probe_av_mode};
#[cfg(all(target_os = "linux", feature = "linux-codecs"))]
pub use linux_record::{
    check_encoder as check_linux_encoder, run_segmented_trial as test_linux_segments,
    run_trial as test_linux_duration, scheduler_trial as test_linux_scheduler,
    synthetic as test_linux, synthetic_for as test_linux_for, synthetic_with as test_linux_with,
};
use std::{io, num::NonZeroU32, path::Path};
pub use studio_core::recording::{RecordingMode, RecordingProfile, StorageEstimate};
pub use studio_platform::DeliveryStall;
#[cfg(windows)]
pub use windows_record::{
    synthetic as test_windows, synthetic_segments as test_windows_segments,
    synthetic_with_lead as test_windows_with_lead,
};

/// Format the slowest completed MP4 from one recording attempt for CLI and Lite.
pub fn finalization_report(timing: studio_core::recording::SegmentTiming) -> String {
    let ms = |value: std::time::Duration| value.as_secs_f64() * 1000.0;
    format!(
        "Slowest MP4 finalization: segment {} took {:.3} ms (trailer {:.3}, sync {:.3}, publication {:.3} ms)",
        timing.segment,
        ms(timing.total()),
        ms(timing.trailer),
        ms(timing.sync),
        ms(timing.publication),
    )
}

#[test]
fn report_finalization_components_for_the_same_segment() {
    use std::time::Duration;
    assert_eq!(
        finalization_report(studio_core::recording::SegmentTiming {
            segment: 3,
            trailer: Duration::from_micros(221),
            sync: Duration::from_millis(320),
            publication: Duration::from_micros(19),
        }),
        "Slowest MP4 finalization: segment 3 took 320.240 ms (trailer 0.221, sync 320.000, publication 0.019 ms)"
    );
}

#[cfg(all(target_os = "linux", feature = "linux-codecs"))]
pub use studio_platform::linux_codecs::available_space;
#[cfg(all(
    target_os = "macos",
    feature = "macos-capture",
    feature = "macos-codecs"
))]
pub use studio_platform::macos::available_space;
#[cfg(windows)]
pub use studio_platform::windows::available_space;

pub const AVAILABLE: bool = cfg!(any(
    windows,
    all(
        target_os = "macos",
        feature = "macos-capture",
        feature = "macos-codecs"
    ),
    all(
        target_os = "linux",
        feature = "linux-codecs",
        feature = "linux-pipewire"
    )
));

#[derive(Debug, PartialEq, Eq)]
pub enum Outcome {
    Cancelled,
    Saved { segments: u32 },
}

/// VisualOn AAC adds 1/30 second before the recorded PCM at either rate.
fn recording_lead_frames(mode: RecordingMode) -> u32 {
    if cfg!(target_os = "linux") {
        mode.fps() / 30
    } else {
        0
    }
}

// The headless estimator is available without loading the native codecs.
fn frame_counts(mode: RecordingMode, seconds: NonZeroU32) -> io::Result<(u32, u32)> {
    let overflow = || io::Error::new(io::ErrorKind::InvalidInput, "recording duration overflow");
    let captured = seconds.get().checked_mul(mode.fps()).ok_or_else(overflow)?;
    let stored = captured
        .checked_add(recording_lead_frames(mode))
        .ok_or_else(overflow)?;
    Ok((captured, stored))
}

/// The same MP4 requirement checked before native source selection. This
/// does not query the filesystem, probe devices or reserve any space.
pub fn storage_estimate(
    profile: impl Into<RecordingMode>,
    seconds: NonZeroU32,
) -> io::Result<StorageEstimate> {
    let mode = profile.into();
    let (_, stored) = frame_counts(mode, seconds)?;
    Ok(StorageEstimate::for_mp4(mode, stored))
}

#[test]
fn sixty_fps_estimates_reserve_the_entire_codec_lead_and_check_duration() {
    let lead = if cfg!(target_os = "linux") { 2 } else { 0 };
    for mode in [RecordingMode::Hd60, RecordingMode::FullHd60] {
        for seconds in [1, 60, 7200, u32::MAX / 60] {
            let duration = NonZeroU32::new(seconds).unwrap();
            let captured = seconds * 60;
            assert_eq!(
                frame_counts(mode, duration).unwrap(),
                (captured, captured + lead)
            );
            assert_eq!(
                storage_estimate(mode, duration).unwrap(),
                StorageEstimate::for_mp4(mode, captured + lead)
            );
        }
        let overflow = NonZeroU32::new(u32::MAX / 60 + 1).unwrap();
        assert_eq!(
            storage_estimate(mode, overflow).unwrap_err().kind(),
            io::ErrorKind::InvalidInput
        );
    }
}

#[test]
fn estimates_include_only_the_platform_lead_in_and_reject_overflow() {
    let extra = u64::from(cfg!(target_os = "linux"));
    for (profile, bytes) in [
        (RecordingProfile::Hd30, 18_920),
        (RecordingProfile::FullHd30, 40_640),
    ] {
        for seconds in [60, 3600, 28_800, u32::MAX / 30] {
            let duration = NonZeroU32::new(seconds).unwrap();
            assert_eq!(
                storage_estimate(profile, duration).unwrap().bytes,
                (u64::from(seconds) * 30 + extra) * bytes
            );
        }
        let overflow = NonZeroU32::new(u32::MAX / 30 + 1).unwrap();
        assert_eq!(
            storage_estimate(profile, overflow).unwrap_err().kind(),
            io::ErrorKind::InvalidInput
        );
    }
}

/// Blocking entry point for both the CLI and desktop worker. Supply a fresh
/// control per session. A successful return implies all workers have joined.
/// macOS preview requires an active AppKit event loop on the main thread.
/// Only call that mode from the Lite worker after explicit source selection.
pub fn record(
    path: &Path,
    seconds: NonZeroU32,
    segment: NonZeroU32,
    cursor: bool,
    control: &Control,
) -> io::Result<Outcome> {
    let (frames, stored) = frame_counts(control.mode(), seconds)?;
    if control.stop_requested() {
        return Ok(Outcome::Cancelled);
    }
    #[cfg(all(
        target_os = "linux",
        feature = "linux-codecs",
        feature = "linux-pipewire"
    ))]
    use linux_record::capture;
    #[cfg(windows)]
    use windows_record::capture;
    #[cfg(any(
        windows,
        all(
            target_os = "linux",
            feature = "linux-codecs",
            feature = "linux-pipewire"
        )
    ))]
    {
        record_with_progress(path, segment, control, |session| {
            let session = session.prepare_live(stored, available_space)?;
            capture(session, path, frames, cursor, control)
        })
    }
    #[cfg(all(
        target_os = "macos",
        feature = "macos-capture",
        feature = "macos-codecs"
    ))]
    {
        let _ = (frames, stored);
        let result =
            macos_av::record_segmented(path, seconds.get(), segment, cursor, control, false)?;
        Ok(match result {
            Some((_, encoded)) => Outcome::Saved {
                segments: encoded.segments,
            },
            None => Outcome::Cancelled,
        })
    }
    #[cfg(not(any(
        windows,
        all(
            target_os = "macos",
            feature = "macos-capture",
            feature = "macos-codecs"
        ),
        all(
            target_os = "linux",
            feature = "linux-codecs",
            feature = "linux-pipewire"
        )
    )))]
    {
        let _ = (frames, stored, path, segment, cursor);
        Err(io::Error::new(
            io::ErrorKind::Unsupported,
            "Recording requires Windows, a macOS capture and codec build, or Linux with PipeWire and system codecs.",
        ))
    }
}

#[test]
fn cancelled_session_never_opens_storage_or_devices() {
    let control = Control::default();
    control.stop();
    assert_eq!(
        record(
            Path::new("."),
            NonZeroU32::MIN,
            NonZeroU32::MIN,
            true,
            &control
        )
        .unwrap(),
        Outcome::Cancelled
    );
    assert_eq!(control.frames(), 0);
    assert_eq!(
        record(
            Path::new("."),
            NonZeroU32::MAX,
            NonZeroU32::MIN,
            true,
            &Control::default()
        )
        .unwrap_err()
        .kind(),
        io::ErrorKind::InvalidInput
    );
}

#[cfg(any(
    test,
    windows,
    all(
        target_os = "linux",
        feature = "linux-codecs",
        feature = "linux-pipewire"
    )
))]
fn record_with_progress<T>(
    path: &Path,
    segment: std::num::NonZeroU32,
    control: &Control,
    capture: impl FnOnce(studio_core::recording::RecordingSession) -> io::Result<T>,
) -> io::Result<T> {
    use studio_core::recording::RecordingSession;
    #[cfg(windows)]
    let session = if control.mode().fps() == 30 {
        RecordingSession::with_aac_edits(
            path,
            control.profile(),
            studio_platform::windows::encoder::AAC_FRAMES as u32,
            segment,
        )
    } else {
        Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "expected a 30 fps session",
        ))
    };
    #[cfg(not(windows))]
    let session = {
        #[cfg(all(
            target_os = "linux",
            feature = "linux-codecs",
            feature = "linux-pipewire"
        ))]
        let edited = control.linux_aac_edits();
        #[cfg(not(all(
            target_os = "linux",
            feature = "linux-codecs",
            feature = "linux-pipewire"
        )))]
        let edited = false;
        if edited {
            // VisualOn delay is paired with black pictures, so retain the
            // entire first audio track and only trim history at later cuts.
            RecordingSession::with_aac_edits(path, control.mode(), 0, segment)
        } else {
            RecordingSession::with_profile(path, segment, control.mode())
        }
    };
    let session =
        session.map_err(|e| io::Error::new(e.kind(), format!("{}: {e}", path.display())))?;
    let progress = session.progress();
    control.track_publication(progress.clone())?;
    // Both backends join the encoder before returning, so the final count
    // includes any segment published while capture was stopping.
    capture(session).map_err(|cause| progress.failure(cause))
}

#[test]
fn preflight_failure_reports_destination_without_claiming_a_partial_file() {
    let path = std::env::temp_dir().join(format!("ruststudio-no-space-{}", std::process::id()));
    let control = Control::with_profile(RecordingProfile::FullHd30);
    let error = record_with_progress(&path, std::num::NonZeroU32::MIN, &control, |session| {
        assert_eq!(session.profile_30().unwrap(), RecordingProfile::FullHd30);
        session.preflight(30, |_| Ok(0))
    })
    .unwrap_err();
    assert_eq!(error.kind(), io::ErrorKind::StorageFull);
    let reading = studio_core::recording::StorageShortfall::from_error(&error).unwrap();
    assert_eq!(reading.parent, path.parent().unwrap());
    assert_eq!((reading.required, reading.available), (1_219_200, 0));
    let message = error.to_string();
    assert!(message.contains("Free space"));
    assert!(message.contains("No MP4 published."));
    assert!(message.contains(&path.display().to_string()));
    assert!(!message.contains("partial.mp4"));
    assert_eq!(control.completed_segments(), 0);
    assert_eq!(control.encoder(), None);
    let reused = record_with_progress(&path, std::num::NonZeroU32::MIN, &control, |_| Ok(()));
    assert_eq!(reused.unwrap_err().kind(), io::ErrorKind::InvalidInput);
    record_with_progress(
        &path,
        std::num::NonZeroU32::MIN,
        &control.next_attempt(),
        |_| Ok(()),
    )
    .unwrap();
}
