//! Turn a short label into one straight-alpha still on explicit insertion or update.
//! Use the same font fallback as the editor. Never sample the screen or
//! copy a text field, selection highlight, caret or other widget.
use super::{Canvas, Draft, SceneItemId, SourceId, Ui, egui};
use studio_core::scene::{EditError, GeometryError, StaticImage};

const MAX_CHARS: usize = 256;
const LIMIT: &str = "Text does not fit. Use a smaller size or fewer lines.";

#[derive(Clone)]
struct Caption {
    text: String,
    size: u32,
    shadow: bool,
}

impl Default for Caption {
    fn default() -> Self {
        Self {
            text: String::new(),
            size: 20,
            shadow: true,
        }
    }
}

#[derive(Default)]
pub(super) struct Captions {
    new: Caption,
    // Only this temporary editor holds the wording. Program snapshots
    // and layer names contain no editable text or font information.
    saved: std::collections::HashMap<SourceId, Caption>,
    editing: Option<(SceneItemId, SourceId, Caption)>,
}

impl Captions {
    #[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
    pub(super) fn updated(&self, source: SourceId, text: &str) -> bool {
        !self.editing()
            && self
                .saved
                .get(&source)
                .is_some_and(|c| c.text == text && c.shadow)
    }

    pub(super) fn editing(&self) -> bool {
        self.editing.is_some()
    }

    pub(super) fn forget(&mut self, source: SourceId) {
        self.saved.remove(&source);
    }

    pub(super) fn edit_button(
        &mut self,
        ui: &mut Ui,
        id: SceneItemId,
        source: Option<SourceId>,
        ready: bool,
    ) {
        if let Some(source) = source
            && let Some(caption) = self.saved.get(&source)
            && ui
                .add_enabled(ready, egui::Button::new("Edit text"))
                .on_hover_text("Change only this layer. Other scenes keep their text.")
                .clicked()
        {
            self.editing = Some((id, source, caption.clone()));
        }
    }
}

impl Draft {
    pub(super) fn caption_controls(&mut self, ui: &mut Ui) {
        if let Some((id, _, text)) = &mut self.caption.editing {
            ui.label(format!("Editing Text #{}", id.0 + 1));
            let (update, cancel) = ui
                .push_id(("caption", id.0), |ui| {
                    let update = text.controls(ui, "Update text", true);
                    (update, ui.button("Cancel edit").clicked())
                })
                .inner;
            if cancel {
                self.caption.editing = None;
                self.error = None;
            } else if update {
                self.error = self.update_caption(ui.ctx()).err().map(String::from);
            }
            return;
        }
        ui.collapsing("Text layer", |ui| {
            if self
                .caption
                .new
                .controls(ui, "Add text", self.loading.is_none())
            {
                self.error = self.add_caption(ui.ctx()).err().map(String::from);
            }
        });
    }

    fn add_caption(&mut self, ctx: &egui::Context) -> Result<(), &'static str> {
        let scene = self.editor.snapshot().root().scene;
        let image = self.caption.new.render(ctx)?;
        let id = self
            .editor
            .place_caption(scene, image)
            .map_err(|_| "Could not add text. Check the image budget.")?;
        let layer = self.editor.draft().scenes[scene.0]
            .items
            .last()
            .expect("new top layer");
        let source = layer.source.expect("bound caption");
        self.caption.saved.insert(source, self.caption.new.clone());
        self.caption.new.text.clear();
        self.selected = Some(id);
        Ok(())
    }

    fn update_caption(&mut self, ctx: &egui::Context) -> Result<(), &'static str> {
        let (id, source, caption) = self.caption.editing.as_ref().expect("editing caption");
        let scene = self.editor.snapshot().root().scene;
        let image = caption.render(ctx)?;
        let binding = self.editor.replace_caption(scene, *id, *source, image).map_err(|e| match e {
            EditError::Geometry(GeometryError::EmptyCrop) => "The current crop would hide all the text. Cancel and reduce the crop, or enter longer text.",
            EditError::Image(_) => "Could not update text. Check the image budget.",
            _ => "Could not update this text layer. Cancel and select it again.",
        })?;
        self.caption.saved.insert(binding, caption.clone());
        self.caption.editing = None;
        Ok(())
    }
}

