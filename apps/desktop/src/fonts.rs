//! Use the host's fonts for missing glyphs in paths, picker errors and device names.
use eframe::egui::{Context, FallbackRequest, FontInsert, FontProvider};
use egui_system_font_provider::SystemFontProvider;
use std::sync::{Arc, OnceLock};

#[derive(Default)]
struct Fallback(OnceLock<SystemFontProvider>);

impl FontProvider for Fallback {
    fn font_for(&self, request: &FallbackRequest<'_>) -> Option<FontInsert> {
        // Creating the provider starts a system font scan. A session that only
        // displays built-in glyphs should never need the scan or its worker.
        self.0
            .get_or_init(SystemFontProvider::new)
            .font_for(request)
    }
}

pub(super) fn install(ctx: &Context) {
    ctx.add_font_provider(Arc::new(Fallback::default()));
}

/// Check the actual folder editor after recovery or a settings reload.
#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
pub(super) fn check_destination(ctx: &Context, frame: &eframe::egui::FullOutput, expected: &str) {
    let label = frame
        .shapes
        .iter()
        .find_map(|shape| match &shape.shape {
            eframe::egui::Shape::Text(t)
                if t.galley.text() == expected
                    && shape.clip_rect.intersects(t.visual_bounding_rect()) =>
            {
                Some(t)
            }
            _ => None,
        })
        .expect("missing destination in Save in");
    if std::env::var_os("RUSTSTUDIO_REQUIRE_TC_FONT").is_some() {
        let font = &label.galley.job.sections[0].format.font_id;
        assert!(ctx.fonts_mut(|fonts| fonts.has_glyphs(font, expected)));
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Desktop, draw};
    use eframe::egui::{FontId, RawInput};

    #[test]
    fn built_in_labels_do_not_start_system_font_discovery() {
        let ctx = Context::default();
        let fallback = Arc::new(Fallback::default());
        ctx.add_font_provider(fallback.clone());
        let mut app = Desktop::new(false);
        app.folder = "Recordings".into();
        draw(&ctx, &mut app, None, false);
        draw(&ctx, &mut app, None, false);
        assert!(fallback.0.get().is_none());
    }

    #[test]
    fn traditional_chinese_folder_names_use_installed_glyphs() {
        let ctx = Context::default();
        let fallback = Arc::new(Fallback::default());
        ctx.add_font_provider(fallback.clone());
        let path = "錄影資料夾/螢幕擷取/教學 測試";
        let mut app = Desktop::new(false);
        app.folder = path.into();
        draw(&ctx, &mut app, None, false);
        assert_eq!(app.folder, path);
        assert!(fallback.0.get().is_some());
        let mut frame = ctx.run_ui(RawInput::default(), |ui| {
            for id in [FontId::proportional(14.0), FontId::monospace(14.0)] {
                let missing = ui.fonts_mut(|fonts| {
                    path.chars()
                        .filter(|&ch| !fonts.has_glyph(&id, ch))
                        .collect::<String>()
                });
                if std::env::var_os("RUSTSTUDIO_REQUIRE_TC_FONT").is_some() {
                    assert!(
                        missing.is_empty(),
                        "missing glyphs in {}: {missing}",
                        id.family
                    );
                }
            }
            ui.label(path);
            ui.monospace(path);
        });
        frame.textures_delta.clear();
    }
}
