//! Passive Studio edits. Source bindings and imported repair decisions stay
//! outside the render plan. Holding a snapshot never keeps an editor lock.
use super::{
    Alignment, BindingError, DraftSource, ImageHint, SceneItem, SourceId, SourceKind, StaticImage,
};
use super::{
    GeometryError, LayerLayout, PlanError, ProjectDraft, RenderPlan, SceneId, SceneItemId,
    Transform,
};
use std::sync::Arc;

mod collection;
pub use collection::{SceneCreationError, SceneRemovalError};

#[derive(Debug, Clone, Copy, Default, PartialEq)]
pub struct LayerEdit {
    pub opacity: Option<u8>,
    pub visible: Option<bool>,
    pub locked: Option<bool>,
    /// Final back-to-front index, including hidden and audio-only placements.
    pub position: Option<usize>,
    /// Replaces the entire transform in the layer's immediate parent.
    pub transform: Option<Transform>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum EditError {
    InactiveScene(SceneId),
    MissingSource(SourceId),
    DanglingSource(SourceId),
    Image(BindingError),
    ItemIdExhausted,
    MissingItem(SceneItemId),
    AmbiguousItem(SceneItemId),
    Locked(SceneItemId),
    InvalidPosition(usize),
    UnknownDimensions(SceneItemId),
    Geometry(GeometryError),
    Plan(PlanError),
}

/// Owns the mutable draft for a single writer. Preview and program consumers
/// can share the same immutable plan until the next successful edit or cut.
/// A plan may contain inert placeholders. Output still requires source review.
pub struct SceneEditor {
    draft: ProjectDraft,
    position: usize,
    plan: Arc<RenderPlan>,
    // Include groups and hidden placements. A stale selection must never
    // name a newly added layer after the previous highest ID was removed.
    last_item: Option<usize>,
}

impl SceneEditor {
    pub fn new(draft: ProjectDraft, position: usize) -> Result<Self, PlanError> {
        let plan = Arc::new(draft.render_plan(position)?);
        let last_item = draft
            .scenes
            .iter()
            .flat_map(|s| &s.items)
            .map(|i| i.id.0)
            .max();
        Ok(Self {
            last_item,
            draft,
            position,
            plan,
        })
    }

    pub fn draft(&self) -> &ProjectDraft {
        &self.draft
    }

    pub fn into_draft(self) -> ProjectDraft {
        self.draft
    }

    pub fn snapshot(&self) -> Arc<RenderPlan> {
        Arc::clone(&self.plan)
    }

    /// Cut to a position in the user-facing list. A failed compilation keeps
    /// both the current scene and its previously published plan.
    pub fn cut_to(&mut self, position: usize) -> Result<(), PlanError> {
        if self.position != position {
            self.plan = Arc::new(self.draft.render_plan(position)?);
            self.position = position;
        }
        Ok(())
    }

    fn item_position(&self, scene: SceneId, id: SceneItemId) -> Result<usize, EditError> {
        if self.plan.root().scene != scene {
            return Err(EditError::InactiveScene(scene));
        }
        let items = &self.draft.scenes[scene.0].items;
        let mut found = items.iter().enumerate().filter(|(_, item)| item.id == id);
        let (from, _) = found.next().ok_or(EditError::MissingItem(id))?;
        if found.next().is_some() {
            return Err(EditError::AmbiguousItem(id));
        }
        Ok(from)
    }

    /// Put a new reference above the current stack. Start with a neutral
    /// transform, even for a source whose dimensions are still unknown.
    pub fn place_source(
        &mut self,
        scene: SceneId,
        source: SourceId,
    ) -> Result<SceneItemId, EditError> {
        if self.plan.root().scene != scene {
            return Err(EditError::InactiveScene(scene));
        }
        if self
            .draft
            .sources
            .get(source.0)
            .is_none_or(|s| matches!(s.kind, super::SourceKind::RemovedScene))
        {
            return Err(EditError::MissingSource(source));
        }
        self.place_scaled(scene, source, 1.0)
    }

