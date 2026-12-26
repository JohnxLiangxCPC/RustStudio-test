//! Runtime-only decoded images. Never interpret a collection hint as a path.
use super::{Canvas, ProjectDraft, ReferenceFrame, SourceId, SourceKind};
use std::{collections::HashMap, fmt, sync::Arc};

pub const MAX_BOUND_PIXELS: usize = 16 * 1024 * 1024;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum BindingError {
    NotImage(SourceId),
    InvalidBuffer,
    PixelLimit,
}

/// Validated straight RGBA8 storage shared by placements and plan snapshots.
#[derive(Clone, PartialEq, Eq)]
pub struct StaticImage(pub(super) Arc<ReferenceFrame>);

impl fmt::Debug for StaticImage {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("StaticImage")
            .field("size", &self.size())
            .finish_non_exhaustive()
    }
}

impl StaticImage {
    pub fn new(size: Canvas, pixels: Vec<[u8; 4]>) -> Result<Self, BindingError> {
        let count = u64::from(size.width.get()) * u64::from(size.height.get());
        if count > MAX_BOUND_PIXELS as u64 {
            return Err(BindingError::PixelLimit);
        }
        if pixels.len() != count as usize {
            return Err(BindingError::InvalidBuffer);
        }
        Ok(Self(Arc::new(ReferenceFrame {
            canvas: size,
            pixels,
        })))
    }

    pub fn size(&self) -> Canvas {
        self.0.canvas
    }
    pub fn pixels(&self) -> &[[u8; 4]] {
        &self.0.pixels
    }
}

#[derive(Debug, Default, PartialEq, Eq, Clone)]
pub struct ImageBindings {
    images: HashMap<SourceId, StaticImage>,
    pixels: usize,
}

impl ImageBindings {
    pub fn get(&self, id: SourceId) -> Option<&StaticImage> {
        self.images.get(&id)
    }
    pub fn pixel_count(&self) -> usize {
        self.pixels
    }
}

impl ProjectDraft {
    /// Replace the shared source atomically after checking type and total size.
    pub fn bind_image(&mut self, id: SourceId, image: StaticImage) -> Result<(), BindingError> {
        if !matches!(
            self.sources.get(id.0).map(|s| &s.kind),
            Some(SourceKind::Image { .. })
        ) {
            return Err(BindingError::NotImage(id));
        }
        let old = self.images.get(id).map_or(0, |v| v.pixels().len());
        let total = self.images.pixels - old + image.pixels().len();
        if total > MAX_BOUND_PIXELS {
            return Err(BindingError::PixelLimit);
        }
        self.images.images.insert(id, image);
        self.images.pixels = total;
        Ok(())
    }

    pub fn unbind_image(&mut self, id: SourceId) -> Option<StaticImage> {
        let image = self.images.images.remove(&id)?;
        self.images.pixels -= image.pixels().len();
        Some(image)
    }
}
