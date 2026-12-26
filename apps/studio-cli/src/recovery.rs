//! Opt-in single retry. A second selection is always a separate recording.
use crate::{Control, RecordingMode, RecordingProfile};
use std::{
    io,
    path::{Path, PathBuf},
};
use studio_platform::DeliveryStall;

/// Where the recorder first observed an expired playout deadline. This
/// identifies a phase, not the source of the delay. Slots start at zero.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum PlayoutDeadline {
    BeforePoll(u32),
    AudioPoll(u32),
    VideoProcessing(u32),
    SourcePoll,
    BeforeSubmission,
    EncoderQueue,
}

#[derive(Debug)]
pub(crate) struct DeadlineFailure {
    pub stage: PlayoutDeadline,
    pub cause: io::Error,
}

impl std::fmt::Display for DeadlineFailure {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        self.cause.fmt(f)
    }
}

impl std::error::Error for DeadlineFailure {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        Some(&self.cause)
    }
}

impl PlayoutDeadline {
    /// Follow the same trusted publication and drain wrappers as quality
    /// advice. A combined cleanup or worker failure hides its input cause.
    pub fn from_error(error: &io::Error) -> Option<Self> {
        Some(find_cause::<DeadlineFailure>(error)?.0.stage)
    }
}

/// Carries the failed profile through the recorder's publication report.
/// Only software timing failures should suggest a lower-resolution preview.
#[derive(Debug)]
struct SoftwareLoad {
    mode: RecordingMode,
    message: String,
}

impl std::fmt::Display for SoftwareLoad {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.message)
    }
}

impl std::error::Error for SoftwareLoad {}

#[cfg(any(
    test,
    windows,
    all(
        target_os = "linux",
        any(feature = "linux-pipewire", feature = "linux-codecs")
    )
))]
pub(crate) fn load_error(
    profile: impl Into<studio_core::recording::RecordingMode>,
    kind: io::ErrorKind,
    detail: String,
) -> io::Error {
    let mode = profile.into();
    let hint = match mode {
        RecordingMode::Hd30 => "Reduce CPU load and retry.",
        RecordingMode::FullHd30 => "Reduce CPU load or select 720p30 before retrying.",
        RecordingMode::Hd60 | RecordingMode::FullHd60 => "Reduce load or try 30 fps.",
    };
    io::Error::new(
        kind,
        SoftwareLoad {
            mode,
            message: format!("{detail} {hint}"),
        },
    )
}

fn software_load(error: &io::Error) -> Option<(RecordingMode, io::ErrorKind)> {
    let (load, kind) = find_cause::<SoftwareLoad>(error)?;
    Some((load.mode, kind))
}

fn find_cause<T: std::error::Error + 'static>(error: &io::Error) -> Option<(&T, io::ErrorKind)> {
    let mut cause: &(dyn std::error::Error + 'static) = error;
    loop {
        if let Some(inner) = cause.downcast_ref::<io::Error>()
            && let Some(value) = inner.get_ref().and_then(|e| e.downcast_ref::<T>())
        {
            return Some((value, inner.kind()));
        }
        cause = cause.source()?;
    }
}

/// An optional user choice. This never authorizes changing quality or
/// reselecting a source automatically.
pub fn suggested_profile(error: &io::Error) -> Option<RecordingProfile> {
    (software_load(error)?.0 == RecordingMode::FullHd30).then_some(RecordingProfile::Hd30)
}

impl Control {
    /// A software timing failure matches the current 60 fps session. This
    /// is advice only. A preview retry still needs a new explicit selection.
    pub fn suggests_30fps(&self, failure: &io::Error) -> bool {
        #[cfg(all(
            target_os = "linux",
            feature = "linux-codecs",
            feature = "linux-pipewire"
        ))]
        if self.required_backend().is_some() {
            return false;
        }
        self.mode().fps() == 60
            && software_load(failure) == Some((self.mode(), io::ErrorKind::TimedOut))
    }
}

