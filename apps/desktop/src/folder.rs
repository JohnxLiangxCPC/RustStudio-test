//! Keep native folder dialogs and directory probes off the frame thread.
mod input;
mod reveal;
use super::{AMBER, Desktop, MUTED};
use eframe::egui::{self, RichText, Ui};
pub(super) use reveal::Viewer;
use std::{
    io,
    path::{Path, PathBuf},
    thread::JoinHandle,
    time::Duration,
};

pub(super) const PICKER_FAILED: &str =
    "Could not select a folder. Browse again or enter an existing folder manually.";

pub(super) fn editor_id() -> egui::Id {
    egui::Id::unique("recording-folder-editor")
}

#[derive(Debug)]
struct Unavailable {
    path: PathBuf,
    cause: io::Error,
}

impl std::fmt::Display for Unavailable {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let reason = match self.cause.kind() {
            io::ErrorKind::NotFound => "Save folder not found",
            io::ErrorKind::NotADirectory => "Save location is not a folder",
            io::ErrorKind::PermissionDenied => "Access to the save folder was denied",
            _ => "Cannot open the save folder",
        };
        write!(
            f,
            "{reason}: {}\n{}\nNo MP4 published.",
            self.path.display(),
            self.cause
        )
    }
}

impl std::error::Error for Unavailable {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        Some(&self.cause)
    }
}

pub(super) struct Recovery {
    pub parent: PathBuf,
    pub advice: &'static str,
}

impl Recovery {
    pub fn for_error(error: &io::Error, take: &Path) -> Option<Self> {
        use studio_core::recording::StorageIssue;
        if let Some(missing) = error.get_ref()?.downcast_ref::<Unavailable>() {
            return Some(Self {
                parent: missing.path.clone(),
                advice: "Reconnect the drive or choose an existing folder.",
            });
        }
        let advice = match StorageIssue::from_error(error)? {
            StorageIssue::Space => "Free up space or choose another drive.",
            StorageIssue::Quota => "Check your storage quota or choose another drive.",
            StorageIssue::FileSize => {
                "Shorten the split interval or use a drive that supports larger files."
            }
            StorageIssue::Permission => "Check write access or choose a writable folder.",
            StorageIssue::ReadOnly => "This drive is read-only. Choose a writable drive.",
            StorageIssue::Disconnected => "Reconnect the recording drive or choose another folder.",
        };
        Some(Self {
            parent: take.parent()?.to_owned(),
            advice,
        })
    }
}

pub(super) fn check_destination(path: &Path) -> io::Result<()> {
    let cause = match path.metadata() {
        Ok(info) if info.is_dir() => return Ok(()),
        Ok(_) => io::ErrorKind::NotADirectory.into(),
        Err(error) => error,
    };
    Err(io::Error::new(
        cause.kind(),
        Unavailable {
            path: path.to_owned(),
            cause,
        },
    ))
}

type Selection = io::Result<Option<PathBuf>>;

#[derive(Default)]
pub(super) struct Picker {
    worker: Option<JoinHandle<Selection>>,
    draft: Option<crate::text_input::Preedit>,
    pub(super) notice: Option<&'static str>,
}

impl Picker {
    pub(super) fn busy(&self) -> bool {
        self.pending() || self.draft.is_some()
    }

    pub(super) fn pending(&self) -> bool {
        self.worker.is_some()
    }
}

pub(super) fn copy_path(ui: &mut Ui, label: &str, path: Option<&str>) {
    if let Some(path) = path
        && ui.button(label).on_hover_text(path).clicked()
    {
        ui.ctx().copy_text(path.to_owned());
    }
}