    /// Add a local still without retaining file metadata. A failed edit
    /// consumes neither an item ID nor a slot in the shared pixel budget.
    pub fn place_image(
        &mut self,
        scene: SceneId,
        image: StaticImage,
    ) -> Result<SceneItemId, EditError> {
        self.place_static(scene, image, "Image")
    }

    /// Place the final glyph pixels. Do not put the user's text in a layer
    /// label or resolve the system font again on subsequent frames.
    pub fn place_caption(
        &mut self,
        scene: SceneId,
        image: StaticImage,
    ) -> Result<SceneItemId, EditError> {
        self.place_static(scene, image, "Text")
    }

    fn place_static(
        &mut self,
        scene: SceneId,
        image: StaticImage,
        label: &str,
    ) -> Result<SceneItemId, EditError> {
        let active = self.plan.root();
        if active.scene != scene {
            return Err(EditError::InactiveScene(scene));
        }
        let size = image.size();
        let scale = 1.0_f32
            .min(active.canvas.width.get() as f32 / size.width.get() as f32)
            .min(active.canvas.height.get() as f32 / size.height.get() as f32);
        let source = self.insert_static(image, label)?;
        let result = self.place_scaled(scene, source, scale);
        if result.is_err() {
            self.draft.unbind_image(source);
            self.draft.sources.pop();
        }
        result
    }

    fn insert_static(&mut self, image: StaticImage, label: &str) -> Result<SourceId, EditError> {
        let source = SourceId(self.draft.sources.len());
        if self
            .draft
            .scenes
            .iter()
            .any(|s| s.source == source || s.items.iter().any(|item| item.source == Some(source)))
        {
            return Err(EditError::DanglingSource(source));
        }
        self.draft.sources.push(DraftSource {
            name: Some(label.into()),
            kind: SourceKind::Image {
                hint: ImageHint::Missing,
                linear_alpha: false,
            },
        });
        if let Err(error) = self.draft.bind_image(source, image) {
            self.draft.sources.pop();
            return Err(EditError::Image(error));
        }
        Ok(source)
    }

    /// Update a local caption placement without altering the pixels in a
    /// duplicate scene or an earlier snapshot. Return its resulting binding.
    pub fn replace_caption(
        &mut self,
        scene: SceneId,
        id: SceneItemId,
        source: SourceId,
        image: StaticImage,
    ) -> Result<SourceId, EditError> {
        let index = self.item_position(scene, id)?;
        let mut layer = self.draft.scenes[scene.0].items[index].clone();
        if layer.locked {
            return Err(EditError::Locked(id));
        }
        if layer.source != Some(source) {
            return Err(EditError::MissingSource(source));
        }
        let old = self
            .draft
            .images
            .get(source)
            .cloned()
            .ok_or(EditError::MissingSource(source))?;
        let LayerLayout::Placed(transform) = layer.layout else {
            return Err(EditError::UnknownDimensions(id));
        };
        // A shorter label may no longer fit the crop, even on a hidden layer.
        transform.quad(image.size()).map_err(EditError::Geometry)?;
        let shared = self
            .draft
            .scenes
            .iter()
            .flat_map(|s| &s.items)
            .filter(|item| item.source == Some(source))
            .nth(1)
            .is_some();
        if shared {
            let fresh = self.insert_static(image, "Text")?;
            layer.source = Some(fresh);
            if let Err(error) = self.replace(scene, Some(index), Some((index, layer))) {
                self.draft.unbind_image(fresh);
                self.draft.sources.pop();
                return Err(error);
            }
            return Ok(fresh);
        }

        // Reuse an exclusive binding so the old image is not double-charged.
        self.draft
            .bind_image(source, image)
            .map_err(EditError::Image)?;
        match self.draft.render_plan(self.position) {
            Ok(plan) => self.plan = Arc::new(plan),
            Err(error) => {
                self.draft
                    .bind_image(source, old)
                    .expect("restore previously bound caption");
                return Err(EditError::Plan(error));
            }
        }
        Ok(source)
    }