/// Advice for manual recovery, including failures wrapped with a publication
/// report. Only Retry::restart decides whether another attempt is authorized.
pub fn input_retry_hint(error: &io::Error) -> Option<&'static str> {
    #[cfg(all(target_os = "linux", feature = "linux-portal"))]
    if let Some(failure) = studio_platform::linux::CursorFailure::from_error(error) {
        use studio_platform::linux::CursorFailure;
        return Some(match failure {
            CursorFailure::CannotInclude => {
                "Check whether the pointer is needed before choosing a preview without it."
            }
            CursorFailure::CannotHide => {
                "Check that pointer movements are safe to share before enabling the cursor."
            }
            CursorFailure::NoSupportedMode => {
                "Use a desktop portal that can hide the pointer or include it in the video."
            }
        });
    }
    if let Some(failure) = studio_platform::FixedMicrophoneError::from_error(error) {
        return Some(failure.hint());
    }
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    if let Some(failure) = studio_platform::linux::audio::AudioFailure::from_error(error) {
        return Some(failure.hint());
    }
    Some(match DeliveryStall::from_error(error)? {
        DeliveryStall::Screen => {
            "Check screen sharing and confirm the window or display is still available."
        }
        DeliveryStall::Playback => "Check the default playback device and start playing audio.",
        DeliveryStall::Microphone => "Reconnect the microphone and check the default input.",
    })
}

fn destination(path: &Path) -> io::Result<PathBuf> {
    let name = path.file_name().ok_or_else(|| {
        io::Error::new(
            io::ErrorKind::InvalidInput,
            "Expected a new recording directory.",
        )
    })?;
    match path.symlink_metadata() {
        Err(e) if e.kind() == io::ErrorKind::NotFound => {}
        Err(e) => return Err(e),
        Ok(_) => {
            return Err(io::Error::new(
                io::ErrorKind::AlreadyExists,
                format!("Recording destination {} already exists.", path.display()),
            ));
        }
    }
    let parent = path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or(Path::new("."));
    Ok(parent.canonicalize()?.join(name))
}

/// Run a synchronous recording attempt. After a live delivery stall, notify
/// the caller before a single fresh attempt with a new picker and directory.
/// Each attempt must join its worker and recheck the destination on entry.
/// Count even unpublished intervals against the requested capture duration.
pub fn with_recovery<'a, T>(
    output: &'a Path,
    retry: Option<&'a Path>,
    seconds: u32,
    control: &Control,
    record: impl FnMut(&Path, u32, &Control) -> io::Result<Option<T>>,
    notify: impl FnOnce(&io::Error, u32),
) -> io::Result<Option<(&'a Path, T)>> {
    with_retry_policy(
        output,
        retry.map(Retry::Input),
        seconds,
        control,
        record,
        notify,
    )
}

/// Consent for one specific failure class and one new destination.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Retry<'a> {
    Input(&'a Path),
    At30Fps(&'a Path),
}

impl<'a> Retry<'a> {
    pub fn path(self) -> &'a Path {
        match self {
            Self::Input(path) | Self::At30Fps(path) => path,
        }
    }

    fn restart(self, control: &Control, failure: &io::Error) -> Option<Control> {
        match self {
            Self::Input(_)
                if control.frames() > 0 && DeliveryStall::from_error(failure).is_some() =>
            {
                Some(control.next_attempt())
            }
            // Preflight can fail before the first submitted picture.
            Self::At30Fps(_) if control.suggests_30fps(failure) => control.retry_at_30fps(),
            _ => None,
        }
    }
}