impl Desktop {
    #[cfg(any(
        test,
        windows,
        all(target_os = "macos", feature = "macos-recording"),
        all(target_os = "linux", feature = "linux-recording")
    ))]
    fn begin_folder(
        &mut self,
        choose: impl FnOnce(&std::path::Path) -> Selection + Send + 'static,
    ) {
        if self.picker.busy() || self.recorder.control().is_some() {
            return;
        }
        let current = PathBuf::from(&self.folder);
        self.picker.notice = None;
        match std::thread::Builder::new()
            .name("recording-folder".into())
            .spawn(move || choose(&current))
        {
            Ok(job) => self.picker.worker = Some(job),
            Err(_) => {
                self.picker.notice =
                    Some("Could not open the folder picker. Enter the folder manually.")
            }
        }
    }

    pub(super) fn choose_folder(&mut self, ctx: &egui::Context) {
        #[cfg(any(
            windows,
            all(target_os = "macos", feature = "macos-recording"),
            all(target_os = "linux", feature = "linux-recording")
        ))]
        self.begin_folder(studio_platform::pick_folder);
        ctx.request_repaint();
    }

    pub(super) fn poll_folder(&mut self, ctx: &egui::Context) {
        let Some(worker) = &self.picker.worker else {
            return;
        };
        if !worker.is_finished() {
            ctx.request_repaint_after(Duration::from_millis(100));
            return;
        }
        let result = self.picker.worker.take().unwrap().join();
        if self.recorder.control().is_some() {
            return;
        }
        match result {
            Ok(Ok(Some(path))) => {
                // Never substitute a lossy string or display a partial path in
                // the single-line editor. The previous destination stays valid.
                if let Some(path) = path.to_str().filter(|s| !s.chars().any(char::is_control)) {
                    self.space_check.clear();
                    self.folder = path.to_owned();
                } else {
                    self.picker.notice =
                        Some("This path cannot be shown exactly. Choose another folder.");
                }
            }
            Ok(Ok(None)) => {}
            _ => self.picker.notice = Some(PICKER_FAILED),
        }
    }

    pub(super) fn folder_editor(&mut self, ui: &mut Ui) {
        let pending = self.picker.pending();
        let editable = !pending && self.recorder.control().is_none();
        ui.horizontal(|ui| {
            ui.label(RichText::new("Save in").color(MUTED));
            if self.picker.draft.is_some() {
                ui.label(RichText::new("Finish typing to use this folder.").color(AMBER));
            } else {
                self.space_label(ui);
            }
        });
        ui.horizontal(|ui| {
            let width = ui.available_width();
            #[cfg(any(
                windows,
                all(target_os = "macos", feature = "macos-recording"),
                all(target_os = "linux", feature = "linux-recording")
            ))]
            let width = width - 96.0 - ui.spacing().item_spacing.x;
            if self.edit_destination(ui, editable, width) {
                self.space_check.clear();
                self.picker.notice = None;
            }
            #[cfg(any(
                windows,
                all(target_os = "macos", feature = "macos-recording"),
                all(target_os = "linux", feature = "linux-recording")
            ))]
            if ui
                .add_enabled(
                    editable && self.picker.draft.is_none(),
                    egui::Button::new(if pending { "Choosing…" } else { "Browse…" }),
                )
                .clicked()
            {
                self.choose_folder(ui.ctx());
            }
        });
        self.space_report(ui);
        if let Some(message) = self.picker.notice {
            ui.label(RichText::new(message).color(AMBER));
        }
    }
}

