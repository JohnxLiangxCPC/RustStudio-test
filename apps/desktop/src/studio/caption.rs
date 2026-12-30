//! Turn a short label into one straight-alpha still on explicit insertion.
//! Use the same font fallback as the editor. Never sample the screen or
//! copy a text field, selection highlight, caret or other widget.
use super::{Canvas, Draft, Ui, egui};
use studio_core::scene::StaticImage;

const MAX_CHARS: usize = 256;
const LIMIT: &str = "Text does not fit. Use a smaller size or fewer lines.";

pub(super) struct Caption {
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

impl Draft {
    pub(super) fn caption_controls(&mut self, ui: &mut Ui) {
        ui.collapsing("Text layer", |ui| {
            let caption = &mut self.caption;
            let field = egui::TextEdit::multiline(&mut caption.text)
                .desired_width(ui.available_width())
                .desired_rows(2)
                .char_limit(MAX_CHARS)
                .hint_text("Title or caption");
            ui.add(field);
            let add = ui.horizontal_wrapped(|ui| {
                let size = egui::DragValue::new(&mut caption.size)
                    .range(10..=56)
                    .suffix(" px");
                ui.add(size);
                ui.checkbox(&mut caption.shadow, "Shadow");
                let ready = self.loading.is_none() && !caption.text.trim().is_empty();
                ui.add_enabled(ready, egui::Button::new("Add text"))
                    .on_hover_text("Creates a static white text layer. Remove and add again to change the wording.")
                    .clicked()
            });
            if add.inner {
                let scene = self.editor.snapshot().root().scene;
                let placed = caption.render(ui.ctx()).and_then(|image| {
                    self.editor.place_caption(scene, image)
                        .map_err(|_| "Could not add text. Check the image budget.")
                });
                match placed {
                    Ok(id) => {
                        self.selected = Some(id);
                        caption.text.clear();
                    }
                    Err(error) => self.error = Some(error.into()),
                }
            }
        });
    }
}

impl Caption {
    fn render(&self, ctx: &egui::Context) -> Result<StaticImage, &'static str> {
        let text = self.text.trim();
        if text.is_empty() || text.chars().count() > MAX_CHARS {
            return Err("Enter up to 256 characters.");
        }
        // Font sizes, wrap width and the output texture all use draft pixels,
        // independently of desktop scaling. Only copy the atlas on insertion.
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
