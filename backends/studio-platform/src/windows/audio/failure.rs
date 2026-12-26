//! Identify the failed endpoint without consulting the default device again.
//! Release the original stream before the user chooses whether to retry.
use super::Endpoint;
use std::{fmt, io};
use windows::{
    Win32::{
        Foundation::{E_ACCESSDENIED, ERROR_NOT_FOUND},
        Media::Audio::{
            AUDCLNT_E_DEVICE_INVALIDATED, AUDCLNT_E_RESOURCES_INVALIDATED,
            AUDCLNT_E_SERVICE_NOT_RUNNING,
        },
    },
    core::HRESULT,
};

#[derive(Debug)]
struct Failure {
    endpoint: Endpoint,
    operation: &'static str,
    hint: &'static str,
    cause: io::Error,
}

impl fmt::Display for Failure {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let name = match self.endpoint {
            Endpoint::System => "system audio",
            Endpoint::Microphone => "microphone audio",
        };
        write!(
            f,
            "WASAPI failed while {} {name}. {}{}",
            self.operation, self.hint, self.cause
        )
    }
}

impl std::error::Error for Failure {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        Some(&self.cause)
    }
}

pub(super) fn context(endpoint: Endpoint, operation: &'static str, cause: io::Error) -> io::Error {
    capture(endpoint, operation, false, cause)
}

pub(super) fn capture(
    endpoint: Endpoint,
    operation: &'static str,
    fixed: bool,
    cause: io::Error,
) -> io::Error {
    let code = cause
        .get_ref()
        .and_then(|err| err.downcast_ref::<windows::core::Error>())
        .map(|err| err.code());
    let (kind, hint) = match code {
        Some(E_ACCESSDENIED) => (
            io::ErrorKind::PermissionDenied,
            match endpoint {
                Endpoint::System => "Check access to system audio capture. ",
                Endpoint::Microphone => {
                    "Check Windows microphone privacy settings for desktop apps. "
                }
            },
        ),
        Some(AUDCLNT_E_SERVICE_NOT_RUNNING) => (
            io::ErrorKind::NotConnected,
            "Check the Windows Audio service before retrying. ",
        ),
        Some(AUDCLNT_E_DEVICE_INVALIDATED | AUDCLNT_E_RESOURCES_INVALIDATED) => {
            (io::ErrorKind::NotConnected, device_hint(endpoint))
        }
        Some(code) if code == HRESULT::from_win32(ERROR_NOT_FOUND.0) => {
            (io::ErrorKind::NotFound, device_hint(endpoint))
        }
        _ => (cause.kind(), ""),
    };
    let error = io::Error::new(
        kind,
        Failure {
            endpoint,
            operation,
            hint,
            cause,
        },
    );
    // Service loss, resource invalidation and access denial do not establish
    // that selecting another input would help. Never tag a stop failure.
    if fixed
        && matches!(endpoint, Endpoint::Microphone)
        && (code == Some(AUDCLNT_E_DEVICE_INVALIDATED)
            || code == Some(HRESULT::from_win32(ERROR_NOT_FOUND.0)))
    {
        return io::Error::new(kind, crate::FixedMicrophoneError::Unavailable(error));
    }
    error
}

fn device_hint(endpoint: Endpoint) -> &'static str {
    match endpoint {
        Endpoint::System => "Check the default playback device before retrying. ",
        Endpoint::Microphone => "Check the selected microphone before retrying. ",
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_missing_or_invalidated_bound_microphones_offer_manual_replacement() {
        use crate::FixedMicrophoneError;
        for (code, expected) in [
            (AUDCLNT_E_DEVICE_INVALIDATED, true),
            (HRESULT::from_win32(ERROR_NOT_FOUND.0), true),
            (AUDCLNT_E_RESOURCES_INVALIDATED, false),
            (AUDCLNT_E_SERVICE_NOT_RUNNING, false),
            (E_ACCESSDENIED, false),
        ] {
            for (endpoint, fixed, allowed) in [
                (Endpoint::System, false, false),
                (Endpoint::Microphone, false, false),
                (Endpoint::Microphone, true, expected),
            ] {
                let cause = || io::Error::other(windows::core::Error::from_hresult(code));
                let error = capture(endpoint, "reading", fixed, cause());
                assert_eq!(FixedMicrophoneError::from_error(&error).is_some(), allowed);
                assert!(error.to_string().contains(&code.to_string()));
                assert!(crate::DeliveryStall::from_error(&error).is_none());
                assert!(
                    FixedMicrophoneError::from_error(&context(endpoint, "stopping", cause()))
                        .is_none()
                );
            }
        }
    }

    #[test]
    fn native_errors_preserve_codes_and_never_suggest_another_input() {
        for (endpoint, device, access) in [
            (
                Endpoint::System,
                "default playback device",
                "system audio capture",
            ),
            (
                Endpoint::Microphone,
                "selected microphone",
                "microphone privacy settings",
            ),
        ] {
            for (code, kind, hint) in [
                (
                    AUDCLNT_E_DEVICE_INVALIDATED,
                    io::ErrorKind::NotConnected,
                    device,
                ),
                (
                    AUDCLNT_E_RESOURCES_INVALIDATED,
                    io::ErrorKind::NotConnected,
                    device,
                ),
                (
                    HRESULT::from_win32(ERROR_NOT_FOUND.0),
                    io::ErrorKind::NotFound,
                    device,
                ),
                (
                    AUDCLNT_E_SERVICE_NOT_RUNNING,
                    io::ErrorKind::NotConnected,
                    "Windows Audio service",
                ),
                (E_ACCESSDENIED, io::ErrorKind::PermissionDenied, access),
            ] {
                for operation in ["opening", "reading"] {
                    let err = context(
                        endpoint,
                        operation,
                        io::Error::other(windows::core::Error::from_hresult(code)),
                    );
                    assert_eq!(err.kind(), kind);
                    assert!(err.to_string().contains(hint));
                    assert!(err.to_string().contains(operation));
                    assert!(err.to_string().contains(&code.to_string()));
                    assert_eq!(crate::DeliveryStall::from_error(&err), None);
                    let original = err
                        .get_ref()
                        .unwrap()
                        .downcast_ref::<Failure>()
                        .unwrap()
                        .cause
                        .get_ref()
                        .unwrap()
                        .downcast_ref::<windows::core::Error>()
                        .unwrap();
                    assert_eq!(original.code(), code);
                }
            }
        }
    }

    #[test]
    fn buffer_errors_keep_the_endpoint_without_guessing_from_message_text() {
        let error = context(
            Endpoint::Microphone,
            "reading",
            io::Error::new(io::ErrorKind::InvalidData, "Invalid timestamp (0x88890004)"),
        );
        assert_eq!(error.kind(), io::ErrorKind::InvalidData);
        assert_eq!(
            error.to_string(),
            "WASAPI failed while reading microphone audio. Invalid timestamp (0x88890004)"
        );
    }
}
