//! Edit a temporary draft. Only an explicit Apply publishes a snapshot
//! to the recording session. The editor and its controls never enter it.
use eframe::egui::{self, Ui};
use studio_core::scene::{
    Canvas, DraftSource, LayerEdit, LayerLayout, ProjectDraft, SceneDraft, SceneEditor, SceneId,
    SceneItemId, SolidColor, SourceId, SourceKind,
};

mod caption;
mod still;
mod transform;

pub(super) fn caption_editor_id(updating: bool) -> egui::Id {
    egui::Id::unique(("studio-caption", updating))
}

const COLORS: [(&str, [u8; 4], u32, u32); 3] = [
    ("Navy", [25, 44, 76, 255], 320, 180),
    ("Mint", [88, 217, 186, 255], 160, 90),
    ("Coral", [249, 121, 109, 255], 80, 45),
];

#[derive(Default)]
pub(super) struct Workspace {
    open: bool,
    draft: Option<Draft>,
}

struct Draft {
    editor: SceneEditor,
    selected: Option<SceneItemId>,
    deleting: Option<SceneId>,
    loading: Option<still::Loading>,
    caption: caption::Captions,
    texture: Option<egui::TextureHandle>,
    error: Option<String>,
}

impl Workspace {
    pub(super) fn toggle(&mut self, ui: &mut Ui) {
        if ui
            .selectable_label(self.open, "Studio draft")
            .on_hover_text("Edit a scene and apply a snapshot over the selected screen or window.")
            .clicked()
        {
            self.open = !self.open;
        }
    }

    pub(super) fn show(&mut self, ui: &mut Ui, control: Option<&studio_recorder::Control>) {
        if !self.open
            && let Some(draft) = &mut self.draft
        {
            draft.deleting = None;
        }
        if self.open {
            self.draft.get_or_insert_with(Draft::new).show(ui, control);
        }
    }
}

impl Draft {
    fn new() -> Self {
        let mut project = ProjectDraft {
            canvas: Canvas::new(320, 180),
            scenes: vec![SceneDraft {
                source: SourceId(0),
                name: "Scene 1".into(),
                custom_canvas: None,
                items: vec![],
            }],
            sources: vec![DraftSource {
                name: Some("Scene 1".into()),
                kind: SourceKind::Scene(SceneId(0)),
            }],
            order: vec![SceneId(0)],
            ..Default::default()
        };
        for (name, rgba, w, h) in COLORS {
            project.sources.push(DraftSource {
                name: Some(name.into()),
                kind: SourceKind::Color(SolidColor {
                    size: Canvas::new(w, h).unwrap(),
                    rgba,
                }),
            });
        }
        Self {
            editor: SceneEditor::new(project, 0).unwrap(),
            selected: None,
            deleting: None,
            loading: None,
            caption: Default::default(),
            texture: None,
            error: None,
        }
    }