/// Like with_recovery, with explicit consent for either an input retry
/// or a new same-resolution 30 fps session following software overload.
pub fn with_retry_policy<'a, T>(
    output: &'a Path,
    retry: Option<Retry<'a>>,
    seconds: u32,
    control: &Control,
    mut record: impl FnMut(&Path, u32, &Control) -> io::Result<Option<T>>,
    notify: impl FnOnce(&io::Error, u32),
) -> io::Result<Option<(&'a Path, T)>> {
    if let Some(path) = retry.map(Retry::path)
        && destination(path)? == destination(output)?
    {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "Choose a separate retry directory.",
        ));
    }
    let failure = match record(output, seconds, control) {
        Ok(result) => return Ok(result.map(|value| (output, value))),
        Err(error) => error,
    };
    let Some(policy) = retry else {
        return Err(failure);
    };
    let frames = control.frames();
    let remaining = seconds.saturating_sub(frames.div_ceil(control.mode().fps()));
    if remaining == 0 || control.stop_requested() {
        return Err(failure);
    }
    let Some(fresh) = policy.restart(control, &failure) else {
        return Err(failure);
    };
    let path = policy.path();
    notify(&failure, remaining);
    if fresh.stop_requested() {
        return Err(failure);
    }
    destination(path)?;
    match record(path, remaining, &fresh)? {
        Some(value) => Ok(Some((path, value))),
        None => Err(io::Error::new(
            io::ErrorKind::Interrupted,
            "Recording recovery cancelled. No replacement recording created.",
        )),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn quality_advice_survives_publication_reporting_but_does_not_authorize_a_retry() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("first");
        let next = dir.path().join("next");
        let message = "Software 1080p30 missed a deadline.";
        let failure = |profile: RecordingProfile| {
            io::Error::new(
                io::ErrorKind::TimedOut,
                SoftwareLoad {
                    mode: profile.mode(),
                    message: message.into(),
                },
            )
        };
        assert_eq!(
            suggested_profile(&failure(RecordingProfile::FullHd30)),
            Some(RecordingProfile::Hd30)
        );
        assert_eq!(suggested_profile(&failure(RecordingProfile::Hd30)), None);
        assert_eq!(
            suggested_profile(&io::Error::new(io::ErrorKind::TimedOut, message)),
            None
        );
        assert_eq!(suggested_profile(&DeliveryStall::Screen.pipewire()), None);
        let control = Control::with_profile(RecordingProfile::FullHd30);
        let error = with_recovery::<()>(
            &path,
            Some(&next),
            10,
            &control,
            |folder, _, ctl| {
                assert_eq!(folder, path);
                ctl.submitted(33);
                crate::record_with_progress(folder, std::num::NonZeroU32::MIN, ctl, |_| {
                    Err(failure(ctl.profile()))
                })
            },
            |_, _| panic!("quality advice must not retry capture"),
        )
        .unwrap_err();
        assert!(error.to_string().contains("No MP4 published."));
        assert_eq!(suggested_profile(&error), Some(RecordingProfile::Hd30));
        assert_eq!(control.profile(), RecordingProfile::FullHd30);
        assert!(!next.exists());
    }

    #[test]
    fn fixed_input_failure_keeps_advice_but_cannot_restart_a_recording() {
        use studio_platform::FixedMicrophoneError;
        let dir = tempfile::tempdir().unwrap();
        for error in [
            FixedMicrophoneError::Changed,
            FixedMicrophoneError::Unavailable(io::ErrorKind::NotFound.into()),
        ] {
            let control = Control::with_profile(RecordingProfile::Hd30);
            control.submitted(30);
            let hint = error.hint();
            let wrapped = crate::record_with_progress::<()>(
                &dir.path().join("capture"),
                std::num::NonZeroU32::MIN,
                &control,
                |_| Err(io::Error::other(error)),
            )
            .unwrap_err();
            assert_eq!(input_retry_hint(&wrapped), Some(hint));
            assert!(
                Retry::Input(dir.path())
                    .restart(&control, &wrapped)
                    .is_none()
            );
            assert_eq!(
                input_retry_hint(&io::Error::other(wrapped.to_string())),
                None
            );
        }
    }

    #[test]
    #[cfg(all(
        target_os = "linux",
        feature = "linux-pipewire",
        feature = "linux-codecs"
    ))]
    fn cursor_advice_does_not_authorize_input_or_rate_recovery() {
        use studio_platform::linux::CursorFailure::*;
        let dir = tempfile::tempdir().unwrap();
        for (failure, phrase) in [
            (CannotInclude, "without it"),
            (CannotHide, "safe to share"),
            (NoSupportedMode, "desktop portal"),
        ] {
            let control = Control::linux_recording(RecordingMode::Hd60, None, None);
            control.submitted(60);
            let error = crate::record_with_progress::<()>(
                &dir.path().join("capture"),
                std::num::NonZeroU32::MIN,
                &control,
                |_| Err(io::Error::new(io::ErrorKind::Unsupported, failure)),
            )
            .unwrap_err();
            assert!(input_retry_hint(&error).unwrap().contains(phrase));
            assert_eq!(input_retry_hint(&io::Error::other(error.to_string())), None);
            for retry in [Retry::Input(dir.path()), Retry::At30Fps(dir.path())] {
                assert!(retry.restart(&control, &error).is_none());
            }
        }
    }

    #[test]
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    fn pipewire_service_advice_never_authorizes_an_input_retry() {
        use studio_platform::linux::audio::{AudioFailure, Endpoint};
        let dir = tempfile::tempdir().unwrap();
        for (failure, hint) in [
            (
                AudioFailure::AccessDenied(io::ErrorKind::PermissionDenied.into()),
                "audio capture permissions",
            ),
            (AudioFailure::Service, "PipeWire is running"),
            (
                AudioFailure::Stream(Endpoint::System),
                "device and PipeWire",
            ),
            (
                AudioFailure::Stream(Endpoint::Microphone),
                "device and PipeWire",
            ),
            (AudioFailure::FixedMicrophone, "original microphone source"),
            (AudioFailure::MicrophoneRemoved, "no longer available"),
            (AudioFailure::MicrophoneServerChanged, "service changed"),
            (AudioFailure::MicrophoneRouteChanged, "both channels"),
        ] {
            let control = Control::with_profile(RecordingProfile::Hd30);
            control.submitted(30);
            let wrapped = crate::record_with_progress::<()>(
                &dir.path().join("capture"),
                std::num::NonZeroU32::MIN,
                &control,
                |_| Err(failure.into()),
            )
            .unwrap_err();
            assert!(input_retry_hint(&wrapped).unwrap().contains(hint));
            assert!(
                Retry::Input(dir.path())
                    .restart(&control, &wrapped)
                    .is_none()
            );
            assert_eq!(
                input_retry_hint(&io::Error::other(wrapped.to_string())),
                None
            );
        }
    }

    #[test]
    fn recovery_hints_use_the_input_identity_even_after_publication_reporting() {
        let dir = tempfile::tempdir().unwrap();
        for (source, keyword) in [
            (DeliveryStall::Screen, "screen sharing"),
            (DeliveryStall::Playback, "playback device"),
            (DeliveryStall::Microphone, "microphone"),
        ] {
            let wrapped = crate::record_with_progress::<()>(
                &dir.path().join("capture"),
                std::num::NonZeroU32::MIN,
                &Control::with_profile(RecordingProfile::Hd30),
                |_| Err(source.pipewire()),
            )
            .unwrap_err();
            let advice = input_retry_hint(&wrapped).unwrap();
            assert!(advice.contains(keyword));
            assert_eq!(
                input_retry_hint(&io::Error::new(io::ErrorKind::TimedOut, source)),
                Some(advice)
            );
            assert_eq!(
                input_retry_hint(&io::Error::new(wrapped.kind(), wrapped.to_string())),
                None
            );
        }
    }

    fn stall() -> io::Error {
        io::Error::new(io::ErrorKind::TimedOut, DeliveryStall::Playback)
    }

    #[cfg(all(
        target_os = "linux",
        feature = "linux-codecs",
        feature = "linux-pipewire"
    ))]
    mod rate {
        use super::*;
        use std::time::Duration;
        use studio_platform::linux_codecs::hardware::Backend;

        fn overload(mode: RecordingMode) -> io::Error {
            crate::software_check::check_time(mode, None, Duration::from_secs(2)).unwrap_err()
        }

        #[test]
        fn software_preflight_and_live_deadlines_retry_at_the_same_size_once() {
            let dir = tempfile::tempdir().unwrap();
            let first = dir.path().join("first");
            let next = dir.path().join("next");
            for (mode, lower) in [
                (RecordingMode::Hd60, RecordingMode::Hd30),
                (RecordingMode::FullHd60, RecordingMode::FullHd30),
            ] {
                for (submitted, remaining) in [(0, 5), (60, 4), (61, 3)] {
                    let control = Control::linux_recording(mode, None, Some(Default::default()));
                    control.set_volume([75, 0]);
                    let saved = with_retry_policy(
                        &first,
                        Some(Retry::At30Fps(&next)),
                        5,
                        &control,
                        |path, seconds, attempt| {
                            assert_eq!(attempt.frames(), 0);
                            if path == first {
                                assert_eq!((seconds, attempt.mode()), (5, mode));
                                if submitted == 0 {
                                    return Err(overload(mode));
                                }
                                attempt.submitted(submitted);
                                return crate::record_with_progress(
                                    path,
                                    std::num::NonZeroU32::MIN,
                                    attempt,
                                    |_| {
                                        Err(crate::playout::deadline_error(
                                            mode,
                                            None,
                                            PlayoutDeadline::EncoderQueue,
                                            Duration::from_millis(1),
                                        ))
                                    },
                                );
                            }
                            assert_eq!(
                                (path, seconds, attempt.mode()),
                                (next.as_path(), remaining, lower)
                            );
                            assert_eq!(attempt.encoder(), None);
                            assert_eq!(attempt.required_backend(), None);
                            assert_eq!([attempt.gain(0), attempt.gain(1)], [0.75, 0.0]);
                            assert!(std::sync::Arc::ptr_eq(
                                attempt.microphone_pin().unwrap(),
                                control.microphone_pin().unwrap()
                            ));
                            Ok(Some(seconds))
                        },
                        |failure, seconds| {
                            assert_eq!(seconds, remaining);
                            assert_eq!(suggested_profile(failure), None);
                            assert!(control.suggests_30fps(failure));
                            if submitted > 0 {
                                assert!(failure.to_string().contains("No MP4 published."));
                            }
                        },
                    )
                    .unwrap();
                    assert_eq!(saved, Some((next.as_path(), remaining)));
                    assert_eq!((control.mode(), control.frames()), (mode, submitted));
                }
            }
        }

        #[test]
        fn retry_consent_is_specific_to_a_matching_software_timeout() {
            let mode = RecordingMode::Hd60;
            let control = Control::linux_recording(mode, None, None);
            control.submitted(30);
            let path = Path::new("retry");
            let policy = Retry::At30Fps(path);
            let preview = Control::linux_preview(mode, None, None);
            assert!(preview.suggests_30fps(&overload(mode)));
            assert!(policy.restart(&preview, &overload(mode)).is_none());
            assert!(
                !Control::linux_preview(mode, Some(Backend::Va), None)
                    .suggests_30fps(&overload(mode))
            );
            for error in [
                stall(),
                io::Error::new(io::ErrorKind::TimedOut, overload(mode).to_string()),
                load_error(mode, io::ErrorKind::Other, "clock disagreement".into()),
                overload(RecordingMode::FullHd60),
                crate::playout::deadline_error(
                    mode,
                    Some("vah264enc"),
                    PlayoutDeadline::EncoderQueue,
                    Duration::ZERO,
                ),
            ] {
                assert!(!preview.suggests_30fps(&error));
                assert!(policy.restart(&control, &error).is_none());
            }
            let hardware = Control::linux_recording(mode, Some(Backend::ALL[0]), None);
            assert!(policy.restart(&hardware, &overload(mode)).is_none());
            assert!(
                Retry::Input(path)
                    .restart(&control, &overload(mode))
                    .is_none()
            );
            let low = Control::default();
            assert!(policy.restart(&low, &overload(low.mode())).is_none());
        }

        #[test]
        fn stop_exhaustion_or_a_second_failure_ends_rate_recovery() {
            let dir = tempfile::tempdir().unwrap();
            let first = dir.path().join("first");
            let next = dir.path().join("next");
            for (submitted, stop, expected) in [(61, false, 1), (0, true, 1), (0, false, 2)] {
                let control = Control::linux_recording(RecordingMode::Hd60, None, None);
                let mut calls = 0;
                let error = with_retry_policy::<()>(
                    &first,
                    Some(Retry::At30Fps(&next)),
                    2,
                    &control,
                    |_, _, attempt| {
                        calls += 1;
                        attempt.submitted(submitted);
                        Err(overload(attempt.mode()))
                    },
                    |_, _| {
                        if stop {
                            control.stop()
                        }
                    },
                )
                .unwrap_err();
                assert_eq!(calls, expected);
                assert_eq!(
                    software_load(&error).unwrap().0.fps(),
                    if expected == 2 { 30 } else { 60 }
                );
            }
        }
    }

    #[cfg(all(
        target_os = "linux",
        feature = "linux-codecs",
        feature = "linux-pipewire"
    ))]
    #[test]
    fn sixty_fps_retry_preserves_the_session_clock_and_rounds_up_partial_seconds() {
        use crate::RecordingMode;
        use studio_platform::linux_codecs::hardware::Backend;
        let dir = tempfile::tempdir().unwrap();
        let first = dir.path().join("first");
        let next = dir.path().join("replacement");
        for mode in [RecordingMode::Hd60, RecordingMode::FullHd60] {
            for (submitted, remaining) in [(59, 4), (60, 4), (61, 3)] {
                let backend = Some(Backend::ALL[0]);
                let control = Control::linux_recording(mode, backend, Some(Default::default()));
                let saved = with_recovery(
                    &first,
                    Some(&next),
                    5,
                    &control,
                    |path, seconds, attempt| {
                        assert_eq!(attempt.mode(), mode);
                        assert_eq!(attempt.required_backend(), backend);
                        assert_eq!(attempt.frames(), 0);
                        assert!(std::sync::Arc::ptr_eq(
                            attempt.microphone_pin().unwrap(),
                            control.microphone_pin().unwrap()
                        ));
                        crate::record_with_progress(
                            path,
                            std::num::NonZeroU32::MIN,
                            attempt,
                            |session| {
                                assert_eq!(session.mode(), mode);
                                if path == first {
                                    assert_eq!(seconds, 5);
                                    attempt.submitted(submitted);
                                    return Err(stall());
                                }
                                assert_eq!(seconds, remaining);
                                Ok(Some(seconds))
                            },
                        )
                    },
                    |_, seconds| assert_eq!(seconds, remaining),
                )
                .unwrap();
                assert_eq!(saved, Some((next.as_path(), remaining)));
                assert_eq!(control.frames(), submitted);
                assert!(!first.exists() && !next.exists());
            }
        }
    }

    #[test]
    fn retry_resets_timeline_and_preserves_profile_stop_and_mute() {
        let dir = tempfile::tempdir().unwrap();
        let first = dir.path().join("first");
        let next = dir.path().join("next");
        let control = Control::with_profile(RecordingProfile::FullHd30);
        control.set_volume([75, 0]);
        let mut attempts = 0;
        let result = with_recovery(
            &first,
            Some(&next),
            5,
            &control,
            |path, seconds, current| {
                attempts += 1;
                assert_eq!(current.frames(), 0);
                if attempts == 1 {
                    assert_eq!((path, seconds), (first.as_path(), 5));
                    current.submitted(31);
                    current.add_both_missing(300, 100, 100..400);
                    return Err(stall());
                }
                assert_eq!((path, seconds), (next.as_path(), 3));
                assert_eq!(current.profile(), RecordingProfile::FullHd30);
                assert_eq!(current.both_missing_frames(), 0);
                assert_eq!([current.gain(0), current.gain(1)], [0.75, 0.0]);
                control.set_volume([0, 50]);
                assert_eq!([current.gain(0), current.gain(1)], [0.0, 0.5]);
                control.stop();
                assert!(current.stop_requested());
                current.submitted(3);
                Ok(Some(3))
            },
            |error, seconds| {
                assert_eq!(
                    DeliveryStall::from_error(error),
                    Some(DeliveryStall::Playback)
                );
                assert_eq!(seconds, 3);
            },
        )
        .unwrap();
        assert_eq!(result, Some((next.as_path(), 3)));
        assert_eq!(
            (attempts, control.frames(), control.both_missing_frames()),
            (2, 31, 300)
        );
    }

    #[test]
    fn retry_requires_an_explicit_live_stall_and_one_whole_second() {
        let dir = tempfile::tempdir().unwrap();
        let first = dir.path().join("first");
        let next = dir.path().join("next");
        for (frames, retry, stop, error) in [
            (1, false, false, stall()),
            (0, true, false, stall()),
            (31, true, false, stall()),
            (10, true, true, stall()),
            (
                10,
                true,
                false,
                io::Error::from(io::ErrorKind::PermissionDenied),
            ),
            (10, true, false, io::Error::from(io::ErrorKind::StorageFull)),
            (10, true, false, io::Error::from(io::ErrorKind::TimedOut)),
            (10, true, false, io::Error::other("encoder stopped")),
        ] {
            let original = error.to_string();
            let mut cause = Some(error);
            let result = with_recovery::<()>(
                &first,
                retry.then_some(&next),
                2,
                &Control::default(),
                |_, _, c| {
                    c.submitted(frames);
                    if stop {
                        c.stop();
                    }
                    Err(cause.take().unwrap())
                },
                |_, _| panic!("unexpected retry"),
            );
            assert_eq!(result.unwrap_err().to_string(), original);
        }
    }

    #[cfg(any(
        windows,
        all(target_os = "linux", feature = "linux-pipewire"),
        all(target_os = "macos", feature = "macos-capture")
    ))]
    #[test]
    fn cancelled_retry_reuses_the_pin_without_opening_the_device() {
        let root = tempfile::tempdir().unwrap();
        let first = root.path().join("first");
        let retry = root.path().join("retry");
        let control = Control::with_fixed_microphone(crate::RecordingProfile::FullHd30);
        let pin = control.microphone_pin().unwrap();
        let mut attempts = 0;
        let result = with_recovery::<()>(
            &first,
            Some(&retry),
            10,
            &control,
            |path, limit, attempt| {
                attempts += 1;
                assert!(std::sync::Arc::ptr_eq(
                    attempt.microphone_pin().unwrap(),
                    pin
                ));
                assert_eq!(attempt.frames(), 0);
                if path == first {
                    attempt.submitted(31);
                    return Err(stall());
                }
                assert_eq!((path, limit), (retry.as_path(), 8));
                Ok(None)
            },
            |_, seconds| assert_eq!(seconds, 8),
        );
        assert_eq!(result.unwrap_err().kind(), io::ErrorKind::Interrupted);
        assert_eq!(attempts, 2);
        assert!(!pin.is_bound());
        assert!(!retry.exists());
    }

    #[test]
    fn second_stall_cancellation_and_late_stop_never_launch_another_attempt() {
        let dir = tempfile::tempdir().unwrap();
        let first = dir.path().join("first");
        let next = dir.path().join("next");
        for (cancel, stop, expected) in [
            (false, false, io::ErrorKind::TimedOut),
            (true, false, io::ErrorKind::Interrupted),
            (false, true, io::ErrorKind::TimedOut),
        ] {
            let control = Control::default();
            let mut calls = 0;
            let result = with_recovery::<()>(
                &first,
                Some(&next),
                3,
                &control,
                |_, _, c| {
                    calls += 1;
                    if calls == 2 && cancel {
                        return Ok(None);
                    }
                    c.submitted(30);
                    Err(stall())
                },
                |_, left| {
                    assert_eq!(left, 2);
                    if stop {
                        control.stop();
                    }
                },
            );
            assert_eq!(result.unwrap_err().kind(), expected);
            assert_eq!(calls, if stop { 1 } else { 2 });
        }
    }

    #[test]
    fn verify_both_paths_before_start_and_recheck_after_notification() {
        let dir = tempfile::tempdir().unwrap();
        let first = dir.path().join("first");
        let next = dir.path().join("next");
        let child = dir.path().join("child");
        std::fs::create_dir(&child).unwrap();
        for bad in [
            first.clone(),
            child.join("../first"),
            child,
            first.join("inside"),
        ] {
            assert!(
                with_recovery::<()>(
                    &first,
                    Some(&bad),
                    3,
                    &Control::default(),
                    |_, _, _| panic!("opened a device"),
                    |_, _| unreachable!()
                )
                .is_err()
            );
        }
        let error = with_recovery::<()>(
            &first,
            Some(&next),
            3,
            &Control::default(),
            |path, _, c| {
                assert_eq!(path, first);
                c.submitted(12);
                Err(stall())
            },
            |_, _| std::fs::write(&next, b"keep").unwrap(),
        )
        .unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::AlreadyExists);
        assert_eq!(std::fs::read(next).unwrap(), b"keep");
    }
}
