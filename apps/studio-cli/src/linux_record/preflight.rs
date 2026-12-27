//! Check a full GOP and both codecs before asking for capture permission.
//! This is a short throughput check. Capture and disk load are not included.
use super::{AacInput, Backend, RecordingMode};
use crate::{Control, software_check};
use std::{io, time::Duration};
use studio_media::avc::AvcStream;

/// None means the user requested a stop before the picker opened.
#[cfg(feature = "linux-pipewire")]
pub(super) fn run(control: &Control) -> io::Result<Option<Duration>> {
    run_mode(control, control.mode(), control.required_backend())
}

pub(super) fn run_mode(
    control: &Control,
    mode: RecordingMode,
    hardware: Option<Backend>,
) -> io::Result<Option<Duration>> {
    if control.stop_requested() {
        return Ok(None);
    }
    // Keep test signals and encoder history out of the recording.
    let slices = control.software_slices();
    let mut codecs = super::open_codecs(mode, hardware, slices, false)?;
    let mut stream = AvcStream::default();
    let mut pcm = AacInput::default();
    let mut blocks = 0;
    let Some(elapsed) = software_check::exercise(
        control,
        mode,
        hardware.map(Backend::factory),
        |index, video, audio| {
            let unit = stream
                .inspect(&codecs.video_with_layout(codecs.layout(), video)?)?
                .ok_or_else(|| io::Error::other("H.264 preflight produced no picture"))?;
            if index == 0 && (!unit.idr || stream.parameters().is_none()) {
                return Err(io::Error::other(
                    "H.264 preflight missing initial IDR or configuration",
                ));
            }
            pcm.push(audio, |block| {
                codecs.audio(block)?;
                blocks += 1;
                Ok(())
            })
        },
    )?
    else {
        return Ok(None);
    };
    pcm.finish(|_| Err(io::Error::other("incomplete AAC block in preflight")))?;
    if blocks != software_check::BLOCKS {
        return Err(io::Error::other("wrong AAC block count in preflight"));
    }
    eprintln!("Linux codecs: {}", codecs.runtime_description());
    codecs.finish()?;
    if let Some(n) = slices.count() {
        eprintln!("OpenH264 preflight: verified {n} slices per picture");
    }
    Ok((!control.stop_requested()).then_some(elapsed))
}

#[test]
#[cfg(feature = "linux-pipewire")]
fn fixed_slices_survive_retries_but_never_select_hardware() {
    use studio_platform::linux_codecs::VideoSlices;
    for slices in [VideoSlices::Two, VideoSlices::Four] {
        let control = Control::linux_software(RecordingMode::Hd60, None, true, slices);
        for attempt in [control.next_attempt(), control.retry_at_30fps().unwrap()] {
            assert_eq!(attempt.software_slices(), slices);
            assert!(!attempt.trace_recording_gaps());
            assert_eq!(attempt.required_backend(), None);
        }
        assert!(
            super::open_codecs(RecordingMode::Hd30, Some(Backend::ALL[0]), slices, false).is_err()
        );
    }
}

#[test]
fn stop_skips_preflight_without_opening_codecs() {
    let control = Control::default();
    control.stop();
    assert_eq!(
        run_mode(&control, RecordingMode::FullHd60, None).unwrap(),
        None
    );
}

#[cfg(feature = "linux-pipewire")]
#[test]
fn retry_keeps_the_backend_but_rechecks_the_new_session() {
    use crate::{RecordingEncoder, RecordingProfile, suggested_profile};
    for backend in super::Backend::ALL {
        let control = Control::require_linux_hardware(RecordingProfile::FullHd30, backend);
        let elapsed = Duration::from_nanos(1_066_666_666);
        software_check::check_budget(&control, elapsed).unwrap();
        let error =
            software_check::check_budget(&control, elapsed + Duration::from_nanos(1)).unwrap_err();
        assert!(error.to_string().contains(backend.factory()));
        assert_eq!(suggested_profile(&error), None);
        assert_eq!(control.encoder(), None);
        control
            .encoder_ready(RecordingEncoder::LinuxHardware {
                factory: backend.factory(),
                preflight: elapsed,
            })
            .unwrap();
        assert_eq!(control.software_preflight(), None);
        let retry = control.next_attempt();
        assert_eq!(retry.profile(), control.profile());
        assert_eq!(retry.required_backend(), Some(backend));
        assert_eq!(retry.encoder(), None);
        assert_eq!(retry.software_preflight(), None);
        control.stop();
        assert_eq!(run(&retry).unwrap(), None);
    }
}

#[cfg(feature = "linux-pipewire")]
#[test]
fn hardware_preview_checks_identity_before_start_and_rearms_on_retry() {
    use crate::{RecordingEncoder, RecordingProfile};
    use std::time::Instant;
    let preflight = Duration::from_millis(180);
    for backend in super::Backend::ALL {
        let profile = RecordingProfile::FullHd30;
        let preview = Control::preview_with_linux_hardware(profile, backend);
        assert_eq!(preview.required_backend(), Some(backend));
        assert!(preview.waiting());
        assert_eq!(preview.encoder(), None);
        assert!(
            preview
                .encoder_ready(RecordingEncoder::OpenH264 { preflight })
                .is_err()
        );
        for other in super::Backend::ALL {
            if other != backend {
                assert!(
                    preview
                        .encoder_ready(RecordingEncoder::LinuxHardware {
                            factory: other.factory(),
                            preflight,
                        })
                        .is_err()
                );
            }
        }
        assert_eq!(preview.encoder(), None);
        let prepared = RecordingEncoder::LinuxHardware {
            factory: backend.factory(),
            preflight,
        };
        assert!(
            Control::preview_for(profile)
                .encoder_ready(prepared)
                .is_err()
        );
        preview.encoder_ready(prepared).unwrap();
        let picture = vec![128; profile.nv12_bytes()];
        let now = Instant::now();
        preview
            .present(
                0,
                (studio_platform::Yuv420Layout::Nv12, &picture),
                now,
                || now + Duration::from_secs(1),
                preview.waiting(),
                || panic!("submitted a preview"),
            )
            .unwrap();
        assert!(!preview.take_preview_timed().unwrap().recording);
        assert_eq!(preview.frames(), 0);
        preview.start();
        let now = Instant::now();
        preview
            .present(
                0,
                (studio_platform::Yuv420Layout::Nv12, &picture),
                now,
                || now + Duration::from_secs(1),
                preview.waiting(),
                || Ok(()),
            )
            .unwrap();
        assert_eq!(preview.frames(), 1);
        let retry = preview.next_attempt();
        assert!(retry.waiting() && retry.preview_enabled());
        assert_eq!(retry.required_backend(), Some(backend));
        assert_eq!(retry.encoder(), None);
        assert!(retry.take_preview().is_none());
        assert_eq!(retry.frames(), 0);
        assert!(
            !Control::require_linux_hardware(profile, backend)
                .next_attempt()
                .waiting()
        );
    }
}
