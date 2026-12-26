//! Private PipeWire test only. Snapshot files while recording and compare
//! them after the worker joins. The production interface never reads them.
use super::{Desktop, State, egui, retry, segment_label};
use std::{fs, path::Path};

#[derive(Default)]
pub(super) struct Check {
    saw_zero: bool,
    files: Vec<Vec<u8>>,
}

impl Check {
    pub(super) fn ready(&self) -> bool {
        self.files.len() == 2
    }

    pub(super) fn observe(
        &mut self,
        ctx: &egui::Context,
        app: &mut Desktop,
        output: &egui::FullOutput,
    ) {
        if app.recorder.state() != State::Running {
            return;
        }
        let visible = |text: &str| {
            output.shapes.iter().any(|shape| {
                let egui::Shape::Text(label) = &shape.shape else {
                    return false;
                };
                label.galley.text() == text
                    && shape
                        .clip_rect
                        .contains(label.visual_bounding_rect().center())
            })
        };
        let count = (0..=2)
            .find(|&n| visible(&segment_label(n)))
            .expect("missing live MP4 count");
        assert_eq!(app.recorder.live_segments(), Some(count));
        assert!(count as usize >= self.files.len());
        if count == 0 {
            self.saw_zero = true;
            assert!(!visible("Copy folder path"));
            return;
        }
        assert!(self.saw_zero && visible("Copy folder path"));
        if count as usize == self.files.len() {
            return;
        }
        assert_eq!(count as usize, self.files.len() + 1);
        let path = app.recorder.published_folder().unwrap().to_owned();
        let file = fs::read(Path::new(&path).join(format!("{count:05}.mp4"))).unwrap();
        assert!(!file.is_empty());
        self.files.push(file);
        let click = retry::click_text(ctx, app, "Copy folder path");
        assert!(
            click
                .platform_output
                .commands
                .iter()
                .any(|cmd| matches!(cmd, egui::OutputCommand::CopyText(value) if value == &path))
        );
    }

    pub(super) fn verify(self, path: &Path) {
        assert!(self.ready());
        for (i, before) in self.files.into_iter().enumerate() {
            let after = fs::read(path.join(format!("{:05}.mp4", i + 1))).unwrap();
            assert!(before == after, "published file changed after stop");
        }
        assert!(path.join("00003.mp4").is_file());
        println!("Lite confirmed two unchanged MP4s before stop.");
    }
}
