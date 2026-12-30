//! Ordered static draw commands. Child passes are shared by all placements
//! and always precede their parents. No device, texture or file is opened.
use super::geometry::Geometry;
use super::{
    Canvas, GeometryError, LayerLayout, LayerQuad, ProjectDraft, Sampling, SceneId, SceneItem,
    SceneItemId, SourceId, SourceKind, StaticImage,
};
use std::collections::HashMap;

pub const MAX_PLAN_LAYERS: usize = 50_000;
pub const MAX_PLAN_DEPTH: usize = 48;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PlanError {
    InvalidPosition(usize),
    InvalidScene(SceneId),
    CanvasRequired,
    Cycle(SceneId),
    DepthLimit,
    LayerLimit,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Placeholder {
    MissingSource,
    UnknownSize,
    /// Zero-based child position in the group's editable item list.
    GroupOverflow {
        group: SourceId,
        child: usize,
    },
    UnsupportedBounds(u32),
    UnsupportedSource,
    Geometry(GeometryError),
}

#[derive(Debug, PartialEq)]
pub enum DrawKind {
    Image {
        image: StaticImage,
        linear_alpha: bool,
        quad: LayerQuad,
    },
    Solid {
        rgba: [u8; 4],
        quad: LayerQuad,
    },
    Nested {
        pass: usize,
        quad: LayerQuad,
    },
    Placeholder(Placeholder),
}

#[derive(Debug, PartialEq)]
pub struct DrawCommand {
    pub opacity: u8,
    pub blend: super::BlendMode,
    /// Concrete filter after the placement has resolved crop and bounds.
    pub sampling: Sampling,
    pub item: SceneItemId,
    pub source: Option<SourceId>,
    pub kind: DrawKind,
}

#[derive(Debug)]
pub struct RenderPass {
    pub scene: SceneId,
    pub canvas: Canvas,
    /// Visible visual placements, back to front, including unresolved placeholders.
    pub commands: Vec<DrawCommand>,
}

#[derive(Debug)]
pub struct RenderPlan {
    passes: Vec<RenderPass>,
}

impl RenderPlan {
    pub fn passes(&self) -> &[RenderPass] {
        &self.passes
    }

    pub fn root(&self) -> &RenderPass {
        self.passes.last().expect("a plan always has a root pass")
    }
}

#[derive(Clone, Copy)]
struct Compiled {
    index: usize,
    depth: usize,
    expanded: usize,
}

#[derive(Default)]
struct Builder {
    // A pending entry denotes an ancestor on the current traversal.
    visits: HashMap<SceneId, Option<Compiled>>,
    passes: Vec<RenderPass>,
    visited_layers: usize,
    groups: GroupSizes,
}

impl ProjectDraft {
    /// Build a passive plan from a user-facing position in scene order.
    pub fn render_plan(&self, position: usize) -> Result<RenderPlan, PlanError> {
        let id = *self
            .order
            .get(position)
            .ok_or(PlanError::InvalidPosition(position))?;
        let mut builder = Builder::default();
        builder.compile(self, id, 1)?;
        Ok(RenderPlan {
            passes: builder.passes,
        })
    }
}

impl Builder {
    fn compile(
        &mut self,
        project: &ProjectDraft,
        id: SceneId,
        level: usize,
    ) -> Result<Compiled, PlanError> {
        if level > MAX_PLAN_DEPTH {
            return Err(PlanError::DepthLimit);
        }
        if let Some(existing) = self.visits.get(&id) {
            return existing.ok_or(PlanError::Cycle(id));
        }
        let scene = project
            .scenes
            .get(id.0)
            .ok_or(PlanError::InvalidScene(id))?;
        let canvas = match self.groups.sizes.get(&id) {
            Some(GroupSize::Known(size)) => *size,
            _ => scene
                .custom_canvas
                .or(project.canvas)
                .ok_or(PlanError::CanvasRequired)?,
        };
        if scene.items.len() > MAX_PLAN_LAYERS - self.visited_layers {
            return Err(PlanError::LayerLimit);
        }
        self.visited_layers += scene.items.len();
        self.visits.insert(id, None);
        let mut commands = Vec::new();
        let mut depth = 1;
        let mut expanded = 0;
        for layer in scene.items.iter().filter(|item| item.visible) {
            expanded += 1;
            if expanded > MAX_PLAN_LAYERS {
                return Err(PlanError::LayerLimit);
            }
            let source = layer.source.and_then(|id| project.sources.get(id.0));
            let group_size = match source.map(|s| &s.kind) {
                Some(SourceKind::UnboundAudio(_)) => continue,
                Some(SourceKind::Group(child)) => {
                    self.groups.measure(project, *child, level + 1)?
                }
                _ => GroupSize::Unknown,
            };
            if matches!(group_size, GroupSize::AudioOnly) {
                continue;
            }
            let placed = placement(project, layer, group_size);
            // Preserve the sign and the exact half-scale threshold even for
            // rotated layers. Screen-space corner distances lose both.
            let sampling = match (layer.sampling, &placed) {
                (
                    Sampling::AdaptiveBilinear
                    | Sampling::Bicubic
                    | Sampling::Lanczos
                    | Sampling::Area,
                    Ok((geometry, _)),
                ) if geometry.scale.iter().any(|&s| s < 0.5) => Sampling::Bilinear8,
                // At native size OBS bypasses the scaling filter, even
                // at fractional origins where the choice is visible.
                (Sampling::Bicubic | Sampling::Lanczos | Sampling::Area, Ok((geometry, _)))
                    if geometry.scale == [1.; 2] =>
                {
                    Sampling::Bilinear
                }
                (Sampling::AdaptiveBilinear, Ok(_)) => Sampling::Bilinear,
                (other, _) => other,
            };
            let kind = match placed.map(|(geometry, source)| (geometry.quad, source)) {
                Err(problem) => DrawKind::Placeholder(problem),
                Ok((quad, SourceKind::Image { linear_alpha, .. })) => DrawKind::Image {
                    linear_alpha: *linear_alpha,
                    image: layer
                        .source
                        .and_then(|id| project.images.get(id))
                        .expect("a resolved image quad has a binding")
                        .clone(),
                    quad,
                },
                Ok((quad, SourceKind::Color(solid))) => DrawKind::Solid {
                    rgba: solid.rgba,
                    quad,
                },
                Ok((quad, SourceKind::Scene(child) | SourceKind::Group(child))) => {
                    let pass = self.compile(project, *child, level + 1)?;
                    expanded += pass.expanded;
                    depth = depth.max(pass.depth + 1);
                    DrawKind::Nested {
                        pass: pass.index,
                        quad,
                    }
                }
                Ok(_) => DrawKind::Placeholder(Placeholder::UnsupportedSource),
            };
            // Count reused passes at each reference, including cached subtrees.
            if expanded > MAX_PLAN_LAYERS {
                return Err(PlanError::LayerLimit);
            }
            if depth > MAX_PLAN_DEPTH {
                return Err(PlanError::DepthLimit);
            }
            commands.push(DrawCommand {
                opacity: layer.opacity,
                blend: layer.blend,
                item: layer.id,
                sampling,
                source: layer.source,
                kind,
            });
        }
        let pass = Compiled {
            index: self.passes.len(),
            depth,
            expanded,
        };
        self.passes.push(RenderPass {
            scene: id,
            canvas,
            commands,
        });
        self.visits.insert(id, Some(pass));
        Ok(pass)
    }
}

fn placement<'a>(
    project: &'a ProjectDraft,
    layer: &SceneItem,
    group_size: GroupSize,
) -> Result<(Geometry, &'a SourceKind), Placeholder> {
    let source = layer
        .source
        .and_then(|id| project.sources.get(id.0))
        .ok_or(Placeholder::MissingSource)?;
    if let LayerLayout::UnsupportedBounds(mode) = layer.layout {
        return Err(Placeholder::UnsupportedBounds(mode));
    }
    let geometry = match source.kind {
        SourceKind::Group(_) => {
            let LayerLayout::Placed(transform) = layer.layout else {
                return Err(Placeholder::UnknownSize);
            };
            let size = match group_size {
                GroupSize::Known(size) => size,
                GroupSize::Unknown | GroupSize::AudioOnly => return Err(Placeholder::UnknownSize),
                GroupSize::Overflow { group, child } => {
                    return Err(Placeholder::GroupOverflow { group, child });
                }
            };
            transform.geometry(size).map_err(Placeholder::Geometry)?
        }
        SourceKind::Color(_) | SourceKind::Scene(_) | SourceKind::Image { .. } => project
            .local_geometry(layer)
            .map_err(Placeholder::Geometry)?
            .ok_or(Placeholder::UnknownSize)?,
        _ => return Err(Placeholder::UnsupportedSource),
    };
    Ok((geometry, &source.kind))
}

