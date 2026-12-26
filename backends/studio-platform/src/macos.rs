//! Screen recording diagnostics. The picker grants access to a specific
//! selection independently of the process-wide Core Graphics permission.
use std::io;

#[cfg(all(target_os = "macos", feature = "macos-folder"))]
pub(crate) mod folder;
#[cfg(any(test, all(target_os = "macos", feature = "macos-shortcuts")))]
pub(crate) mod shortcuts;

/// Only the dedicated access command may request general capture permission.
#[cfg(target_os = "macos")]
pub fn check_screen_access(request: bool) -> io::Result<()> {
    use objc2_core_graphics::{CGPreflightScreenCaptureAccess, CGRequestScreenCaptureAccess};

    check_access(
        request,
        || CGPreflightScreenCaptureAccess(),
        || CGRequestScreenCaptureAccess(),
    )
}

fn check_access(
    request: bool,
    granted: impl Fn() -> bool,
    prompt: impl FnOnce() -> bool,
) -> io::Result<()> {
    if granted() {
        return Ok(());
    }
    if request && prompt() && granted() {
        return Ok(());
    }
    Err(io::Error::new(
        io::ErrorKind::PermissionDenied,
        if request {
            "Screen recording access is unavailable. Check System Settings > Privacy & Security > Screen Recording, then reopen the app and retry."
        } else {
            "General screen recording access is unavailable. Use probe-macos-access --request to request it."
        },
    ))
}

#[test]
fn access_check_never_prompts_without_explicit_need() {
    let forbidden = || panic!("unexpected request");
    let denied = check_access(false, || false, forbidden).unwrap_err();
    assert_eq!(denied.kind(), io::ErrorKind::PermissionDenied);
    assert!(denied.to_string().contains("--request"));
    check_access(false, || true, forbidden).unwrap();
    check_access(true, || true, forbidden).unwrap();
}

#[test]
fn requesting_access_requires_a_confirmed_grant() {
    use std::cell::Cell;
    let granted = Cell::new(false);
    for accepted in [false, true] {
        let error = check_access(true, || false, || accepted).unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::PermissionDenied);
        assert!(error.to_string().contains("System Settings"));
    }
    check_access(
        true,
        || granted.get(),
        || {
            granted.set(true);
            true
        },
    )
    .unwrap();
}

#[cfg(all(target_os = "macos", feature = "macos-capture"))]
mod image;
#[cfg(all(target_os = "macos", feature = "macos-capture"))]
mod picker;
#[cfg(any(test, feature = "macos-capture"))]
mod probe;
#[cfg(any(test, feature = "macos-capture"))]
mod selection;
#[cfg(all(target_os = "macos", feature = "macos-capture"))]
pub use picker::{first_frame, pick_source};
#[cfg(any(test, feature = "macos-capture"))]
pub use selection::{Source, SourceKind};
#[cfg(all(target_os = "macos", feature = "macos-capture"))]
mod sample;
#[cfg(any(test, feature = "macos-capture"))]
mod session;
#[cfg(all(target_os = "macos", feature = "macos-capture"))]
mod stream;
#[cfg(all(target_os = "macos", feature = "macos-capture"))]
pub use session::CaptureAction;
#[cfg(all(target_os = "macos", feature = "macos-capture"))]
pub use stream::{
    DualReport, HostSample, capture_host_av, capture_host_av_with_microphone, host_position_now,
    probe_dual_audio, probe_dual_audio_with_pcm, probe_host_av, probe_nv12, probe_stream,
    probe_system_audio,
};
#[cfg(any(test, feature = "macos-capture"))]
pub mod audio;
#[cfg(any(test, feature = "macos-capture"))]
mod microphone_access;
#[cfg(all(target_os = "macos", feature = "macos-capture"))]
mod pcm;
#[cfg(any(test, feature = "macos-capture"))]
pub mod timeline;
#[cfg(all(target_os = "macos", feature = "macos-capture"))]
pub use microphone_access::native::check_microphone_access;
#[cfg(all(target_os = "macos", feature = "macos-capture"))]
mod input_queue;
#[cfg(any(test, feature = "macos-capture"))]
mod microphone;
#[cfg(any(test, all(target_os = "macos", feature = "macos-capture")))]
mod microphone_pin;
#[cfg(all(target_os = "macos", feature = "macos-capture"))]
pub use input_queue::probe_microphone;
#[cfg(all(target_os = "macos", feature = "macos-capture"))]
pub use microphone::MicrophoneReport;
#[cfg(all(target_os = "macos", feature = "macos-capture"))]
pub use microphone_pin::MicrophonePin;
#[cfg(any(test, feature = "macos-capture"))]
mod alignment;
#[cfg(any(test, feature = "macos-capture"))]
pub use alignment::InputAlignment;
#[cfg(any(test, feature = "macos-capture"))]
mod handoff;
#[cfg(all(target_os = "macos", feature = "macos-capture"))]
pub use handoff::InputKind;
#[cfg(any(test, feature = "macos-codecs"))]
pub mod aac;
#[cfg(any(test, feature = "macos-codecs"))]
pub mod h264;

#[cfg(any(test, feature = "macos-capture"))]
mod pixels;
#[cfg(all(target_os = "macos", feature = "macos-capture"))]
pub use pixels::ConversionReport;

#[cfg(all(target_os = "macos", feature = "macos-codecs"))]
pub fn available_space(directory: &std::path::Path) -> io::Result<u64> {
    let stats = rustix::fs::statvfs(directory)?;
    Ok(stats.f_bavail.saturating_mul(stats.f_frsize))
}
