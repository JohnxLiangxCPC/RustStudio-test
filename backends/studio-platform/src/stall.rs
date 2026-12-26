//! A live input ceased delivering samples after successful startup.
//! Permission failures, picker cancellation and explicit stream stops are
//! deliberately distinct from this condition.
use std::{fmt, io};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum DeliveryStall {
    Screen,
    Playback,
    Microphone,
}

impl fmt::Display for DeliveryStall {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(match self {
            Self::Screen => "Screen capture stopped delivering frames or idle notifications.",
            Self::Playback => {
                "System audio delivery timed out. Check the selected source and audio access."
            }
            Self::Microphone => {
                "Microphone input timed out. Check the device and microphone access."
            }
        })
    }
}

impl std::error::Error for DeliveryStall {}

#[derive(Debug)]
struct PipeWireStall(DeliveryStall);

impl fmt::Display for PipeWireStall {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(match self.0 {
            DeliveryStall::Screen => "PipeWire video stalled for one second",
            DeliveryStall::Playback => "PipeWire system stopped delivering audio",
            DeliveryStall::Microphone => "PipeWire microphone stopped delivering audio",
        })
    }
}

impl std::error::Error for PipeWireStall {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        Some(&self.0)
    }
}

impl DeliveryStall {
    pub fn pipewire(self) -> io::Error {
        io::Error::new(io::ErrorKind::TimedOut, PipeWireStall(self))
    }

    /// Follow error sources through the recorder's publication report.
    /// A generic timeout or a matching error message is insufficient.
    pub fn from_error(error: &io::Error) -> Option<Self> {
        let mut current: &(dyn std::error::Error + 'static) = error;
        loop {
            if let Some(&stall) = current.downcast_ref::<Self>() {
                return Some(stall);
            }
            if let Some(inner) = current.downcast_ref::<io::Error>()
                && let Some(stall) = inner.get_ref().and_then(|e| e.downcast_ref::<Self>())
            {
                return Some(*stall);
            }
            current = current.source()?;
        }
    }
}

#[test]
fn pipewire_timeout_preserves_input_identity_without_parsing_text() {
    for source in [
        DeliveryStall::Screen,
        DeliveryStall::Playback,
        DeliveryStall::Microphone,
    ] {
        let error = source.pipewire();
        assert_eq!(error.kind(), io::ErrorKind::TimedOut);
        assert_eq!(DeliveryStall::from_error(&error), Some(source));
        let generic = io::Error::new(error.kind(), error.to_string());
        assert_eq!(DeliveryStall::from_error(&generic), None);
    }
}

/// All cleanup calls have already run. Keep the first error and include
/// secondary diagnostics. A stall must not authorize recovery if a native
/// resource failed to close or access has since been revoked.
pub fn after_capture_cleanup<T, const N: usize>(
    mut result: io::Result<T>,
    cleanup: [io::Result<()>; N],
) -> io::Result<T> {
    for status in cleanup {
        if let Err(error) = status {
            result = Err(match result {
                Ok(_) => error,
                Err(primary) => io::Error::new(
                    primary.kind(),
                    format!("{primary}\nCapture cleanup failed: {error}"),
                ),
            });
        }
    }
    result
}

#[test]
fn teardown_failure_vetoes_stall_recovery_and_preserves_all_diagnostics() {
    let capture = || {
        Err::<(), _>(io::Error::new(
            io::ErrorKind::TimedOut,
            DeliveryStall::Screen,
        ))
    };
    let clean = after_capture_cleanup(capture(), [Ok(()), Ok(())]).unwrap_err();
    assert_eq!(
        DeliveryStall::from_error(&clean),
        Some(DeliveryStall::Screen)
    );
    let audio = after_capture_cleanup(
        Ok(()),
        [
            Err(io::Error::other("microphone stop")),
            Err(io::Error::other("system stop")),
        ],
    );
    let result = after_capture_cleanup(
        capture(),
        [audio, Err(io::Error::other("frame pool close"))],
    )
    .unwrap_err();
    assert_eq!(DeliveryStall::from_error(&result), None);
    for part in [
        "Screen capture",
        "microphone stop",
        "system stop",
        "frame pool close",
    ] {
        assert!(result.to_string().contains(part));
    }
    assert!(after_capture_cleanup(Ok(()), [Err(io::Error::other("stop"))]).is_err());
}