impl Caption {
    fn controls(&mut self, ui: &mut Ui, label: &str, ready: bool) -> bool {
        let field = egui::TextEdit::multiline(&mut self.text)
            .desired_width(ui.available_width())
            .desired_rows(2)
            .char_limit(MAX_CHARS)
            .hint_text("Title or caption");
        ui.add(field);
        ui.horizontal_wrapped(|ui| {
            let size = egui::DragValue::new(&mut self.size)
                .range(10..=56)
                .suffix(" px");
            ui.add(size);
            ui.checkbox(&mut self.shadow, "Shadow");
            ui.add_enabled(
                ready && !self.text.trim().is_empty(),
                egui::Button::new(label),
            )
            .on_hover_text("Update the draft. Apply or fade to show it on the recording.")
            .clicked()
        })
        .inner
    }
}

impl Caption {
    fn render(&self, ctx: &egui::Context) -> Result<StaticImage, &'static str> {
        let text = self.text.trim();
        if text.is_empty() || text.chars().count() > MAX_CHARS {
            return Err("Enter up to 256 characters.");
        }
        // Font sizes, wrap width and the output texture all use draft pixels,
        // independently of desktop scaling. Only copy the atlas on an explicit change.
        let ppp = ctx.pixels_per_point();
        let font = egui::FontId::proportional(self.size as f32 / ppp);
        let (galley, atlas) = ctx.fonts_mut(|fonts| {
            if !text
                .chars()
                .all(|c| c.is_whitespace() || fonts.has_glyph(&font, c))
            {
                return Err("A character is missing. Check the installed fonts and try again.");
            }
            let galley = fonts.layout(text.to_owned(), font, egui::Color32::WHITE, 310.0 / ppp);
            let [w, h] = fonts.font_image_resolution();
            if w.saturating_mul(h) > 4 * 1024 * 1024 {
                return Err("Font texture too large. Try again after restarting Lite.");
            }
            Ok((galley, fonts.image()))
        })?;
        // Use the ink bounds, including negative side bearings and descenders.
        let mut glyphs = Vec::new();
        let mut min = [i32::MAX; 2];
        let mut max = [i32::MIN; 2];
        for row in &galley.rows {
            for glyph in &row.glyphs {
                let uv = glyph.uv_rect;
                if uv.is_nothing() {
                    continue;
                }
                let point = (glyph.pos + row.pos.to_vec2() + uv.offset) * ppp;
                let start = [point.x.round() as i32, point.y.round() as i32];
                for i in 0..2 {
                    if uv.min[i] >= uv.max[i] || usize::from(uv.max[i]) > atlas.resolution()[i] {
                        return Err("Missing glyph pixels. Try again.");
                    }
                    min[i] = min[i].min(start[i]);
                    max[i] = max[i].max(start[i] + i32::from(uv.max[i] - uv.min[i]));
                }
                glyphs.push((start, uv));
            }
        }
        if glyphs.is_empty() {
            return Err("Enter visible text.");
        }
        let margin = usize::from(self.shadow);
        let [w, h] = [0, 1].map(|i| (max[i] - min[i]) as usize + margin);
        if w > 320 || h > 180 {
            return Err(LIMIT);
        }
        let mut ink = vec![0_u8; w * h];
        for ([x, y], uv) in glyphs {
            for (dy, v) in (uv.min[1]..uv.max[1]).enumerate() {
                for (dx, u) in (uv.min[0]..uv.max[0]).enumerate() {
                    let i = ((y - min[1]) as usize + dy) * w + (x - min[0]) as usize + dx;
                    let a = atlas[(usize::from(u), usize::from(v))].a();
                    ink[i] = ink[i].max(a);
                }
            }
        }
        let pixels = ink
            .iter()
            .enumerate()
            .map(|(i, &a)| {
                let shadow = if self.shadow && i >= w && !i.is_multiple_of(w) {
                    u32::from(ink[i - w - 1]) * 3 / 4
                } else {
                    0
                };
                // White foreground over a black shadow, straight RGBA for the scene.
                let alpha = u32::from(a) + (shadow * (255 - u32::from(a)) + 127) / 255;
                if alpha == 0 {
                    return [0; 4];
                }
                let gray = ((255 * u32::from(a) + alpha / 2) / alpha) as u8;
                [gray, gray, gray, alpha as u8]
            })
            .collect();
        StaticImage::new(Canvas::new(w as u32, h as u32).ok_or(LIMIT)?, pixels).map_err(|_| LIMIT)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn render(text: &str, shadow: bool) -> Result<StaticImage, &'static str> {
        let ctx = egui::Context::default();
        crate::fonts::install(&ctx);
        let mut result = None;
        ctx.run_ui(egui::RawInput::default(), |ui| {
            result = Some(
                Caption {
                    text: text.into(),
                    shadow,
                    ..Default::default()
                }
                .render(ui.ctx()),
            );
        })
        .textures_delta
        .clear();
        result.unwrap()
    }

    #[test]
    fn caption_edit_keeps_copies_separate_and_rejects_invalid_updates() {
        let ctx = egui::Context::default();
        crate::fonts::install(&ctx);
        let mut draft = Draft::new();
        let mut ran = false;
        ctx.run_ui(Default::default(), |ui| {
            if ran {
                return;
            }
            ran = true;
            draft.caption.new.text = "First".into();
            draft.add_caption(ui.ctx()).unwrap();
            let first = draft.editor.snapshot();
            let source = draft.editor.draft().scenes[0].items[0].source.unwrap();
            draft.editor.duplicate_active("Copy".into()).unwrap();
            draft.editor.cut_to(1).unwrap();
            let copy = draft.editor.snapshot();
            let id = draft.editor.draft().scenes[1].items[0].id;
            draft.caption.editing = Some((id, source, draft.caption.saved[&source].clone()));
            draft.caption.editing.as_mut().unwrap().2.text = "X\n".repeat(20);
            assert!(draft.update_caption(&ctx).is_err());
            assert!(std::sync::Arc::ptr_eq(&copy, &draft.editor.snapshot()));
            let text = &mut draft.caption.editing.as_mut().unwrap().2;
            text.text = "Replacement".into();
            text.shadow = false;
            text.size = 24;
            draft.update_caption(&ctx).unwrap();
            assert!(!draft.caption.editing());
            let layer = &draft.editor.draft().scenes[1].items[0];
            let new = layer.source.unwrap();
            assert_ne!(new, source);
            assert_eq!(id, layer.id);
            assert_eq!(draft.caption.saved[&source].text, "First");
            assert_eq!(draft.caption.saved[&new].text, "Replacement");
            assert_eq!(draft.caption.saved[&new].size, 24);
            assert!(!draft.caption.saved[&new].shadow);
            assert_eq!(
                draft.editor.draft().sources[new.0].name.as_deref(),
                Some("Text")
            );
            assert_ne!(
                first.render_reference().unwrap().pixels,
                draft.editor.snapshot().render_reference().unwrap().pixels
            );
            draft.editor.cut_to(0).unwrap();
            assert_eq!(
                first.render_reference().unwrap().pixels,
                draft.editor.snapshot().render_reference().unwrap().pixels
            );
        })
        .textures_delta
        .clear();
        assert!(ran);
    }

    #[test]
    fn multiline_text_has_antialiasing_and_optional_shadow() {
        let plain = render("Studio", false).unwrap();
        let shadow = render("Studio", true).unwrap();
        let lines = render("Studio\nStudio", true).unwrap();
        let wrapped = render("Studio Studio Studio Studio Studio Studio Studio", true).unwrap();
        assert!(lines.size().height > shadow.size().height);
        assert!(wrapped.size().height > shadow.size().height);
        assert!(
            plain
                .pixels()
                .iter()
                .any(|p| p[0] == 255 && (1..255).contains(&p[3]))
        );
        assert!(shadow.pixels().iter().any(|p| p[0] == 0 && p[3] > 0));
        assert_eq!(plain.size().width.get() + 1, shadow.size().width.get());
        let mut draft = Draft::new();
        let scene = draft.editor.snapshot().root().scene;
        let id = draft.editor.place_caption(scene, lines).unwrap();
        let snapshot = draft.editor.snapshot();
        draft.editor.remove_layer(scene, id).unwrap();
        assert!(
            snapshot
                .render_reference()
                .unwrap()
                .pixels
                .iter()
                .any(|p| p[3] > 0)
        );
        assert!(draft.editor.snapshot().root().commands.is_empty());
    }

    #[test]
    fn empty_oversized_and_missing_text_cannot_create_a_partial_layer() {
        for text in ["  \n", &"a".repeat(257), &"abc\n".repeat(18), "\u{10ffff}"] {
            assert!(render(text, true).is_err());
        }
    }

    #[test]
    fn traditional_chinese_uses_installed_glyphs_when_required() {
        if std::env::var_os("RUSTSTUDIO_REQUIRE_TC_FONT").is_some() {
            let image = render("繁體中文\n錄影測試", true).unwrap();
            assert!(image.pixels().iter().filter(|p| p[3] > 0).count() > 100);
        }
    }
}
