//! Extend the user-facing list without changing the active program.
use super::SceneEditor;
use crate::scene::{DraftSource, SceneDraft, SceneId, SceneItemId, SourceId, SourceKind};

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SceneCreationError {
    CanvasRequired,
    ItemIdExhausted,
    /// Extending a table would silently resolve an invalid existing reference.
    DanglingReference,
}

impl SceneEditor {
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
            // Include hidden items and groups outside the current render plan.
            let mut last = draft
                .scenes
                .iter()
                .flat_map(|s| &s.items)
                .map(|i| i.id.0)
                .max();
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
