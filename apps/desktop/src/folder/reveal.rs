//! One explicit file manager request at a time. Keep any failure attached to
//! its own take even if another recording finishes while the request is open.
use crate::{AMBER, session::Published};
use eframe::egui::{self, Id, RichText, Ui};
use std::{io, thread::JoinHandle, time::Duration};

#[cfg(any(
    windows,
    all(target_os = "macos", feature = "macos-recording"),
    all(target_os = "linux", feature = "linux-recording")
))]
use studio_platform::reveal_segment;

#[cfg(not(any(
    windows,
    all(target_os = "macos", feature = "macos-recording"),
    all(target_os = "linux", feature = "linux-recording")
)))]
fn reveal_segment(_: &std::path::Path, _: std::num::NonZeroU32) -> io::Result<()> {
    Err(io::ErrorKind::Unsupported.into())
}

#[derive(Default)]
pub(crate) struct Viewer {
    pending: Option<(Id, JoinHandle<io::Result<()>>)>,
    failed: Option<Id>,
}

impl Viewer {
    pub(crate) fn poll(&mut self, ctx: &egui::Context) {
        let Some((_, job)) = &self.pending else {
            return;
        };
        if !job.is_finished() {
            ctx.request_repaint_after(Duration::from_millis(100));
            return;
        }
        let (id, job) = self.pending.take().unwrap();
        if !matches!(job.join(), Ok(Ok(()))) {
            self.failed = Some(id);
        }
    }

    fn start(&mut self, id: Id, show: impl FnOnce() -> io::Result<()> + Send + 'static) {
        if self.pending.is_some() {
            return;
        }
        self.failed = None;
        match std::thread::Builder::new()
            .name("show-recording".into())
            .spawn(show)
        {
            Ok(job) => self.pending = Some((id, job)),
            Err(_) => self.failed = Some(id),
        }
    }

    pub(crate) fn button(&mut self, ui: &mut Ui, files: &Published, earlier: bool) {
        let label = if earlier {
            "Show earlier MP4"
        } else {
            "Show in folder"
        };
        self.show_button(ui, files, files.count, label, None);
    }

