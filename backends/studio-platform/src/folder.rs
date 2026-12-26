#[cfg(target_os = "linux")]
use crate::linux::folder::{choose, reveal};
#[cfg(target_os = "macos")]
use crate::macos::folder::{choose, reveal};
#[cfg(windows)]
use crate::windows::folder::{choose, reveal};
use std::{
    io,
    path::{Path, PathBuf},
};

/// Show the system directory chooser on a dedicated caller-provided worker.
/// On macOS, keep the main AppKit event loop running until completion.
/// Cancellation leaves the current path untouched. No directory is created.
pub fn pick_folder(initial: &Path) -> io::Result<Option<PathBuf>> {
    let initial = (initial.is_absolute() && initial.is_dir()).then_some(initial);
    let Some(path) = choose(initial)? else {
        return Ok(None);
    };
    if !path.is_absolute() || !path.is_dir() {
        return Err(io::Error::new(
            io::ErrorKind::NotADirectory,
            "Select an existing folder.",
        ));
    }
    Ok(Some(path))
}

/// Ask the system file manager to show a published MP4 without playing it.
/// Call on a worker. The caller supplies the directory and last confirmed
/// number from the same recording, never an editable path or a partial name.
pub fn reveal_segment(directory: &Path, segment: std::num::NonZeroU32) -> io::Result<()> {
    let directory = std::path::absolute(directory)?;
    let path = directory.join(format!("{segment:05}.mp4"));
    if !directory.symlink_metadata()?.is_dir() || !path.symlink_metadata()?.is_file() {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "Expected a saved MP4.",
        ));
    }
    reveal(&path)
}