    fn show(&mut self, ui: &mut Ui, control: Option<&studio_recorder::Control>) {
        ui.group(|ui| {
            ui.strong("Studio draft");
            if let Some(control) = control {
                ui.horizontal_wrapped(|ui| {
                    let ready = self.deleting.is_none()
                        && self.loading.is_none()
                        && !self.caption.editing();
                    let apply = ui
                        .add_enabled(ready, egui::Button::new("Apply overlay"))
                        .on_hover_text(
                            "Put this snapshot on the preview and recording immediately.",
                        )
                        .clicked();
                    let fade = ui
                        .add_enabled(ready, egui::Button::new("Fade to draft"))
                        .on_hover_text("Blend into this snapshot over 300 ms.")
                        .clicked();
                    if apply || fade {
                        let applied =
                            self.editor
                                .snapshot()
                                .render_reference()
                                .ok()
                                .is_some_and(|frame| {
                                    if fade {
                                        control.fade_overlay(&frame.pixels)
                                    } else {
                                        control.apply_overlay(&frame.pixels)
                                    }
                                    .is_ok()
                                });
                        self.error = (!applied).then(|| {
                            "Add a visible layer before applying. Output unchanged.".into()
                        });
                    }
                    let active = control.overlay_active();
                    if ui
                        .add_enabled(active, egui::Button::new("Fade out"))
                        .clicked()
                    {
                        control.fade_out_overlay();
                        self.error = None;
                    }
                    if ui
                        .add_enabled(active, egui::Button::new("Clear overlay"))
                        .clicked()
                    {
                        control.clear_overlay();
                        self.error = None;
                    }
                });
                ui.label(if control.overlay_fading() {
                    "Fading over 300 ms. Clear overlay immediately reveals the source."
                } else if control.overlay_active() {
                    "Snapshot on preview and recording. Apply or fade to update it."
                } else {
                    "Draft only. Apply or fade to include it in preview and recording."
                });
            } else {
                ui.label("Select a source to apply an overlay. Drafts close with Lite.");
            }
            let before = self.editor.snapshot();
            if self.caption.editing() {
                self.caption_controls(ui);
            } else {
                ui.add_enabled_ui(self.loading.is_none(), |ui| self.scenes(ui));
                if self.deleting.is_none() {
                    self.image_drop(ui);
                    self.caption_controls(ui);
                    self.layers(ui);
                }
            }
            let current = self.editor.snapshot();
            if !std::sync::Arc::ptr_eq(&before, &current) {
                self.texture = None;
                self.error = None;
            }
            if self.texture.is_none() && self.error.is_none() {
                match current.render_reference() {
                    Ok(frame) => {
                        let image = egui::ColorImage::from_rgba_unmultiplied(
                            [320, 180],
                            frame.pixels.as_flattened(),
                        );
                        self.texture = Some(ui.ctx().load_texture(
                            "studio-draft",
                            image,
                            egui::TextureOptions::NEAREST,
                        ));
                    }
                    Err(_) => {
                        self.error =
                            Some("Could not render the draft. Remove a layer and retry.".into());
                    }
                }
            }
            if let Some(message) = &self.error {
                ui.label(message);
            }
            if let Some(texture) = &self.texture {
                let width = ui.available_width().min(320.);
                let (rect, _) = ui
                    .allocate_exact_size(egui::vec2(width, width * 9. / 16.), egui::Sense::hover());
                ui.painter()
                    .rect_filled(rect, 0, egui::Color32::from_gray(15));
                egui::Image::new(texture).paint_at(ui, rect);
            }
        });
    }

    fn scenes(&mut self, ui: &mut Ui) {
        let mut switch = None;
        ui.horizontal_wrapped(|ui| {
            let current = self.editor.snapshot().root().scene;
            let draft = self.editor.draft();
            for (i, &id) in draft.order.iter().enumerate() {
                if ui
                    .selectable_label(current == id, &draft.scenes[id.0].name)
                    .clicked()
                {
                    switch = Some(i);
                }
            }
        });
        ui.horizontal_wrapped(|ui| {
            let id = self.editor.snapshot().root().scene;
            let project = self.editor.draft();
            if self.deleting == Some(id) {
                ui.label(format!(
                    "Delete {} and all its layers?",
                    project.scenes[id.0].name
                ));
                if ui.button("Cancel").clicked() {
                    self.deleting = None;
                } else if ui.button("Confirm delete").clicked() {
                    self.deleting = None;
                    let sources: Vec<_> = project.scenes[id.0]
                        .items
                        .iter()
                        .filter_map(|i| i.source)
                        .filter(|&s| project.images.get(s).is_some())
                        .collect();
                    if self.editor.remove_active().is_ok() {
                        for source in sources {
                            if self.editor.release_unused_image(source) {
                                self.caption.forget(source);
                            }
                        }
                        self.selected = None;
                    } else {
                        self.error = Some(
                            "Could not delete this scene. Check for shared scene references."
                                .into(),
                        );
                    }
                }
                return;
            }
            let name = format!("Scene {}", project.scenes.len() + 1);
            let change = if ui.button("New scene").clicked() {
                Some(self.editor.add_scene(name))
            } else if ui.button("Duplicate scene").clicked() {
                Some(self.editor.duplicate_active(name))
            } else {
                None
            };
            if ui
                .add_enabled(
                    self.editor.draft().order.len() > 1,
                    egui::Button::new("Delete scene"),
                )
                .on_disabled_hover_text("Keep at least one scene.")
                .clicked()
            {
                self.deleting = Some(id);
            }
            if let Some(result) = change {
                if result.is_ok() {
                    switch = Some(self.editor.draft().order.len() - 1);
                } else {
                    self.error = Some("Could not add the scene.".into());
                }
            }
        });
        if let Some(i) = switch {
            self.deleting = None;
            if self.editor.cut_to(i).is_ok() {
                self.selected = None;
            } else {
                self.error = Some("Could not switch scenes.".into());
            }
        }
    }

