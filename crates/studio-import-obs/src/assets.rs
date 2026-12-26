//! Offline filename matching in an explicitly selected directory. Collection
//! settings are lookup keys only and never participate in filesystem traversal.
use std::{
    collections::HashMap,
    fs, io,
    path::{Path, PathBuf},
};
use studio_core::scene::ImageHint;

const MAX_ENTRIES: usize = 10_000;
const MAX_DEPTH: usize = 32;

fn linked(metadata: &fs::Metadata) -> bool {
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        // Includes junctions and cloud placeholders as well as symlinks.
        metadata.file_attributes() & 0x0400 != 0
    }
    #[cfg(not(windows))]
    metadata.is_symlink()
}

/// One sorted candidate list per basename, shared across all draft sources.
pub struct ImageCatalog {
    files: HashMap<String, Vec<PathBuf>>,
}

impl ImageCatalog {
    /// Inspect directory entries without opening their contents. Fail the
    /// whole scan on a limit or I/O error to avoid false unique matches.
    pub fn scan(root: &Path) -> io::Result<Self> {
        let metadata = root.symlink_metadata()?;
        if !metadata.is_dir() || linked(&metadata) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "expected a local directory, not a file or link",
            ));
        }
        let mut pending = vec![(PathBuf::new(), 0)];
        let mut files = HashMap::<String, Vec<PathBuf>>::new();
        let mut entries = 0;
        while let Some((relative, depth)) = pending.pop() {
            for entry in fs::read_dir(root.join(&relative))? {
                let entry = entry?;
                entries += 1;
                if entries > MAX_ENTRIES {
                    return Err(io::Error::other("asset directory exceeds 10000 entries"));
                }
                let meta = entry.metadata()?;
                if linked(&meta) {
                    continue;
                }
                let name = entry.file_name();
                if meta.is_dir() {
                    if depth >= MAX_DEPTH {
                        return Err(io::Error::other("asset directory exceeds 32 levels"));
                    }
                    pending.push((relative.join(name), depth + 1));
                } else if meta.is_file()
                    && let Some(name) = name.to_str()
                    && let ImageHint::FileName { name: base, .. } =
                        crate::settings::image_hint(name)
                    && base == name
                {
                    files
                        .entry(base.to_ascii_lowercase())
                        .or_default()
                        .push(relative.join(name));
                }
            }
        }
        for paths in files.values_mut() {
            paths.sort_unstable();
        }
        Ok(Self { files })
    }

    /// Relative paths only. Even a single candidate is unverified and inert.
    pub fn candidates(&self, hint: &ImageHint) -> &[PathBuf] {
        let ImageHint::FileName { name, .. } = hint else {
            return &[];
        };
        self.files
            .get(&name.to_ascii_lowercase())
            .map_or(&[], Vec::as_slice)
    }
}
