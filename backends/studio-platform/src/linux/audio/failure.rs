use super::Endpoint;
use std::{cell::Cell, error::Error, fmt, io};

/// These failures require user action. None is a live delivery timeout.
#[derive(Debug)]
pub enum AudioFailure {
    Connect(pipewire::Error),
    AccessDenied(io::Error),
    ShortSlice(io::Error),
    Service,
    Stream(Endpoint),
    FixedMicrophone,
    MicrophoneServerChanged,
    MicrophoneRemoved,
    MicrophoneRouteChanged,
}

impl From<AudioFailure> for io::Error {
    fn from(failure: AudioFailure) -> Self {
        let kind = match failure {
            AudioFailure::AccessDenied(_) => io::ErrorKind::PermissionDenied,
            AudioFailure::ShortSlice(ref error) => error.kind(),
            AudioFailure::Service => io::ErrorKind::BrokenPipe,
            _ => io::ErrorKind::Other,
        };
        Self::new(kind, failure)
    }
}

pub(super) fn connection_error(error: pipewire::Error) -> io::Error {
    // pw_context_connect sets errno on NULL. Read it immediately, before
    // another native call, only for the binding's null-pointer error.
    if matches!(error, pipewire::Error::CreationFailed) {
        let cause = io::Error::last_os_error();
        if cause.kind() == io::ErrorKind::PermissionDenied {
            return AudioFailure::AccessDenied(cause).into();
        }
    }
    AudioFailure::Connect(error).into()
}

#[derive(Default)]
pub(super) struct CoreFailure(Cell<Option<i32>>);

impl CoreFailure {
    pub fn observe(&self, result: i32) {
        // Keep a specific denial even if a disconnect follows in this dispatch.
        if self.0.get().is_none() || denial(result).is_some() {
            self.0.set(Some(result));
        }
    }

    pub fn check(&self, iteration: i32) -> io::Result<()> {
        if let Some(cause) = self.0.get().and_then(denial).or_else(|| denial(iteration)) {
            return Err(AudioFailure::AccessDenied(cause).into());
        }
        if self.0.get().is_some() {
            return Err(AudioFailure::Service.into());
        }
        if iteration < 0 {
            let cause = io::Error::from_raw_os_error(iteration.saturating_neg());
            if cause.kind() != io::ErrorKind::Interrupted {
                return Err(cause);
            }
        }
        Ok(())
    }
}

fn denial(result: i32) -> Option<io::Error> {
    if result >= 0 {
        return None;
    }
    let cause = io::Error::from_raw_os_error(result.checked_neg()?);
    (cause.kind() == io::ErrorKind::PermissionDenied).then_some(cause)
}

impl AudioFailure {
    pub fn is_microphone_pin_failure(&self) -> bool {
        matches!(
            self,
            Self::FixedMicrophone
                | Self::MicrophoneServerChanged
                | Self::MicrophoneRemoved
                | Self::MicrophoneRouteChanged
        )
    }

    pub fn hint(&self) -> &'static str {
        match self {
            Self::AccessDenied(_) => {
                "Check audio capture permissions for this app before retrying."
            }
            Self::ShortSlice(_) => {
                "Turn off Short audio time slice in Lite or retry without --short-audio-slice."
            }
            Self::Connect(_) | Self::Service => {
                "Check that PipeWire is running and the app has access."
            }
            Self::Stream(_) => "Check the device and PipeWire service before retrying.",
            Self::FixedMicrophone => {
                "Check the original microphone source, its routing and the app's audio permissions."
            }
            Self::MicrophoneServerChanged => {
                "The PipeWire service changed. Select the microphone again."
            }
            Self::MicrophoneRemoved => {
                "The original microphone is no longer available. Check the default input before selecting a new microphone."
            }
            Self::MicrophoneRouteChanged => {
                "The microphone route changed. Route both channels to the original microphone or select a new input."
            }
        }
    }

    /// Publication reports wrap the io::Error. Its source may skip the inner value.
    pub fn from_error(error: &io::Error) -> Option<&Self> {
        let mut cause: &(dyn Error + 'static) = error;
        loop {
            if let Some(failure) = cause.downcast_ref::<Self>().or_else(|| {
                cause
                    .downcast_ref::<io::Error>()?
                    .get_ref()?
                    .downcast_ref::<Self>()
            }) {
                return Some(failure);
            }
            cause = cause.source()?;
        }
    }
}

