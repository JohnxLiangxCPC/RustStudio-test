//! Opt-in global recording controls. A listener belongs to a single registration.
#[cfg(target_os = "linux")]
pub use crate::linux::shortcuts::Listener;
#[cfg(target_os = "macos")]
pub use crate::macos::shortcuts::Listener;
#[cfg(windows)]
pub use crate::windows::shortcuts::Listener;

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Event {
    Bound(String),
    Pressed,
    Cancelled,
    Unassigned,
    Closed,
    InUse,
    Unavailable,
}
