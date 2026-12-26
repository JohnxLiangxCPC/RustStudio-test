//! Local geometry for previews and output. A quad maps the visible region of
//! the original source to the same four corners on the parent canvas.
use super::{
    Alignment, Bounds, BoundsMode, Canvas, LayerLayout, ProjectDraft, SceneItem, SourceKind,
    Transform,
};

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct LayerQuad {
    /// In source order (top left, top right, bottom right, bottom left).
    /// Flips reverse the winding on the canvas, not in the source texture.
    pub corners: [[f32; 2]; 4],
    /// Normalized min and max texture coordinates after both crop operations.
    pub uv: [[f32; 2]; 2],
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum GeometryError {
    EmptyCrop,
    Degenerate,
    InvalidBounds,
    NonFinite,
}

fn offset(alignment: Alignment, distance: f64) -> f64 {
    // Layout anchors are integer pixel offsets, even for fractional extents.
    match alignment {
        Alignment::Start => 0.0,
        Alignment::Center => (distance * 0.5).trunc(),
        Alignment::End => distance.trunc(),
    }
}

fn axis_size(size: u32, before: u32, after: u32) -> Result<f64, GeometryError> {
    size.checked_sub(before)
        .and_then(|n| n.checked_sub(after))
        .filter(|&n| n != 0)
        .map(f64::from)
        .ok_or(GeometryError::EmptyCrop)
}

struct Axis {
    start: f64,
    end: f64,
    /// Source pixels excluded at each end, in original texture order.
    trim: [f64; 2],
}

fn place_axis(
    bounds: Option<Bounds>,
    axis: usize,
    anchor: Alignment,
    pixels: f64,
    scale: f32,
) -> Result<Axis, GeometryError> {
    // Preserve the renderer's single-precision edge decisions. Computing
    // a ratio in f64 and rounding only at the end can select another texel.
    let projected = pixels as f32 * scale;
    if !projected.is_finite() {
        return Err(GeometryError::NonFinite);
    }
    if projected == 0. {
        return Err(GeometryError::Degenerate);
    }
    let span = f64::from(projected);
    let Some(bounds) = bounds else {
        let start = -offset(anchor, span);
        return Ok(Axis {
            start,
            end: start + span,
            trim: [0.; 2],
        });
    };
    let size = f64::from(bounds.size[axis]);
    let pivot = offset(anchor, size);
    let alignment = bounds.alignment[axis];
    let overflow = projected.abs() - bounds.size[axis];
    let excess = f64::from(overflow);
    let low = offset(alignment, -excess);
    let can_clip = matches!(
        bounds.mode,
        BoundsMode::Fill | BoundsMode::Width | BoundsMode::Height
    );
    if !bounds.clip || !can_clip || excess <= 0.1 {
        let start = low - pivot + if span < 0. { span.abs() } else { 0. };
        return Ok(Axis {
            start,
            end: start + span,
            trim: [0.; 2],
        });
    }

    // The cropped texture has integral dimensions. Each edge rounds
    // independently, so its projection can extend past or fall short of the box.
    let overdraw = f64::from(overflow / scale.abs());
    let mut trim = match alignment {
        Alignment::Start => [0., overdraw.round()],
        Alignment::Center => [(overdraw * 0.5).round(); 2],
        Alignment::End => [overdraw.round(), 0.],
    };
    let kept = pixels - trim[0] - trim[1];
    if kept <= 0. {
        return Err(GeometryError::EmptyCrop);
    }
    let start = if span < 0. {
        trim.swap(0, 1);
        // Reflection keeps the original right/bottom edge as the origin.
        // A centered placement applies the integer offset to both edges.
        let shift = match alignment {
            Alignment::Start => -excess,
            Alignment::Center => low * 2.,
            Alignment::End => low,
        };
        span.abs() + shift - pivot
    } else {
        -pivot
    };
    Ok(Axis {
        start,
        end: start + f64::from(scale) * kept,
        trim,
    })
}

pub(super) struct Geometry {
    pub quad: LayerQuad,
    pub scale: [f32; 2],
}

impl ProjectDraft {
    /// Resolve a placement in its immediate parent's coordinates. Visibility
    /// is independent of layout. Unknown dimensions or an unresolved layout
    /// return None without opening files, activating devices or guessing sizes.
    pub fn local_quad(&self, layer: &SceneItem) -> Result<Option<LayerQuad>, GeometryError> {
        Ok(self.local_geometry(layer)?.map(|geometry| geometry.quad))
    }

    pub(super) fn local_geometry(
        &self,
        layer: &SceneItem,
    ) -> Result<Option<Geometry>, GeometryError> {
        let LayerLayout::Placed(transform) = layer.layout else {
            return Ok(None);
        };
        if transform.scale.contains(&0.) {
            return Err(GeometryError::Degenerate);
        }
        let source = layer.source.and_then(|id| self.sources.get(id.0));
        let size = match source.map(|source| &source.kind) {
            Some(SourceKind::Image { .. }) => layer
                .source
                .and_then(|id| self.images.get(id))
                .map(|image| image.size()),
            Some(SourceKind::Color(solid)) => Some(solid.size),
            Some(SourceKind::Scene(id)) => self
                .scenes
                .get(id.0)
                .and_then(|scene| scene.custom_canvas.or(self.canvas)),
            _ => None,
        };
        size.map(|size| transform.geometry(size)).transpose()
    }
}

impl Transform {
    fn resolved_scale(&self, sizes: [f64; 2]) -> Result<[f32; 2], GeometryError> {
        let scale = self.scale;
        if scale.iter().any(|n| !n.is_finite()) {
            return Err(GeometryError::NonFinite);
        }
        if scale.contains(&0.0) {
            return Err(GeometryError::Degenerate);
        }
        let Some(bounds) = self.bounds else {
            return Ok(scale);
        };
        let [w, h] = bounds.size;
        if !w.is_finite() || !h.is_finite() || w <= 0.0 || h <= 0.0 {
            return Err(GeometryError::InvalidBounds);
        }
        let x = w / (sizes[0] as f32 * scale[0].abs());
        let y = h / (sizes[1] as f32 * scale[1].abs());
        let factor = match bounds.mode {
            BoundsMode::Stretch => {
                return Ok([
                    (w / sizes[0] as f32).copysign(scale[0]),
                    (h / sizes[1] as f32).copysign(scale[1]),
                ]);
            }
            BoundsMode::Fit => x.min(y),
            BoundsMode::Fill => x.max(y),
            BoundsMode::Width => x,
            BoundsMode::Height => y,
            BoundsMode::ShrinkOnly => x.min(y).min(1.0),
        };
        Ok(scale.map(|n| n * factor))
    }

    /// Resolve a static source of known dimensions in its parent scene.
    pub fn quad(&self, source: Canvas) -> Result<LayerQuad, GeometryError> {
        Ok(self.geometry(source)?.quad)
    }

    pub(super) fn geometry(&self, source: Canvas) -> Result<Geometry, GeometryError> {
        let width = source.width.get();
        let height = source.height.get();
        let crop = self.crop;
        let sizes = [
            axis_size(width, crop.left, crop.right)?,
            axis_size(height, crop.top, crop.bottom)?,
        ];
        let scale = self.resolved_scale(sizes)?;
        let mut start = [0.0; 2];
        let mut end = [0.0; 2];
        let mut uv = [[0.0; 2]; 2];
        for axis in 0..2 {
            let placed = place_axis(
                self.bounds,
                axis,
                self.anchor[axis],
                sizes[axis],
                scale[axis],
            )?;
            start[axis] = placed.start;
            end[axis] = placed.end;
            let origin = f64::from([crop.left, crop.top][axis]);
            let full = f64::from([width, height][axis]);
            uv[0][axis] = ((origin + placed.trim[0]) / full) as f32;
            uv[1][axis] = ((origin + sizes[axis] - placed.trim[1]) / full) as f32;
            if uv[1][axis] <= uv[0][axis] {
                return Err(GeometryError::Degenerate);
            }
        }
        let corners = self.corners(start, end)?;
        Ok(Geometry {
            quad: LayerQuad { corners, uv },
            scale,
        })
    }

    /// A fitted child can have empty margins. Its group is sized from
    /// the placement box, independently of content alignment and mirroring.
    pub(super) fn group_corners(&self, quad: &LayerQuad) -> Result<[[f32; 2]; 4], GeometryError> {
        let Some(bounds) = self.bounds else {
            return Ok(quad.corners);
        };
        // The content placement has already validated both bounds axes.
        let size = bounds.size.map(f64::from);
        let start = [0, 1].map(|i| -offset(self.anchor[i], size[i]));
        self.corners(start, [start[0] + size[0], start[1] + size[1]])
    }

    fn corners(&self, start: [f64; 2], end: [f64; 2]) -> Result<[[f32; 2]; 4], GeometryError> {
        let (sin, cos) = f64::from(self.rotation_degrees).to_radians().sin_cos();
        let [px, py] = self.position.map(f64::from);
        let corners = [start, [end[0], start[1]], end, [start[0], end[1]]].map(|[x, y]| {
            [
                (px + cos * x - sin * y) as f32,
                (py + sin * x + cos * y) as f32,
            ]
        });
        if corners.as_flattened().iter().any(|n| !n.is_finite()) {
            return Err(GeometryError::NonFinite);
        }
        if corners[0] == corners[1] || corners[0] == corners[3] {
            return Err(GeometryError::Degenerate);
        }
        Ok(corners)
    }
}
