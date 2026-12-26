//! Passive still preview. Review only the selected scene and reachable passes.
use crate::{ImportDraft, Reference};
use studio_core::scene::{
    BlendMode, DrawKind, GeometryError, Placeholder, PlanError, ReferenceError, ReferenceFrame,
    Sampling, SourceId, SourceKind, VideoRole,
};

#[derive(Debug)]
pub struct StaticPreview {
    pub frame: ReferenceFrame,
    pub uses_additive: bool,
    pub uses_screen: bool,
    pub uses_multiply: bool,
    pub uses_lighten: bool,
    pub uses_darken: bool,
    /// At least one visible image or nested pass uses nearest sampling.
    pub uses_point_sampling: bool,
    /// At least one visible image or nested pass uses eight bilinear samples.
    pub uses_bilinear8: bool,
    /// At least one visible image or nested pass uses cubic convolution.
    pub uses_bicubic: bool,
    /// A visible image or child pass actually uses Lanczos-3.
    pub uses_lanczos: bool,
    /// A visible image or child pass actually uses area sampling.
    pub uses_area: bool,
}

impl StaticPreview {
    /// One path-free reason and review hint per visible non-normal mode.
    pub fn blend_notices(&self) -> impl Iterator<Item = (&'static str, &'static str)> {
        [
            (self.uses_additive, BlendMode::Additive),
            (self.uses_screen, BlendMode::Screen),
            (self.uses_multiply, BlendMode::Multiply),
            (self.uses_lighten, BlendMode::Lighten),
            (self.uses_darken, BlendMode::Darken),
        ]
        .into_iter()
        .filter(|(used, _)| *used)
        .filter_map(|(_, mode)| crate::review::blend_notice(mode))
    }
}

#[derive(Debug, PartialEq, Eq)]
pub enum PreviewError {
    Plan(PlanError),
    ReviewRequired(SourceId),
    /// Visible text needs an explicit still before any image is opened.
    TextSources(Vec<SourceId>),
    /// A visible page needs a still or an explicit omission.
    Browser {
        container: SourceId,
        item: usize,
        source: SourceId,
    },
    VideoPlaceholder {
        container: SourceId,
        item: usize,
        source: SourceId,
        kind: crate::VideoPlaceholder,
    },
    BrokenReference {
        container: SourceId,
        item: usize,
        reference: Reference,
    },
    /// A visible capture would require an explicit local selection.
    UnboundVideo {
        container: SourceId,
        item: usize,
        source: SourceId,
        role: VideoRole,
    },
    /// The original item position, including group backups skipped by the draft.
    GroupOverflow {
        source: SourceId,
        item: usize,
    },
    Layer {
        container: SourceId,
        item: usize,
        source: SourceId,
        reason: Placeholder,
    },
    Render(ReferenceError),
}

impl ImportDraft {
    fn original_item(&self, container: SourceId, child: usize) -> Option<usize> {
        self.reports
            .get(container.0)?
            .items
            .iter()
            .enumerate()
            .filter(|(_, target)| **target != Reference::GroupBackup)
            .nth(child)
            .map(|(index, _)| index)
    }

    // Only walk the draft on failure. A renderer item ID is unique within
    // the project, but users need the local index from the original file.
    fn render_error(&self, error: ReferenceError) -> PreviewError {
        let (id, reason) = match error {
            ReferenceError::Unresolved(_, Placeholder::GroupOverflow { group, child })
                if let Some(item) = self.original_item(group, child) =>
            {
                return PreviewError::GroupOverflow {
                    source: group,
                    item,
                };
            }
            ReferenceError::Unresolved(id, reason) => (id, reason),
            ReferenceError::Degenerate(id) => {
                (id, Placeholder::Geometry(GeometryError::Degenerate))
            }
            _ => return PreviewError::Render(error),
        };
        for scene in &self.project.scenes {
            if let Some((child, layer)) = scene
                .items
                .iter()
                .enumerate()
                .find(|(_, layer)| layer.id == id)
                && let Some(source) = layer.source
                && let Some(item) = self.original_item(scene.source, child)
            {
                return PreviewError::Layer {
                    container: scene.source,
                    item,
                    source,
                    reason,
                };
            }
        }
        PreviewError::Render(error)
    }