#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
impl Desktop {
    pub(super) fn browse_private(&mut self, ctx: &egui::Context, expected: &str) {
        self.folder.clear();
        let mut input = egui::RawInput {
            screen_rect: Some(egui::Rect::from_min_size(
                egui::Pos2::ZERO,
                egui::vec2(900.0, 880.0),
            )),
            ..Default::default()
        };
        let mut idle = ctx.run_ui(input.clone(), |ui| self.view(ui));
        idle.textures_delta.clear();
        let pos = idle
            .shapes
            .iter()
            .find_map(|shape| match &shape.shape {
                egui::Shape::Text(label) if label.galley.text() == "Browse…" => {
                    Some(label.visual_bounding_rect().center())
                }
                _ => None,
            })
            .expect("missing Browse button");
        input.events.push(egui::Event::PointerMoved(pos));
        for pressed in [true, false] {
            input.events.push(egui::Event::PointerButton {
                pos,
                pressed,
                button: egui::PointerButton::Primary,
                modifiers: Default::default(),
            });
        }
        ctx.run_ui(input, |ui| self.view(ui)).textures_delta.clear();
        let deadline = std::time::Instant::now() + Duration::from_secs(3);
        while self.picker.pending() {
            assert!(
                std::time::Instant::now() < deadline,
                "private chooser did not respond"
            );
            std::thread::sleep(Duration::from_millis(5));
            let _ = crate::draw(ctx, self, None, false);
        }
        assert_eq!(self.picker.notice, None);
        assert_eq!(self.folder, expected);
        assert!(self.recorder.control().is_none());
        assert_eq!(std::fs::read_dir(expected).unwrap().count(), 0);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{sync::mpsc, time::Instant};

    fn finish(app: &mut Desktop) {
        let ctx = egui::Context::default();
        let timeout = Instant::now() + Duration::from_secs(3);
        while app.picker.pending() {
            app.poll_folder(&ctx);
            assert!(Instant::now() < timeout);
            std::thread::sleep(Duration::from_millis(1));
        }
    }

    #[test]
    fn destination_errors_distinguish_folders_from_missing_codecs_and_devices() {
        let root = tempfile::tempdir().unwrap();
        check_destination(root.path()).unwrap();
        let path = root.path().join("錄影 #1");
        let err = check_destination(&path).unwrap_err();
        assert_eq!(err.kind(), io::ErrorKind::NotFound);
        assert_eq!(
            Recovery::for_error(&err, &path.join("take"))
                .unwrap()
                .parent,
            path
        );
        assert!(err.to_string().contains("Save folder not found"));
        assert!(!path.exists());
        std::fs::write(&path, b"unrelated").unwrap();
        let err = check_destination(&path).unwrap_err();
        assert_eq!(err.kind(), io::ErrorKind::NotADirectory);
        assert!(err.to_string().contains("not a folder"));
        assert_eq!(std::fs::read(&path).unwrap(), b"unrelated");
        for kind in [io::ErrorKind::NotFound, io::ErrorKind::PermissionDenied] {
            assert!(Recovery::for_error(&io::Error::new(kind, "device"), &path).is_none());
        }
    }

    #[test]
    fn storage_recovery_follows_the_failed_take_until_explicit_retry() {
        use io::ErrorKind::*;
        use studio_core::recording::RecordingSession;
        let root = tempfile::tempdir().unwrap();
        let take = root.path().join("recording");
        let ctx = egui::Context::default();
        let mut app = Desktop::new(false);
        for (kind, expected) in [
            (StorageFull, "Free up space"),
            (QuotaExceeded, "Check your storage quota"),
            (FileTooLarge, "Shorten the split interval"),
            (PermissionDenied, "Check write access"),
            (ReadOnlyFilesystem, "This drive is read-only"),
            (NotConnected, "Reconnect the recording drive"),
        ] {
            app.folder = root.path().to_str().unwrap().into();
            let progress = RecordingSession::new(&take).unwrap().progress();
            app.recorder.launch(take.clone(), [100; 2], move |_| {
                Err(progress.storage_failure(kind.into()))
            });
            let deadline = Instant::now() + Duration::from_secs(3);
            while app.recorder.control().is_some() {
                assert!(Instant::now() < deadline);
                app.poll_recording();
                std::thread::yield_now();
            }
            let recovery = app.recorder.folder_recovery.as_ref().unwrap();
            assert_eq!(recovery.parent, root.path());
            assert!(recovery.advice.starts_with(expected));
            assert!(!app.space_check.has_report());
            let visible = |app: &mut Desktop, prefix: &str| {
                crate::draw(&ctx, app, None, false)
                    .0
                    .shapes
                    .iter()
                    .any(|shape| {
                        matches!(&shape.shape, egui::Shape::Text(label)
                        if label.galley.text().starts_with(prefix)
                        && shape.clip_rect.contains_rect(label.visual_bounding_rect()))
                    })
            };
            assert_eq!(
                visible(&mut app, "Choose folder…"),
                studio_recorder::AVAILABLE
            );
            assert_eq!(visible(&mut app, expected), studio_recorder::AVAILABLE);
            let original = app.recorder.result.clone();
            app.begin_folder(|_| Ok(None));
            finish(&mut app);
            assert_eq!(app.folder, root.path().to_str().unwrap());
            app.begin_folder(|_| Ok(Some("other".into())));
            finish(&mut app);
            assert_eq!(app.recorder.result, original);
            assert!(!visible(&mut app, expected));
            assert_eq!(
                visible(&mut app, "Retry preview will use other"),
                studio_recorder::AVAILABLE
            );
            assert!(app.recorder.control().is_none());
            app.recorder.select("", true, 1, 1, [100; 2]);
            assert!(app.recorder.folder_recovery.is_none());
        }
        assert!(!take.exists());
    }

    #[test]
    fn one_dialog_blocks_capture_and_applies_exactly_one_result() {
        let mut app = Desktop::new(false);
        app.folder = "original".into();
        let (send, recv) = mpsc::channel();
        let caller = std::thread::current().id();
        app.begin_folder(move |initial| {
            assert_ne!(caller, std::thread::current().id());
            assert_eq!(initial, std::path::Path::new("original"));
            recv.recv().unwrap()
        });
        app.begin_folder(|_| panic!("duplicate picker"));
        app.select_source();
        assert!(app.recorder.control().is_none());
        assert!(app.picker.pending());
        assert_eq!(app.folder, "original");
        send.send(Ok(Some(PathBuf::from("錄影 +#%20")))).unwrap();
        finish(&mut app);
        assert_eq!(app.folder, "錄影 +#%20");
        assert!(app.picker.notice.is_none());
        assert!(app.recorder.result.is_none());
    }

    #[test]
    fn cancellation_failure_and_retry_preserve_the_last_take() {
        let mut app = Desktop::new(false);
        app.recorder.result = Some(Ok("Saved one file".into()));
        app.folder = "previous".into();
        app.begin_folder(|_| Err(io::Error::other("picker unavailable")));
        finish(&mut app);
        assert_eq!(app.folder, "previous");
        assert!(app.picker.notice.unwrap().contains("manually"));
        app.begin_folder(|_| Ok(None));
        finish(&mut app);
        assert_eq!(app.folder, "previous");
        assert!(app.picker.notice.is_none());
        app.begin_folder(|_| Ok(Some("line\nbreak".into())));
        finish(&mut app);
        assert_eq!(app.folder, "previous");
        assert!(app.picker.notice.unwrap().contains("exactly"));
        app.begin_folder(|_| Ok(Some("retry".into())));
        finish(&mut app);
        assert_eq!(app.folder, "retry");
        assert!(app.picker.notice.is_none());
        assert_eq!(app.recorder.result, Some(Ok("Saved one file".into())));
    }

    #[cfg(unix)]
    #[test]
    fn non_utf8_directories_never_redirect_to_a_lossy_name() {
        use std::{ffi::OsString, os::unix::ffi::OsStringExt};
        let mut app = Desktop::new(false);
        app.folder = "unchanged".into();
        app.begin_folder(|_| Ok(Some(OsString::from_vec(vec![255]).into())));
        finish(&mut app);
        assert_eq!(app.folder, "unchanged");
        assert!(app.picker.notice.unwrap().contains("exactly"));
    }

    #[test]
    fn copy_uses_the_saved_take_only_on_click_and_clears_on_a_new_attempt() {
        use crate::{draw, retry::click_text};
        let mut app = Desktop::new(false);
        let ctx = egui::Context::default();
        let path = "錄影 +#%20/RustStudio-123";
        app.recorder.launch(path.into(), [100; 2], |_| {
            Ok(studio_recorder::Outcome::Saved { segments: 2 })
        });
        let deadline = Instant::now() + Duration::from_secs(3);
        while app.recorder.control().is_some() {
            assert!(Instant::now() < deadline);
            app.recorder.poll();
            std::thread::yield_now();
        }
        app.folder = "some other destination".into();
        let (idle, _) = draw(&ctx, &mut app, None, false);
        assert!(
            !idle
                .platform_output
                .commands
                .iter()
                .any(|c| matches!(c, egui::OutputCommand::CopyText(_)))
        );
        let clicked = click_text(&ctx, &mut app, "Copy folder path");
        assert!(
            clicked
                .platform_output
                .commands
                .iter()
                .any(|c| matches!(c, egui::OutputCommand::CopyText(text) if text == path))
        );
        app.recorder.select("", true, 1, 1, [100; 2]);
        assert_eq!(app.recorder.published_folder(), None);
        let (failed, _) = draw(&ctx, &mut app, None, false);
        assert!(!failed.shapes.iter().any(
            |s| matches!(&s.shape, egui::Shape::Text(t) if t.galley.text() == "Copy folder path")
        ));
    }

    #[test]
    fn cancelled_repeat_offers_only_the_previous_saved_folder_until_the_next_selection() {
        use crate::{draw, retry::click_text};
        let mut app = Desktop::new(false);
        let ctx = egui::Context::default();
        let original = "錄影 +#%20/RustStudio-100";
        app.recorder.launch("cancelled".into(), [100; 2], |_| {
            Ok(studio_recorder::Outcome::Cancelled)
        });
        app.recorder.arm_repeat(Some(original.into()));
        assert!(app.recorder.cancelled_repeat_folder().is_none());
        let deadline = Instant::now() + Duration::from_secs(3);
        while app.recorder.control().is_some() {
            assert!(Instant::now() < deadline);
            app.recorder.poll();
            std::thread::yield_now();
        }
        app.folder = "next destination".into();
        assert_eq!(app.recorder.published_folder(), None);
        assert!(!app.recorder.has_saved_take());
        assert_eq!(app.recorder.cancelled_repeat_folder(), Some(original));
        let (idle, _) = draw(&ctx, &mut app, None, false);
        assert!(
            !idle
                .platform_output
                .commands
                .iter()
                .any(|cmd| matches!(cmd, egui::OutputCommand::CopyText(_)))
        );
        assert!(!idle.shapes.iter().any(|s| matches!(&s.shape,
            egui::Shape::Text(t) if t.galley.text() == "Copy folder path")));
        let output = click_text(&ctx, &mut app, "Copy previous folder");
        assert!(
            output
                .platform_output
                .commands
                .iter()
                .any(|cmd| matches!(cmd, egui::OutputCommand::CopyText(text) if text == original))
        );
        app.recorder.select("", true, 1, 1, [100; 2]);
        assert_eq!(app.recorder.cancelled_repeat_folder(), None);
    }

    #[test]
    fn preview_and_stopping_lock_the_destination() {
        let mut app = Desktop::new(false);
        let (send, recv) = mpsc::channel();
        app.recorder.launch("test".into(), [100; 2], move |_| {
            recv.recv().unwrap();
            Ok(studio_recorder::Outcome::Cancelled)
        });
        assert_eq!(app.recorder.published_folder(), None);
        app.begin_folder(|_| panic!("picker opened during preview"));
        assert!(!app.picker.pending());
        app.recorder.stop();
        app.begin_folder(|_| panic!("picker opened during stop"));
        assert!(!app.picker.pending());
        send.send(()).unwrap();
    }
}
