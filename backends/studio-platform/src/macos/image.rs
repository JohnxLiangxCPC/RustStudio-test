//! Request a single frame without installing an output stream or mapping pixels.
use super::{Source, probe::Probe};
use block2::RcBlock;
use objc2_core_graphics::CGImage;
use objc2_foundation::NSError;
use objc2_screen_capture_kit::{SCContentFilter, SCScreenshotManager, SCStreamConfiguration};
use std::{io, sync::Arc, time::Instant};

pub(super) fn capture(filter: &SCContentFilter, source: Source, cursor: bool, probe: Arc<Probe>) {
    let complete = RcBlock::new(move |image: *mut CGImage, error: *mut NSError| {
        // SAFETY: ScreenCaptureKit lends the nullable objects for this callback
        // only. No ownership transfer, pixel access or native pointers retained.
        let size = unsafe {
            if let Some(error) = error.as_ref() {
                Err(io::Error::other(format!(
                    "ScreenCaptureKit could not capture an image (code {}). Check the selected source and retry.",
                    error.code()
                )))
            } else if let Some(image) = image.as_ref() {
                Ok((CGImage::width(Some(image)), CGImage::height(Some(image))))
            } else {
                Err(io::Error::other("ScreenCaptureKit returned no image."))
            }
        };
        probe.image(Instant::now(), size);
    });
    // SAFETY: Called with the granted filter on macOS 14+. The asynchronous
    // API copies the completion block, which owns only thread-safe Rust state.
    unsafe {
        let config = SCStreamConfiguration::new();
        config.setWidth(source.width as usize);
        config.setHeight(source.height as usize);
        config.setShowsCursor(cursor);
        config.setCapturesAudio(false);
        SCScreenshotManager::captureImageWithFilter_configuration_completionHandler(
            filter,
            &config,
            Some(&complete),
        );
    }
}