    fn layers(&mut self, ui: &mut Ui) {
        let scene = self.editor.snapshot().root().scene;
        ui.horizontal_wrapped(|ui| {
            ui.label("Add");
            for (i, (name, ..)) in COLORS.iter().enumerate() {
                if ui.button(*name).clicked() {
                    match self.editor.place_source(scene, SourceId(i + 1)) {
                        Ok(id) => self.selected = Some(id),
                        Err(_) => self.error = Some("Could not place the source.".into()),
                    }
                }
            }
        });
        let draft = self.editor.draft();
        let items = &draft.scenes[scene.0].items;
        ui.horizontal_wrapped(|ui| {
            for layer in items.iter().rev() {
                let name = layer
                    .source
                    .and_then(|s| draft.sources[s.0].name.as_deref())
                    .unwrap_or("Layer");
                let hidden = if layer.visible { "" } else { " (hidden)" };
                if ui
                    .selectable_label(
                        self.selected == Some(layer.id),
                        format!("{name} #{}{hidden}", layer.id.0 + 1),
                    )
                    .clicked()
                {
                    self.selected = Some(layer.id);
                }
            }
        });
        let Some((index, item)) = items
            .iter()
            .enumerate()
            .find(|(_, item)| Some(item.id) == self.selected)
        else {
            return;
        };
        let id = item.id;
        let mut edit = LayerEdit::default();
        let mut remove = false;
        ui.horizontal_wrapped(|ui| {
            if ui
                .button(if item.locked { "Unlock" } else { "Lock" })
                .clicked()
            {
                edit.locked = Some(!item.locked);
            }
            ui.add_enabled_ui(!item.locked, |ui| {
                if ui
                    .button(if item.visible { "Hide" } else { "Show" })
                    .clicked()
                {
                    edit.visible = Some(!item.visible);
                }
                if ui
                    .add_enabled(index + 1 < items.len(), egui::Button::new("Raise"))
                    .clicked()
                {
                    edit.position = Some(index + 1);
                }
                if ui
                    .add_enabled(index > 0, egui::Button::new("Lower"))
                    .clicked()
                {
                    edit.position = Some(index - 1);
                }
                self.caption
                    .edit_button(ui, id, item.source, self.loading.is_none());
                remove = ui.button("Remove").clicked();
            });
        });
        let source = item.source;
        let size = source.and_then(|id| match &draft.sources[id.0].kind {
            SourceKind::Color(color) => Some(color.size),
            SourceKind::Image { .. } => draft.images.get(id).map(|image| image.size()),
            _ => None,
        });
        if !item.locked
            && let LayerLayout::Placed(transform) = item.layout
            && let Some(size) = size
        {
            let changes = ui
                .push_id(id.0, |ui| {
                    transform::controls(ui, size, transform, item.opacity)
                })
                .inner;
            edit.transform = changes.transform;
            edit.opacity = changes.opacity;
        }
        let result = if remove {
            self.editor.remove_layer(scene, id).map(|()| {
                if let Some(id) = source
                    && self.editor.release_unused_image(id)
                {
                    self.caption.forget(id);
                }
                self.selected = None;
            })
        } else if edit != LayerEdit::default() {
            self.editor.edit(scene, id, edit)
        } else {
            return;
        };
        if result.is_err() {
            self.error = Some("Could not apply the layer change.".into());
        }
    }
}

