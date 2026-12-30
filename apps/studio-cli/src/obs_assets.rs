//! Local candidate names are private. Only --list-images opts into this output.
use std::{
    collections::HashMap,
    io::{self, Write},
    path::Path,
};
use studio_core::scene::{ImageHint, SourceKind};
use studio_import_obs::{ImageCatalog, ImportDraft};

use studio_recorder::still::local_path;

pub fn scan(root: &Path) -> io::Result<ImageCatalog> {
    if !local_path(root) {
        return Err(io::Error::other("select a local asset directory"));
    }
    ImageCatalog::scan(root).map_err(|e| io::Error::new(e.kind(), format!("asset directory: {e}")))
}

pub fn list(mut out: impl Write, draft: &ImportDraft, catalog: &ImageCatalog) -> io::Result<()> {
    // Reused basenames must not multiply a large directory listing by the
    // number of sources. Only directory entries provide displayed paths.
    let mut listed = HashMap::new();
    for (index, source) in draft.project.sources.iter().enumerate() {
        let SourceKind::Image { hint, .. } = &source.kind else {
            continue;
        };
        let candidates = catalog.candidates(hint);
        write!(out, "source[{index}] candidates={}", candidates.len())?;
        if let ImageHint::FileName { name, .. } = hint
            && !candidates.is_empty()
        {
            let first = listed.entry(name.to_ascii_lowercase()).or_insert(index);
            if *first != index {
                writeln!(out, " same_candidates_as=source[{first}]")?;
                continue;
            }
        }
        writeln!(out)?;
        for path in candidates {
            // Debug escaping prevents a directory name from forging new lines.
            writeln!(out, "  {path:?}")?;
        }
    }
    Ok(())
}
