//! A selected input could no longer be verified. This is distinct from a
//! delivery stall, permission denial or a failure to open the system default.
use std::{error::Error, fmt, io};

#[derive(Debug)]
pub enum FixedMicrophoneError {
    Changed,
    Unavailable(io::Error),
}

impl FixedMicrophoneError {
    pub fn hint(&self) -> &'static str {
        match self {
            Self::Changed => "The microphone changed. Check the original input before retrying.",
            Self::Unavailable(_) => {
                "The original microphone is unavailable. Check its connection before retrying."
            }
        }
    }

    /// Follow typed errors through the recorder's publication report.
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

impl fmt::Display for FixedMicrophoneError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Changed => f.write_str(self.hint()),
            Self::Unavailable(error) => error.fmt(f),
        }
    }
}

impl Error for FixedMicrophoneError {
    fn source(&self) -> Option<&(dyn Error + 'static)> {
        match self {
            Self::Changed => None,
            Self::Unavailable(error) => Some(error),
        }
    }
}