    pub(crate) fn input_gap(&mut self, ui: &mut Ui, files: &Published, earlier: bool) {
        let Some(gap) = files.input_gap.and_then(|gap| gap.span) else {
            return;
        };
        let time = crate::audio_report::audio_time(gap.start);
        let mut text = format!("Input gap  ·  {:05}.mp4 at {time}", gap.first);
        if gap.last != gap.first {
            text.push_str(&format!(" through {:05}.mp4", gap.last));
        }
        ui.add(egui::Label::new(RichText::new(text).size(12.0).color(AMBER)).wrap())
            .on_hover_text("Published part of the longest input gap. Time is local to the first affected MP4. The other input may still be audible.");
        let label = if earlier {
            "Show earlier gap file"
        } else {
            "Show gap file"
        };
        self.show_button(ui, files, gap.first, label, Some("gap"));
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    pub(crate) fn first_cut(&mut self, ui: &mut Ui, recorder: &crate::Recorder) {
        let Some(files) = recorder.saved_files() else {
            return;
        };
        if files.count.get() < 2 || files.folder.is_none() {
            return;
        }
        let tip = if recorder.saved_aac_preroll {
            "This file repeats three AAC packets (64 ms). Check the previous audio before sharing. MP4 edit lists specify how much to skip."
        } else {
            "Play this file alone. If the first sound is faint, try Include AAC preroll for the next recording."
        };
        self.show_button(
            ui,
            files,
            std::num::NonZeroU32::new(2).unwrap(),
            "Show 00002.mp4",
            Some("first-cut"),
        );
        ui.add(egui::Label::new(RichText::new(tip).size(12.0)).wrap());
        if recorder.saved_aac_preroll
            && let Some(range) = &recorder.saved_first_cut
        {
            let detail = format!(
                "Only if your decoder ignores MP4 edit lists, keep frames {}..{} of the full AAC decode (48 kHz stereo, zero-based, end excluded).",
                range.start, range.end
            );
            ui.add(egui::Label::new(RichText::new(detail).size(12.0)).wrap());
        }
    }

    fn show_button(
        &mut self,
        ui: &mut Ui,
        files: &Published,
        number: std::num::NonZeroU32,
        label: &str,
        role: Option<&str>,
    ) {
        let Some(folder) = files.folder.as_ref() else {
            return;
        };
        let file = Id::unique((folder, number));
        // Attach progress and failures to the action that started the request.
        let id = role.map_or(file, |role| file.with(role));
        let label = if self
            .pending
            .as_ref()
            .is_some_and(|(active, _)| *active == id)
        {
            "Locating…"
        } else {
            label
        };
        if ui
            .add_enabled(self.pending.is_none(), egui::Button::new(label))
            .on_hover_text(format!("Show {number:05}.mp4 in the file manager."))
            .clicked()
        {
            let folder = folder.clone();
            self.start(id, move || reveal_segment(&folder, number));
            ui.ctx().request_repaint();
        }
        if self.failed == Some(id) {
            ui.label(
                RichText::new("Could not show the MP4. Copy the folder path and check the file.")
                    .color(AMBER),
            );
        }
    }
}

#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
impl crate::Desktop {
    pub(crate) fn reveal_private(&mut self, ctx: &egui::Context, label: &str) {
        use std::time::Instant;

        let result = self.recorder.result.clone();
        assert!(self.viewer.pending.is_none());
        let click = crate::retry::click_text(ctx, self, label);
        assert!(click.platform_output.commands.is_empty());
        assert!(self.viewer.pending.is_some());
        let deadline = Instant::now() + Duration::from_secs(3);
        while self.viewer.pending.is_some() {
            assert!(Instant::now() < deadline);
            crate::draw(ctx, self, None, false);
            std::thread::sleep(Duration::from_millis(5));
        }
        assert!(self.viewer.failed.is_none());
        assert_eq!(self.recorder.result, result);
        assert!(self.recorder.control().is_none());
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{
        Desktop, draw,
        retry::click_text,
        session::{FailedTake, Published},
    };
    use std::{num::NonZeroU32, sync::mpsc, time::Instant};

    fn finish(viewer: &mut Viewer, ctx: &egui::Context) {
        let deadline = Instant::now() + Duration::from_secs(3);
        while viewer.pending.is_some() {
            assert!(Instant::now() < deadline);
            viewer.poll(ctx);
            std::thread::yield_now();
        }
    }

    #[test]
    fn one_request_at_a_time_and_retry_clears_the_notice() {
        let mut viewer = Viewer::default();
        let ctx = egui::Context::default();
        let id = Id::unique("first");
        let (tx, rx) = mpsc::channel();
        viewer.start(id, move || {
            rx.recv().unwrap();
            Err(io::ErrorKind::NotFound.into())
        });
        viewer.poll(&ctx);
        viewer.start(Id::unique("second"), || panic!("duplicate request"));
        assert_eq!(viewer.pending.as_ref().unwrap().0, id);
        tx.send(()).unwrap();
        finish(&mut viewer, &ctx);
        assert_eq!(viewer.failed, Some(id));
        viewer.start(id, || Ok(()));
        finish(&mut viewer, &ctx);
        assert!(viewer.failed.is_none());
    }

    #[test]
    fn clicks_target_the_finished_and_archived_takes_even_after_destination_edits() {
        let ctx = egui::Context::default();
        let mut app = Desktop::new(false);
        let root = tempfile::tempdir().unwrap();
        let current = root.path().join("錄影 +#%20");
        let earlier = root.path().join("previous");
        app.recorder.launch(current.clone(), [100; 2], |_| {
            Ok(studio_recorder::Outcome::Saved { segments: 2 })
        });
        let deadline = Instant::now() + Duration::from_secs(3);
        while app.recorder.control().is_some() {
            assert!(Instant::now() < deadline);
            app.recorder.poll();
            std::thread::yield_now();
        }
        app.folder = root.path().display().to_string();
        app.recorder.previous_failure = Some(FailedTake {
            deadline: None,
            queue_sync: None,
            message: "Recording interrupted".into(),
            encoder_report: None,
            audio_report: None,
            published: Some(Published {
                input_gap: None,
                video_duration: Duration::from_secs(1),
                count: NonZeroU32::MIN,
                mode: studio_recorder::RecordingMode::Hd30,
                folder: Some(earlier.clone()),
            }),
        });
        let result = app.recorder.result.clone();
        let (frame, _) = draw(&ctx, &mut app, None, false);
        assert!(app.viewer.pending.is_none());
        // Both original directories are missing. No file manager can open.
        for (label, path, n) in [
            ("Show in folder", current, 2),
            ("Show earlier MP4", earlier, 1),
        ] {
            assert!(frame.shapes.iter().any(|s| matches!(&s.shape, egui::Shape::Text(t)
                if t.galley.text() == label && s.clip_rect.contains_rect(t.visual_bounding_rect()))));
            let clicked = click_text(&ctx, &mut app, label);
            assert!(clicked.platform_output.commands.is_empty());
            finish(&mut app.viewer, &ctx);
            assert_eq!(
                app.viewer.failed,
                Some(Id::unique((&path, NonZeroU32::new(n).unwrap())))
            );
            let (failed, _) = draw(&ctx, &mut app, None, false);
            assert_eq!(
                failed
                    .shapes
                    .iter()
                    .filter(|s| matches!(&s.shape, egui::Shape::Text(t)
                if t.galley.text().contains("Could not show the MP4")))
                    .count(),
                1
            );
            assert_eq!(app.recorder.result, result);
            assert!(app.recorder.control().is_none());
        }
    }
}
