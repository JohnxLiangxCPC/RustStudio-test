//! Only paths explicitly selected for preview.
use std::io;
use studio_core::scene::{MAX_BOUND_PIXELS, ProjectDraft, SourceId, SourceKind};
const MAX_INPUT_BYTES: u64 = 64 << 20;
const INVALID: &str = "expected a readable static PNG or JPEG within decoder limits";

pub(super) fn bind(
    project: &mut ProjectDraft,
    selections: Vec<(SourceId, std::path::PathBuf)>,
) -> io::Result<()> {
    let mut remaining = MAX_INPUT_BYTES;
    for (id, path) in selections {
        let error = |reason: &str| io::Error::other(format!("source[{}]: {reason}", id.0));
        let image = studio_recorder::still::load(
            &path,
            &mut remaining,
            MAX_BOUND_PIXELS - project.images.pixel_count(),
        )
        .map_err(error)?;
        project.bind_image(id, image).map_err(|_| error(INVALID))?;
        if matches!(
            project.sources[id.0].kind,
            SourceKind::Image {
                linear_alpha: true,
                ..
            }
        ) {
            eprintln!(
                "source[{}]: linear alpha applied with per-layer sampling and 8-bit rounding",
                id.0
            );
        }
    }
    Ok(())
}