#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
pub(super) mod live;

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn studio_draft_edits_are_local_and_survive_returning_to_lite() {
        let mut app = crate::Desktop::new(false);
        let ctx = egui::Context::default();
        let signal = studio_recorder::Control::with_preview();
        let draw = |app: &mut crate::Desktop, events| {
            let screen = egui::Rect::from_min_size(egui::Pos2::ZERO, egui::vec2(510., 750.));
            let mut output = ctx.run_ui(
                egui::RawInput {
                    screen_rect: Some(screen),
                    events,
                    ..Default::default()
                },
                |ui| {
                    app.studio.toggle(ui);
                    app.studio.show(ui, Some(&signal));
                },
            );
            output.textures_delta.clear();
            assert!(output.platform_output.commands.is_empty());
            output.shapes
        };
        let click = |app: &mut crate::Desktop, label: &str| {
            let pos = draw(app, vec![])
                .into_iter()
                .find_map(|s| match s.shape {
                    egui::Shape::Text(t) if t.galley.text() == label => {
                        Some(t.visual_bounding_rect().center())
                    }
                    _ => None,
                })
                .expect(label);
            let button = |pressed| egui::Event::PointerButton {
                pos,
                button: egui::PointerButton::Primary,
                pressed,
                modifiers: egui::Modifiers::NONE,
            };
            draw(app, vec![egui::Event::PointerMoved(pos), button(true)]);
            draw(app, vec![button(false)]);
        };
        let mode = app.recorder.mode();
        draw(&mut app, vec![]);
        assert!(app.studio.draft.is_none());
        for label in [
            "Studio draft",
            "Navy",
            "Mint",
            "Coral",
            "Lower",
            "Lock",
            "Unlock",
            "Duplicate scene",
            "Mint #6",
            "Hide",
        ] {
            click(&mut app, label);
        }
        let current = |app: &crate::Desktop| app.studio.draft.as_ref().unwrap().editor.snapshot();
        let pixels = |app: &crate::Desktop| current(app).render_reference().unwrap().pixels;
        assert_eq!(pixels(&app)[0], COLORS[2].1);
        assert!(!signal.overlay_active());
        click(&mut app, "Apply overlay");
        assert!(signal.overlay_active());
        click(&mut app, "Fade out");
        assert!(signal.overlay_fading());
        click(&mut app, "Fade to draft");
        assert!(signal.overlay_fading());
        click(&mut app, "Apply overlay");
        assert!(signal.overlay_active() && !signal.overlay_fading());
        let copy = current(&app);
        click(&mut app, "Studio draft");
        assert!(!app.studio.open);
        click(&mut app, "Studio draft");
        assert!(std::sync::Arc::ptr_eq(&copy, &current(&app)));
        click(&mut app, "Scene 1");
        assert_eq!(pixels(&app)[0], COLORS[1].1);
        click(&mut app, "New scene");
        assert!(current(&app).root().commands.is_empty());
        click(&mut app, "Apply overlay");
        assert!(signal.overlay_active());
        assert!(app.studio.draft.as_ref().unwrap().error.is_some());
        click(&mut app, "Clear overlay");
        assert!(!signal.overlay_active());
        assert!(app.studio.draft.as_ref().unwrap().error.is_none());
        click(&mut app, "Coral");
        click(&mut app, "Center");
        assert_eq!(pixels(&app)[0], [0; 4]);
        assert_eq!(pixels(&app)[90 * 320 + 128], COLORS[2].1);
        click(&mut app, "Rotate 90°");
        assert_eq!(pixels(&app)[90 * 320 + 128], [0; 4]);
        assert_eq!(pixels(&app)[58 * 320 + 160], COLORS[2].1);
        click(&mut app, "Reset layer");
        assert_eq!(pixels(&app)[0], COLORS[2].1);
        click(&mut app, "Remove");
        assert!(current(&app).root().commands.is_empty());
        let empty = current(&app);
        click(&mut app, "Delete scene");
        click(&mut app, "Cancel");
        assert!(std::sync::Arc::ptr_eq(&empty, &current(&app)));
        click(&mut app, "Delete scene");
        click(&mut app, "Scene 2");
        assert!(app.studio.draft.as_ref().unwrap().deleting.is_none());
        click(&mut app, "Delete scene");
        click(&mut app, "Confirm delete");
        assert_eq!(current(&app).root().scene, SceneId(2));
        click(&mut app, "New scene");
        click(&mut app, "Scene 4");
        assert_eq!(current(&app).root().scene, SceneId(3));
        for _ in 0..2 {
            click(&mut app, "Delete scene");
            click(&mut app, "Confirm delete");
        }
        click(&mut app, "Delete scene");
        assert!(app.studio.draft.as_ref().unwrap().deleting.is_none());
        assert_eq!(pixels(&app)[0], COLORS[1].1);
        assert!(app.recorder.control().is_none());
        assert_eq!(app.recorder.mode(), mode);
    }
}