#[derive(Clone, Copy)]
enum GroupSize {
    Known(Canvas),
    AudioOnly,
    Unknown,
    Overflow { group: SourceId, child: usize },
}

// Group contents in a saved collection are already in local coordinates.
// A group can have stale or zero dimensions. Only infer a canvas if all
// placement boxes are known and the children already start at the origin.
#[derive(Default)]
struct GroupSizes {
    sizes: HashMap<SceneId, GroupSize>,
    visiting: Vec<SceneId>,
    measured: usize,
}

impl GroupSizes {
    fn measure(
        &mut self,
        project: &ProjectDraft,
        id: SceneId,
        level: usize,
    ) -> Result<GroupSize, PlanError> {
        if level > MAX_PLAN_DEPTH {
            return Err(PlanError::DepthLimit);
        }
        if let Some(size) = self.sizes.get(&id) {
            return Ok(*size);
        }
        if self.visiting.contains(&id) {
            return Err(PlanError::Cycle(id));
        }
        self.visiting.push(id);
        let size = self.extent(project, id, level)?;
        self.visiting.pop();
        self.sizes.insert(id, size);
        Ok(size)
    }

    fn extent(
        &mut self,
        project: &ProjectDraft,
        id: SceneId,
        level: usize,
    ) -> Result<GroupSize, PlanError> {
        let group = project
            .scenes
            .get(id.0)
            .ok_or(PlanError::InvalidScene(id))?;
        if group.items.len() > MAX_PLAN_LAYERS - self.measured {
            return Err(PlanError::LayerLimit);
        }
        self.measured += group.items.len();
        let mut min = [f32::INFINITY; 2];
        let mut max = [f32::NEG_INFINITY; 2];
        let mut content_min = [(f32::INFINITY, 0); 2];
        let mut content_max = [(f32::NEG_INFINITY, 0); 2];
        // Hidden visual children contribute to a group's extent. Pure audio
        // inputs have no visual bounds, even when visible in the source list.
        let mut audio_only = !group.items.is_empty();
        for (child, item) in group.items.iter().enumerate() {
            let source = item.source.and_then(|key| project.sources.get(key.0));
            let size = match source.map(|s| &s.kind) {
                Some(SourceKind::UnboundAudio(_)) => continue,
                Some(SourceKind::Group(child)) => self.measure(project, *child, level + 1)?,
                _ => GroupSize::Unknown,
            };
            if matches!(size, GroupSize::AudioOnly) {
                continue;
            }
            audio_only = false;
            let LayerLayout::Placed(transform) = item.layout else {
                return Ok(GroupSize::Unknown);
            };
            if matches!(size, GroupSize::Overflow { .. }) {
                return Ok(size);
            }
            let Ok((geometry, _)) = placement(project, item, size) else {
                return Ok(GroupSize::Unknown);
            };
            let Ok(corners) = transform.group_corners(&geometry.quad) else {
                return Ok(GroupSize::Unknown);
            };
            if item.visible && transform.bounds.is_some() {
                for point in geometry.quad.corners {
                    for axis in 0..2 {
                        if point[axis] < content_min[axis].0 {
                            content_min[axis] = (point[axis], child);
                        }
                        if point[axis] > content_max[axis].0 {
                            content_max[axis] = (point[axis], child);
                        }
                    }
                }
            }
            for point in corners {
                for axis in 0..2 {
                    min[axis] = min[axis].min(point[axis]);
                    max[axis] = max[axis].max(point[axis]);
                }
            }
        }
        if audio_only {
            return Ok(GroupSize::AudioOnly);
        }
        if min.iter().any(|v| v.abs() > 0.001) || max.iter().any(|&v| v >= u32::MAX as f32) {
            return Ok(GroupSize::Unknown);
        }
        // A nested pass would clip overflowing content. Keep such a
        // group unresolved instead of silently removing visible pixels.
        for axis in 0..2 {
            let child = if content_min[axis].0 < -0.001 {
                content_min[axis].1
            } else if content_max[axis].0 > max[axis] + 0.001 {
                content_max[axis].1
            } else {
                continue;
            };
            return Ok(GroupSize::Overflow {
                group: group.source,
                child,
            });
        }
        let [width, height] = [0, 1].map(|axis| (max[axis] - min[axis]).ceil() as u32);
        Ok(Canvas::new(width, height).map_or(GroupSize::Unknown, GroupSize::Known))
    }
}