impl fmt::Display for AudioFailure {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Connect(error) => write!(f, "Could not connect to PipeWire audio ({error}). ")?,
            Self::AccessDenied(_) => f.write_str("PipeWire audio access denied. ")?,
            Self::ShortSlice(error) => write!(f, "Cannot set audio worker slice ({error}). ")?,
            Self::Service => f.write_str("PipeWire audio connection failed. ")?,
            Self::Stream(endpoint) => {
                write!(f, "{endpoint:?}: PipeWire audio stream disconnected. ")?
            }
            Self::FixedMicrophone
            | Self::MicrophoneServerChanged
            | Self::MicrophoneRemoved
            | Self::MicrophoneRouteChanged => {
                f.write_str("Cannot verify the original PipeWire microphone. ")?
            }
        }
        f.write_str(self.hint())
    }
}

impl Error for AudioFailure {
    fn source(&self) -> Option<&(dyn Error + 'static)> {
        match self {
            Self::Connect(error) => Some(error),
            Self::AccessDenied(error) | Self::ShortSlice(error) => Some(error),
            _ => None,
        }
    }
}

#[test]
fn startup_keeps_the_native_cause_and_service_hint() {
    let error = io::Error::other(AudioFailure::Connect(pipewire::Error::CreationFailed));
    let failure = AudioFailure::from_error(&error).unwrap();
    assert!(failure.hint().contains("PipeWire is running"));
    assert_eq!(failure.source().unwrap().to_string(), "Creation failed");
    assert!(
        error
            .to_string()
            .contains("Could not connect to PipeWire audio (Creation failed)")
    );
    assert!(crate::DeliveryStall::from_error(&error).is_none());
}

#[test]
fn explicit_denial_survives_disconnect_without_identifying_a_device() {
    for errno in [rustix::io::Errno::ACCESS, rustix::io::Errno::PERM] {
        let code = errno.raw_os_error();
        for events in [&[-32, -code][..], &[-code, -32], &[]] {
            let failure = CoreFailure::default();
            for &event in events {
                failure.observe(event);
            }
            let error = failure
                .check(if events.is_empty() { -code } else { -32 })
                .unwrap_err();
            assert_eq!(error.kind(), io::ErrorKind::PermissionDenied);
            let Some(AudioFailure::AccessDenied(cause)) = AudioFailure::from_error(&error) else {
                panic!("lost PipeWire denial");
            };
            assert_eq!(cause.raw_os_error(), Some(code));
            assert!(crate::DeliveryStall::from_error(&error).is_none());
        }
    }
}

#[test]
fn unverified_pin_suggests_checking_access_without_claiming_denial() {
    let failure = AudioFailure::FixedMicrophone;
    assert!(failure.is_microphone_pin_failure());
    assert!(failure.hint().contains("routing"));
    assert!(failure.hint().contains("audio permissions"));
    assert!(!failure.to_string().contains("access denied"));
    assert!(crate::DeliveryStall::from_error(&io::Error::other(failure)).is_none());
}

#[test]
fn other_core_errors_do_not_imply_denial() {
    for result in [0, 1, 13, -32, i32::MIN] {
        let failure = CoreFailure::default();
        failure.observe(result);
        let error = failure.check(0).unwrap_err();
        assert!(matches!(
            AudioFailure::from_error(&error),
            Some(AudioFailure::Service)
        ));
    }
    let failure = CoreFailure::default();
    failure
        .check(-rustix::io::Errno::INTR.raw_os_error())
        .unwrap();
    assert!(failure.check(i32::MIN).is_err());
}
