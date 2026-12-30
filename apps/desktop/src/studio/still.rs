//! One explicit file drop at a time, decoded off the UI and recorder threads.
use super::{Draft, SceneId, Ui};
use std::{path::PathBuf, thread, time::Duration};
use studio_core::scene::{MAX_BOUND_PIXELS, StaticImage};

pub(super) struct Loading {
    scene: SceneId,
    worker: thread::JoinHandle<Result<StaticImage, &'static str>>,
}

impl Draft {
    fn start_image(&mut self, path: PathBuf) -> Result<(), &'static str> {
        let remaining = MAX_BOUND_PIXELS - self.editor.draft().images.pixel_count();
        if remaining == 0 {
            return Err("Image budget full. Remove an image first.");
        }
        let worker = thread::Builder::new()
            .name("studio-image".into())
            .spawn(move || {
                let mut budget = 16 << 20;
                studio_recorder::still::load(&path, &mut budget, remaining)
            })
            .map_err(|_| "Could not start the image decoder.")?;
        self.loading = Some(Loading {
            scene: self.editor.snapshot().root().scene,
            worker,
        });
        Ok(())
    }

    fn finish_image(&mut self, load: Loading) -> Result<(), &'static str> {
        let image = load
            .worker
            .join()
            .map_err(|_| "Could not load this image.")??;
        let id = self
            .editor
            .place_image(load.scene, image)
            .map_err(|_| "Could not add the image to the original scene.")?;
        self.selected = Some(id);
        Ok(())
    }

    pub(super) fn image_drop(&mut self, ui: &mut Ui) {
        let files = ui
            .ctx()
            .input_mut(|input| std::mem::take(&mut input.raw.dropped_files));
        if self.loading.is_none() && !files.is_empty() {
            let result = match files.as_slice() {
                [file] if file.path().is_absolute() => self.start_image(file.path().to_owned()),
                _ => Err("Drop one local PNG or JPEG file at a time."),
            };
            self.error = result.err().map(String::from);
        }
        if self
            .loading
            .as_ref()
            .is_some_and(|load| load.worker.is_finished())
            && let Some(load) = self.loading.take()
        {
            self.error = self.finish_image(load).err().map(String::from);
        }
        if self.loading.is_some() {
            ui.label("Loading image…");
            ui.ctx().request_repaint_after(Duration::from_millis(50));
        } else {
            ui.label("Drop one PNG or JPEG here to add a layer.")
                .on_hover_text("Local file up to 16 MiB. Draft limit 16 megapixels. Images stay in memory until removed or you exit.");
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use eframe::egui;
    use std::sync::Arc;

    #[derive(Debug)]
    struct File(PathBuf);

    impl egui::DroppedFile for File {
        fn path(&self) -> &std::path::Path {
            &self.0
        }

        fn bytes(&self) -> Result<Vec<u8>, String> {
            panic!("expected bounded local file reader")
        }
    }

    #[test]
    fn dropped_png_keeps_alpha_and_does_not_publish_or_store_its_path() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("圖章.png");
        std::fs::write(
            &path,
            [
                137, 80, 78, 71, 13, 10, 26, 10, 0, 0, 0, 13, 73, 72, 68, 82, 0, 0, 0, 1, 0, 0, 0,
                1, 8, 6, 0, 0, 0, 31, 21, 196, 137, 0, 0, 0, 13, 73, 68, 65, 84, 120, 156, 99, 248,
                207, 192, 208, 0, 0, 4, 129, 1, 128, 44, 85, 206, 176, 0, 0, 0, 0, 73, 69, 78, 68,
                174, 66, 96, 130,
            ],
        )
        .unwrap();
        let ctx = egui::Context::default();
        let mut draft = Draft::new();
        let signal = studio_recorder::Control::with_preview();
        let mut input = egui::RawInput::default();
        input.dropped_files.push(Arc::new(File(path.clone())));
        ctx.run_ui(input, |ui| draft.show(ui, Some(&signal)))
            .textures_delta
            .clear();
        if let Some(load) = draft.loading.take() {
            draft.finish_image(load).unwrap();
        }
        let plan = draft.editor.snapshot();
        assert_eq!(plan.render_reference().unwrap().pixels[0], [255, 0, 0, 128]);
        let image = draft.editor.draft().sources.last().unwrap();
        assert_eq!(image.name.as_deref(), Some("Image"));
        assert!(!signal.overlay_active());
        std::fs::write(&path, b"invalid").unwrap();
        draft.start_image(path).unwrap();
        let load = draft.loading.take().unwrap();
        assert!(draft.finish_image(load).is_err());
        assert!(Arc::ptr_eq(&plan, &draft.editor.snapshot()));
        assert_eq!(draft.editor.draft().images.pixel_count(), 1);
    }

    #[test]
    fn multiple_drops_leave_the_draft_untouched() {
        let mut draft = Draft::new();
        let plan = draft.editor.snapshot();
        let input = egui::RawInput {
            dropped_files: vec![Arc::new(File(PathBuf::new())) as egui::DroppedFileHandle; 2],
            ..Default::default()
        };
        egui::Context::default()
            .run_ui(input, |ui| draft.show(ui, None))
            .textures_delta
            .clear();
        assert!(draft.error.is_some());
        assert!(draft.loading.is_none());
        assert!(Arc::ptr_eq(&plan, &draft.editor.snapshot()));
    }
}
