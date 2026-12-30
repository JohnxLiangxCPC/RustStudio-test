//! Change the scene list without renumbering shared sources or nested scenes.
use super::SceneEditor;
use crate::scene::{
    DraftSource, PlanError, SceneDraft, SceneId, SceneItemId, SourceId, SourceKind,
};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SceneCreationError {
    CanvasRequired,
    ItemIdExhausted,
    /// Extending a table would silently resolve an invalid existing reference.
    DanglingReference,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SceneRemovalError {
    LastScene,
    AmbiguousScene,
    InUse,
    Replacement(PlanError),
}

impl SceneEditor {
    /// Delete the active scene and cut to its successor (or predecessor at
    /// the end). Retire both IDs so old selections cannot target new data.
    pub fn remove_active(&mut self) -> Result<SceneId, SceneRemovalError> {
        let draft = &mut self.draft;
        if draft.order.len() <= 1 {
            return Err(SceneRemovalError::LastScene);
        }
        let id = self.plan.root().scene;
        let source = draft.scenes[id.0].source;
        if draft.sources.get(source.0).map(|s| &s.kind) != Some(&SourceKind::Scene(id))
            || draft.order.iter().filter(|&&s| s == id).count() != 1
            || draft.sources.iter().enumerate().any(|(i, s)| i != source.0 &&
                matches!(s.kind, SourceKind::Scene(child) | SourceKind::Group(child) if child == id))
            || draft.scenes.iter().enumerate().any(|(i,s)| i != id.0 && s.source == source) {
            return Err(SceneRemovalError::AmbiguousScene);
        }
        // Hidden placements and groups may become visible on a later edit.
        if draft
            .scenes
            .iter()
            .enumerate()
            .any(|(i, s)| i != id.0 && s.items.iter().any(|item| item.source == Some(source)))
        {
            return Err(SceneRemovalError::InUse);
        }
        let next = if self.position + 1 < draft.order.len() {
            self.position + 1
        } else {
            self.position - 1
        };
        let replacement = draft
            .render_plan(next)
            .map_err(SceneRemovalError::Replacement)?;
        draft.order.remove(self.position);
        self.position = self.position.min(draft.order.len() - 1);
        draft.sources[source.0] = DraftSource {
            name: None,
            kind: SourceKind::RemovedScene,
        };
        draft.scenes[id.0] = SceneDraft {
            source,
            name: String::new(),
            items: Vec::new(),
            custom_canvas: None,
        };
        self.plan = replacement.into();
        Ok(id)
    }

    /// Append an empty scene using the project canvas. Cut separately.
    pub fn add_scene(&mut self, name: String) -> Result<SceneId, SceneCreationError> {
        if self.draft.canvas.is_none() {
            return Err(SceneCreationError::CanvasRequired);
        }
        self.append_scene(name, false)
    }

    /// Copy the active scene's placements, including locks, hidden items
    /// and unresolved placeholders. Child scenes and sources stay shared.
    pub fn duplicate_active(&mut self, name: String) -> Result<SceneId, SceneCreationError> {
        self.append_scene(name, true)
    }

    fn append_scene(
        &mut self,
        name: String,
        duplicate: bool,
    ) -> Result<SceneId, SceneCreationError> {
        let scene = SceneId(self.draft.scenes.len());
        let source = SourceId(self.draft.sources.len());
        let draft = &mut self.draft;
        if draft.order.contains(&scene)
            || draft.sources.iter().any(|s| {
                matches!(s.kind,
                SourceKind::Scene(id) | SourceKind::Group(id) if id == scene)
            })
            || draft
                .scenes
                .iter()
                .any(|s| s.source == source || s.items.iter().any(|i| i.source == Some(source)))
        {
            return Err(SceneCreationError::DanglingReference);
        }
        let mut added = SceneDraft {
            source,
            name: name.clone(),
            custom_canvas: None,
            items: Vec::new(),
        };
        if duplicate {
            let active = &draft.scenes[self.plan.root().scene.0];
            added.custom_canvas = active.custom_canvas;
            let mut last = self.last_item;
            for item in &active.items {
                let id = match last {
                    None => 0,
                    Some(index) => index
                        .checked_add(1)
                        .ok_or(SceneCreationError::ItemIdExhausted)?,
                };
                let mut copy = item.clone();
                copy.id = SceneItemId(id);
                added.items.push(copy);
                last = Some(id);
            }
            self.last_item = last;
        }
        draft.sources.push(DraftSource {
            name: Some(name),
            kind: SourceKind::Scene(scene),
        });
        draft.scenes.push(added);
        draft.order.push(scene);
        Ok(scene)
    }
}