    /// Find unbound, visible image sources before drawing. The render plan
    /// cannot traverse groups whose dimensions depend on these same images.
    /// Visit each source only once, even across shared nested scenes.
    pub fn preview_images(&self, position: usize) -> Result<Vec<SourceId>, PreviewError> {
        let project = &self.project;
        let &root = project
            .order
            .get(position)
            .ok_or(PreviewError::Plan(PlanError::InvalidPosition(position)))?;
        let scene = project
            .scenes
            .get(root.0)
            .ok_or(PreviewError::Plan(PlanError::InvalidScene(root)))?;
        if scene.custom_canvas.or(project.canvas).is_none() {
            return Err(PreviewError::Plan(PlanError::CanvasRequired));
        }
        let mut pending = vec![(scene.source, None)];
        let mut video = None;
        let mut placeholder = None;
        let mut broken = None;
        let mut visited = vec![false; self.reports.len()];
        let mut images = Vec::new();
        let mut text = Vec::new();
        while let Some((id, placement)) = pending.pop() {
            let Some(seen) = visited.get_mut(id.0) else {
                return Err(PreviewError::ReviewRequired(id));
            };
            if *seen {
                continue;
            }
            *seen = true;
            if self.reports[id.0].has_unresolved_layer_effects() {
                return Err(PreviewError::ReviewRequired(id));
            }
            let source = project
                .sources
                .get(id.0)
                .ok_or(PreviewError::ReviewRequired(id))?;
            let original_placement = || {
                let (container, child) = placement.ok_or(PreviewError::ReviewRequired(id))?;
                let item = self
                    .original_item(container, child)
                    .ok_or(PreviewError::ReviewRequired(container))?;
                Ok::<_, PreviewError>((container, item))
            };
            match source.kind {
                SourceKind::Scene(child) | SourceKind::Group(child) => {
                    let scene = project
                        .scenes
                        .get(child.0)
                        .ok_or(PreviewError::Plan(PlanError::InvalidScene(child)))?;
                    for (child, layer) in scene.items.iter().enumerate() {
                        if !layer.visible {
                            continue;
                        }
                        if let Some(target) = layer.source {
                            pending.push((target, Some((id, child))));
                        } else if broken.is_none() {
                            // A cut cycle, ambiguous lookup or missing target has
                            // no source to visit. Recover the original audit edge.
                            let item = self
                                .original_item(id, child)
                                .ok_or(PreviewError::ReviewRequired(id))?;
                            broken = Some(PreviewError::BrokenReference {
                                container: id,
                                item,
                                reference: self.reports[id.0].items[item],
                            });
                        }
                    }
                }
                // The stack visits top layers first. Finish checking for effects
                // before reporting the first unbound capture or reading assets.
                SourceKind::UnboundVideo(input) if video.is_none() => {
                    let (container, item) = original_placement()?;
                    video = Some(PreviewError::UnboundVideo {
                        container,
                        item,
                        source: id,
                        role: input.role,
                    });
                }
                SourceKind::Unsupported | SourceKind::UnboundDevice if placeholder.is_none() => {
                    let report = &self.reports[id.0];
                    let (container, item) = original_placement()?;
                    placeholder = Some(if let Some(kind) = report.video_placeholder {
                        PreviewError::VideoPlaceholder {
                            container,
                            item,
                            source: id,
                            kind,
                        }
                    } else if report.is_browser_placeholder() {
                        PreviewError::Browser {
                            container,
                            item,
                            source: id,
                        }
                    } else {
                        PreviewError::Layer {
                            container,
                            item,
                            source: id,
                            reason: Placeholder::UnsupportedSource,
                        }
                    });
                }
                SourceKind::Image { .. } if project.images.get(id).is_none() => images.push(id),
                SourceKind::Text(_) => text.push(id),
                _ => (),
            }
        }
        if let Some(error) = video.or(broken).or(placeholder) {
            return Err(error);
        }
        if !text.is_empty() {
            text.sort_unstable_by_key(|id| id.0);
            return Err(PreviewError::TextSources(text));
        }
        images.sort_unstable_by_key(|id| id.0);
        Ok(images)
    }

    /// A still frame never plays scene transitions. Refuse to silently omit
    /// active filters and layer visibility effects on the selected graph.
    pub fn static_preview(&self, position: usize) -> Result<ReferenceFrame, PreviewError> {
        Ok(self.static_preview_with_notes(position)?.frame)
    }

    /// Limit notices to the same draw commands used for this still.
    pub fn static_preview_with_notes(
        &self,
        position: usize,
    ) -> Result<StaticPreview, PreviewError> {
        let plan = self
            .project
            .render_plan(position)
            .map_err(PreviewError::Plan)?;
        self.preview_images(position)?;
        let frame = plan
            .render_srgb_reference()
            .map_err(|error| self.render_error(error))?;
        let uses = |sampling| {
            plan.passes()
                .iter()
                .flat_map(|pass| &pass.commands)
                .any(|command| {
                    command.sampling == sampling
                        && matches!(
                            command.kind,
                            DrawKind::Image { .. } | DrawKind::Nested { .. }
                        )
                })
        };
        let uses_blend = |mode| {
            plan.passes()
                .iter()
                .flat_map(|pass| &pass.commands)
                .any(|command| command.blend == mode)
        };
        Ok(StaticPreview {
            uses_additive: uses_blend(BlendMode::Additive),
            uses_screen: uses_blend(BlendMode::Screen),
            uses_multiply: uses_blend(BlendMode::Multiply),
            uses_lighten: uses_blend(BlendMode::Lighten),
            uses_darken: uses_blend(BlendMode::Darken),
            frame,
            uses_point_sampling: uses(Sampling::Point),
            uses_bilinear8: uses(Sampling::Bilinear8),
            uses_bicubic: uses(Sampling::Bicubic),
            uses_lanczos: uses(Sampling::Lanczos),
            uses_area: uses(Sampling::Area),
        })
    }
}