    /// Explicitly release an unused binding. Keep the source ID reserved.
    /// A hidden placement or a duplicate scene still owns its pixels.
    pub fn release_unused_image(&mut self, source: SourceId) -> bool {
        if self
            .draft
            .scenes
            .iter()
            .any(|s| s.items.iter().any(|i| i.source == Some(source)))
        {
            return false;
        }
        self.draft.unbind_image(source).is_some()
    }

    fn place_scaled(
        &mut self,
        scene: SceneId,
        source: SourceId,
        scale: f32,
    ) -> Result<SceneItemId, EditError> {
        let id = match self.last_item {
            Some(n) => n.checked_add(1).ok_or(EditError::ItemIdExhausted)?,
            None => 0,
        };
        let layer = SceneItem {
            opacity: 255,
            id: SceneItemId(id),
            source: Some(source),
            visible: true,
            locked: false,
            blend: Default::default(),
            sampling: Default::default(),
            layout: LayerLayout::Placed(Transform {
                bounds: None,
                position: [0., 0.],
                scale: [scale; 2],
                rotation_degrees: 0.,
                anchor: [Alignment::Start; 2],
                crop: Default::default(),
            }),
        };
        let top = self.draft.scenes[scene.0].items.len();
        self.replace(scene, None, Some((top, layer)))?;
        self.last_item = Some(id);
        Ok(SceneItemId(id))
    }

    /// Remove only the placement. Source storage and other placements remain.
    pub fn remove_layer(&mut self, scene: SceneId, id: SceneItemId) -> Result<(), EditError> {
        let from = self.item_position(scene, id)?;
        if self.draft.scenes[scene.0].items[from].locked {
            return Err(EditError::Locked(id));
        }
        self.replace(scene, Some(from), None)
    }

    /// Edit a placement by identity, never by its old position. A locked item
    /// must be unlocked separately. No edit changes the underlying source.
    pub fn edit(
        &mut self,
        scene: SceneId,
        id: SceneItemId,
        edit: LayerEdit,
    ) -> Result<(), EditError> {
        let from = self.item_position(scene, id)?;
        let items = &self.draft.scenes[scene.0].items;
        let original = &items[from];
        let to = edit.position.unwrap_or(from);
        if to >= items.len() {
            return Err(EditError::InvalidPosition(to));
        }
        let mut layer = original.clone();
        if let Some(locked) = edit.locked {
            layer.locked = locked;
        }
        if let Some(visible) = edit.visible {
            layer.visible = visible;
        }
        if let Some(opacity) = edit.opacity {
            layer.opacity = opacity;
        }
        if original.locked
            && (layer.opacity != original.opacity
                || layer.visible != original.visible
                || to != from
                || edit.transform.is_some())
        {
            return Err(EditError::Locked(id));
        }
        if let Some(transform) = edit.transform {
            layer.layout = LayerLayout::Placed(transform);
            self.draft
                .local_quad(&layer)
                .map_err(EditError::Geometry)?
                .ok_or(EditError::UnknownDimensions(id))?;
        }
        if to == from && layer == *original {
            return Ok(());
        }

        self.replace(scene, Some(from), Some((to, layer)))
    }

    // Keep the original for rollback if exposing a hidden subtree encounters
    // a cycle or exceeds a planning limit.
    fn replace(
        &mut self,
        scene: SceneId,
        remove: Option<usize>,
        insert: Option<(usize, SceneItem)>,
    ) -> Result<(), EditError> {
        let items = &mut self.draft.scenes[scene.0].items;
        let previous = remove.map(|from| (from, items.remove(from)));
        let inserted = insert.map(|(to, layer)| {
            items.insert(to, layer);
            to
        });
        match self.draft.render_plan(self.position) {
            Ok(plan) => {
                self.plan = Arc::new(plan);
                Ok(())
            }
            Err(error) => {
                let items = &mut self.draft.scenes[scene.0].items;
                if let Some(to) = inserted {
                    items.remove(to);
                }
                if let Some((from, layer)) = previous {
                    items.insert(from, layer);
                }
                Err(EditError::Plan(error))
            }
        }
    }
}
