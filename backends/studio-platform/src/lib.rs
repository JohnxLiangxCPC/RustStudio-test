//! Applications select their capture source here.

mod encode_timing;
pub use encode_timing::EncodeTiming;

#[cfg(any(
    windows,
    all(target_os = "macos", feature = "macos-folder"),
    all(target_os = "linux", feature = "linux-folder")
))]
mod folder;
#[cfg(any(
    windows,
    all(target_os = "macos", feature = "macos-folder"),
    all(target_os = "linux", feature = "linux-folder")
))]
pub use folder::{pick_folder, reveal_segment};
#[cfg(any(target_os = "macos", test))]
pub mod macos;
mod microphone;
pub mod mock;
pub use microphone::FixedMicrophoneError;
mod stall;
pub use stall::{DeliveryStall, after_capture_cleanup};
#[cfg(any(
    windows,
    all(target_os = "macos", feature = "macos-shortcuts"),
    all(target_os = "linux", feature = "linux-shortcuts")
))]
pub mod shortcuts;
#[cfg(windows)]
pub mod windows;

#[cfg(any(
    windows,
    test,
    all(target_os = "linux", feature = "linux-pipewire"),
    all(target_os = "macos", feature = "macos-capture")
))]
mod nv12;

#[cfg(all(target_os = "linux", feature = "linux-portal"))]
pub mod linux;

/// Plane order for tightly packed limited-range Rec.709 pictures.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum Yuv420Layout {
    #[default]
    Nv12,
    I420,
}

#[cfg(all(target_os = "linux", feature = "linux-codecs"))]
pub mod linux_codecs;

#[cfg(all(
    target_os = "linux",
    any(feature = "linux-pipewire", feature = "linux-codecs")
))]
mod schedstat;
