//! Passive Studio edits. Source bindings and imported repair decisions stay
//! outside the render plan. Holding a snapshot never keeps an editor lock.
use super::{
    GeometryError, LayerLayout, PlanError, ProjectDraft, RenderPlan, SceneId, SceneItemId,
    Transform,
};
use std::sync::Arc;

mod collection;
pub use collection::SceneCreationError;

#[derive(Debug, Clone, Copy, Default, PartialEq)]
pub struct LayerEdit {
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
}

impl SceneEditor {
    pub fn new(draft: ProjectDraft, position: usize) -> Result<Self, PlanError> {
        let plan = Arc::new(draft.render_plan(position)?);
        Ok(Self {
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

    /// Edit a placement by identity, never by its old position. A locked item
    /// must be unlocked separately. No edit changes the underlying source.
    pub fn edit(
        &mut self,
        scene: SceneId,
        id: SceneItemId,
        edit: LayerEdit,
    ) -> Result<(), EditError> {
        if self.plan.root().scene != scene {
            return Err(EditError::InactiveScene(scene));
        }
        let items = &self.draft.scenes[scene.0].items;
        let mut found = items.iter().enumerate().filter(|(_, item)| item.id == id);
        let (from, original) = found.next().ok_or(EditError::MissingItem(id))?;
        if found.next().is_some() {
            return Err(EditError::AmbiguousItem(id));
        }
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
        if original.locked
            && (layer.visible != original.visible || to != from || edit.transform.is_some())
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

        // Move just one placement. Keep the original for rollback if exposing
        // a hidden subtree encounters a cycle or exceeds a planning limit.
        let items = &mut self.draft.scenes[scene.0].items;
        let previous = items.remove(from);
        items.insert(to, layer);
        match self.draft.render_plan(self.position) {
            Ok(plan) => {
                self.plan = Arc::new(plan);
                Ok(())
            }
            Err(error) => {
                let items = &mut self.draft.scenes[scene.0].items;
                items.remove(to);
                items.insert(from, previous);
                Err(EditError::Plan(error))
            }
        }
    }
}
