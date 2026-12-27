//! Capacity for the entire take, independent of split interval and folder.
use super::{AMBER, Desktop, MINT, MUTED};
use eframe::egui::{RichText, Ui};
use std::{io, num::NonZeroU32, thread::JoinHandle, time::Duration};
use studio_recorder::{AVAILABLE, RecordingMode, StorageEstimate, storage_estimate};

const MB: u64 = 1_000_000;
const GB: u64 = 1_000 * MB;

// Round the requirement up so that a user who frees the displayed amount
// won't fail preflight due to display rounding.
fn required_space(bytes: u64) -> String {
    if bytes < GB {
        format!("{} MB", bytes.div_ceil(MB))
    } else {
        let hundredths = bytes.div_ceil(GB / 100);
        format!("{}.{:02} GB", hundredths / 100, hundredths % 100)
    }
}

/// At most one filesystem call can be outstanding, even on a slow mount.
/// A path edit or capture invalidates both the snapshot and any pending result.
#[derive(Default)]
pub(super) struct SpaceCheck {
    worker: Option<JoinHandle<io::Result<u64>>>,
    stale: bool,
    result: Option<io::Result<u64>>,
}

impl SpaceCheck {
    pub(super) fn has_report(&self) -> bool {
        self.result.is_some()
    }

    pub(super) fn clear(&mut self) {
        self.stale = true;
        self.result = None;
    }

    pub(super) fn preflight(&mut self, free: u64) {
        // A manual check started before selection may still be pending.
        self.clear();
        self.result = Some(Ok(free));
    }

    #[cfg(any(
        test,
        windows,
        all(target_os = "macos", feature = "macos-recording"),
        all(target_os = "linux", feature = "linux-recording")
    ))]
    fn start(
        &mut self,
        folder: &str,
        read: impl FnOnce(&std::path::Path) -> io::Result<u64> + Send + 'static,
    ) {
        if self.worker.is_some() || folder.trim().is_empty() {
            return;
        }
        self.stale = false;
        self.result = None;
        let path = std::path::PathBuf::from(folder);
        match std::thread::Builder::new()
            .name("recording-space".into())
            .spawn(move || {
                if !path.is_dir() {
                    return Err(io::ErrorKind::NotADirectory.into());
                }
                read(&path)
            }) {
            Ok(worker) => self.worker = Some(worker),
            Err(error) => self.result = Some(Err(error)),
        }
    }

    pub(super) fn poll(&mut self, ctx: &eframe::egui::Context) {
        let Some(worker) = &self.worker else {
            return;
        };
        if !worker.is_finished() {
            ctx.request_repaint_after(Duration::from_millis(100));
            return;
        }
        let result = self
            .worker
            .take()
            .unwrap()
            .join()
            .unwrap_or_else(|_| Err(io::Error::other("storage check stopped")));
        if !self.stale {
            self.result = Some(result);
        }
    }
}

fn comparison(free: u64, required: u64) -> String {
    if free < required {
        format!(
            "Last check   ·   Free another {}",
            required_space(required - free)
        )
    } else {
        let margin = free - required;
        let space = if margin < MB {
            "less than 1 MB".into()
        } else if margin < GB {
            format!("{} MB", margin / MB)
        } else {
            format!("{}.{:02} GB", margin / GB, (margin % GB) / (GB / 100))
        };
        format!("Last check   ·   Fits with {space} to spare")
    }
}

fn estimate(mode: RecordingMode, minutes: u32) -> Option<StorageEstimate> {
    let seconds = NonZeroU32::new(minutes.checked_mul(60)?)?;
    storage_estimate(mode, seconds).ok()
}

/// Called only when the current limit exceeds the last capacity reading.
/// Search the same rounded byte estimates used by preflight, including the
/// platform's one-time codec lead. Zero means that even one minute won't fit.
fn fitting_minutes(mode: RecordingMode, free: u64, mut limit: u32) -> u32 {
    let mut fits = 0;
    while limit - fits > 1 {
        let middle = u32::midpoint(fits, limit);
        if estimate(mode, middle).is_some_and(|e| e.bytes <= free) {
            fits = middle;
        } else {
            limit = middle;
        }
    }
    fits
}

impl Desktop {
    fn storage_estimate(&self) -> Option<StorageEstimate> {
        estimate(self.recorder.mode(), self.minutes)
    }

    pub(super) fn space_label(&mut self, ui: &mut Ui) {
        if !AVAILABLE {
            return;
        }
        let Some(estimate) = self.storage_estimate() else {
            ui.label("Check the time limit");
            return;
        };
        let text = format!(
            "Est. for {} min  ·  {}",
            self.minutes,
            required_space(estimate.bytes)
        );
        ui.label(RichText::new(text).color(MUTED)).on_hover_ui(|ui| {
            ui.label(format!(
                "{} bytes across all MP4 segments, including {}% headroom for bitrate changes and container overhead.",
                estimate.bytes, estimate.headroom_percent
            ));
            ui.label("Free space is checked before source selection and again before saving the first segment. Space is not reserved.");
        });
        #[cfg(any(
            windows,
            all(target_os = "macos", feature = "macos-recording"),
            all(target_os = "linux", feature = "linux-recording")
        ))]
        if self.recorder.control().is_none() {
            let pending = self.space_check.worker.is_some();
            let enabled = !pending && !self.picker.busy() && !self.folder.trim().is_empty();
            let label = if pending {
                "Checking…"
            } else {
                "Check space"
            };
            if ui
                .add_enabled(enabled, eframe::egui::Button::new(label).small())
                .on_hover_text("Compare available space with the estimate without writing files.")
                .clicked()
            {
                self.space_check
                    .start(&self.folder, studio_recorder::available_space);
                ui.ctx().request_repaint();
            }
        }
    }

    pub(super) fn space_report(&mut self, ui: &mut Ui) {
        let Some(result) = &self.space_check.result else {
            return;
        };
        let Ok(&free) = result.as_ref() else {
            ui.label(
                RichText::new("Could not read free space. Check the folder and its permissions.")
                    .color(AMBER),
            );
            return;
        };
        if let Some(estimate) = self.storage_estimate() {
            let short = free < estimate.bytes;
            let color = if short { AMBER } else { MINT };
            ui.horizontal(|ui| {
                ui.label(RichText::new(comparison(free, estimate.bytes)).color(color))
                    .on_hover_text(format!("{free} bytes available at the last check. Recording checks write access and free space before source selection, then checks free space again before creating the recording folder."));
                if !short || !AVAILABLE || self.recorder.control().is_some()
                    || self.picker.busy() || self.confirm || self.folder.trim().is_empty()
                {
                    return;
                }
                let minutes = fitting_minutes(self.recorder.mode(), free, self.minutes);
                if minutes == 0 {
                    ui.label(RichText::new("Less than 1 min fits").color(AMBER));
                } else if ui.small_button(format!("Set limit to {minutes} min"))
                    .on_hover_text("Shorten the time limit based on the last check. Quality and split interval stay the same. Space is not reserved.")
                    .clicked()
                {
                    self.minutes = minutes;
                    ui.ctx().request_repaint();
                }
            });
        }
    }
}

/// Exercise both real filesystem lookups without filling the drive. Only
/// run explicitly on a quiet private test volume with an appropriate size.
#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
pub(super) mod change {
    use super::*;
    use std::{path::Path, process::Command};
    use tempfile::NamedTempFile;

    fn available(app: &Desktop) -> u64 {
        studio_recorder::available_space(Path::new(&app.folder)).unwrap()
    }

    pub fn configure(app: &mut Desktop) {
        let free = available(app);
        assert!(
            (2 * GB..=16 * GB).contains(&free),
            "need 2–16 GB free, got {free} bytes"
        );
        assert_eq!(app.recorder.mode(), RecordingMode::Hd30);
        app.minutes = fitting_minutes(RecordingMode::Hd30, free - 12 * MB, 481);
    }

    pub fn reduce_space(app: &Desktop) -> NamedTempFile {
        let required = app.storage_estimate().unwrap().bytes;
        let free = available(app);
        assert!(free >= required && free >= 2 * GB);
        let bytes = free - required + 8 * MB;
        assert!(bytes <= 64 * MB);
        let file = NamedTempFile::new_in(&app.folder).unwrap();
        assert!(
            Command::new("fallocate")
                .arg("-l")
                .arg(bytes.to_string())
                .arg(file.path())
                .status()
                .unwrap()
                .success()
        );
        let after = available(app);
        assert!(
            (estimate(RecordingMode::Hd30, app.minutes - 1)
                .unwrap()
                .bytes..required)
                .contains(&after)
        );
        file
    }

    pub fn verify(ctx: &eframe::egui::Context, app: &mut Desktop, file: NamedTempFile) {
        let before = app.minutes;
        let required = app.storage_estimate().unwrap().bytes;
        let free = app
            .space_check
            .result
            .as_ref()
            .unwrap()
            .as_ref()
            .copied()
            .unwrap();
        let message = app.recorder.result.as_ref().unwrap().as_ref().unwrap_err();
        assert!(
            message.contains(&format!(
                "estimated {required} bytes, only {free} available"
            )),
            "{message}"
        );
        assert!(message.contains("No MP4 published."), "{message}");
        assert!(app.failure_visible && app.recorder.published_folder().is_none());
        file.close().unwrap();
        assert_eq!(std::fs::read_dir(&app.folder).unwrap().count(), 0);
        crate::retry::click_text(ctx, app, &format!("Set limit to {} min", before - 1));
        assert_eq!(app.minutes, before - 1);
        assert_eq!(app.segment_seconds, 1);
        assert_eq!(app.recorder.mode(), RecordingMode::Hd30);
        assert!(app.recorder.control().is_none());
        println!(
            "Lite rejected {before} min after preview and offered {} min at {free} bytes.",
            app.minutes
        );
    }
}

/// Only the first capacity reading is synthetic. The explicit retry runs
/// the ordinary storage and codec checks before the private portal grant.
#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
pub(super) fn retry_private(ctx: &eframe::egui::Context, app: &mut Desktop) {
    use crate::retry::click_text;
    use std::{path::Path, time::Instant};
    use studio_core::recording::RecordingSession;

    let mode = app.recorder.mode();
    assert_eq!(mode, RecordingMode::Hd30);
    app.minutes = 2;
    let required = app.storage_estimate().unwrap().bytes;
    let path = Path::new(&app.folder).join("rejected");
    let segment = NonZeroU32::new(app.segment_seconds).unwrap();
    app.recorder
        .launch(path.clone(), app.gains(), move |control| {
            let session = RecordingSession::with_profile(&path, segment, control.mode())?;
            // 120 seconds plus the Linux 30 fps AAC lead-in.
            let error = session.preflight(3601, |_| Ok(required - 1)).unwrap_err();
            Err(session.progress().failure(error))
        });
    let start = Instant::now();
    while app.recorder.control().is_some() {
        app.poll_recording();
        assert!(start.elapsed() < Duration::from_secs(3));
        std::thread::yield_now();
    }
    assert!(matches!(app.space_check.result, Some(Ok(bytes)) if bytes == required - 1));
    assert_eq!(app.minutes, 2);
    click_text(ctx, app, "Set limit to 1 min");
    assert_eq!(app.minutes, 1);
    assert_eq!(app.segment_seconds, 1);
    assert!(app.recorder.control().is_none());
    assert!(matches!(app.recorder.result, Some(Err(_))));
    assert_eq!(std::fs::read_dir(&app.folder).unwrap().count(), 0);
    click_text(ctx, app, "Retry preview");
    assert!(!app.space_check.has_report());
    let signal = app.recorder.control().unwrap();
    assert!(signal.waiting());
    assert_eq!(signal.mode(), mode);
    assert!(app.recording_action().is_none());
    println!("Lite shortened 2 min to 1 min before manual preview.");
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::RecordingProfile;

    fn finish(check: &mut SpaceCheck) {
        let ctx = eframe::egui::Context::default();
        let deadline = std::time::Instant::now() + Duration::from_secs(3);
        while check.worker.is_some() {
            check.poll(&ctx);
            assert!(std::time::Instant::now() < deadline);
            std::thread::sleep(Duration::from_millis(1));
        }
    }

    #[test]
    fn comparison_uses_exact_bytes_and_never_overstates_spare_space() {
        assert!(comparison(GB - 1, GB).contains("Free another 1 MB"));
        assert!(comparison(GB, GB).contains("Fits"));
        assert!(comparison(GB + MB - 1, GB).contains("less than 1 MB"));
        assert!(comparison(2 * GB + 9 * MB, GB).contains("1.00 GB"));
        assert!(comparison(0, 2 * GB + 1).contains("Free another 2.01 GB"));
    }

    #[test]
    fn whole_minutes_match_every_preflight_boundary_at_each_rate() {
        use RecordingMode::*;
        for mode in [Hd30, Hd60, FullHd30, FullHd60] {
            assert_eq!(fitting_minutes(mode, 0, 480), 0);
            for minutes in 1..480 {
                let seconds = NonZeroU32::new(minutes * 60).unwrap();
                let bytes = storage_estimate(mode, seconds).unwrap().bytes;
                assert_eq!(fitting_minutes(mode, bytes, 480), minutes);
                assert_eq!(fitting_minutes(mode, bytes - 1, 480), minutes - 1);
            }
        }
    }

    #[test]
    fn only_a_matching_preflight_can_replace_an_outstanding_manual_check() {
        use studio_core::recording::RecordingSession;
        let dir = tempfile::tempdir().unwrap();
        let mut app = Desktop::new(false);
        let (send, recv) = std::sync::mpsc::channel();
        app.space_check.start(".", move |_| recv.recv().unwrap());
        for (matching, wrapped) in [(false, true), (true, false), (true, true)] {
            app.folder = if matching {
                dir.path().to_str().unwrap()
            } else {
                "."
            }
            .into();
            let path = dir.path().join("take");
            app.space_check.clear();
            app.recorder.launch(path.clone(), [100; 2], move |_| {
                let job = RecordingSession::new(&path)?;
                let error = job.preflight(60, |_| Ok(81)).unwrap_err();
                Err(if wrapped {
                    job.progress().failure(error)
                } else {
                    error
                })
            });
            let start = std::time::Instant::now();
            while app.recorder.control().is_some() {
                app.poll_recording();
                assert!(start.elapsed() < Duration::from_secs(3));
                std::thread::yield_now();
            }
            assert_eq!(app.space_check.has_report(), matching);
            assert!(matches!(app.recorder.result, Some(Err(_))));
        }
        send.send(Ok(GB)).unwrap();
        finish(&mut app.space_check);
        assert!(matches!(app.space_check.result, Some(Ok(81))));
        app.space_check.clear();
        app.poll_recording();
        assert!(!app.space_check.has_report());
        assert_eq!(dir.path().read_dir().unwrap().count(), 0);
    }

    #[cfg(any(
        windows,
        all(target_os = "macos", feature = "macos-recording"),
        all(target_os = "linux", feature = "linux-recording")
    ))]
    #[test]
    fn fitting_a_limit_is_explicit_and_does_not_retry_or_change_quality() {
        use eframe::egui;
        let mut app = Desktop::new(false);
        app.folder = ".".into();
        app.minutes = 480;
        app.segment_seconds = 123;
        let mode = if cfg!(target_os = "linux") {
            RecordingMode::FullHd60
        } else {
            RecordingMode::FullHd30
        };
        app.recorder.set_mode(mode);
        app.recorder.result = Some(Err("preflight failed".into()));
        app.picker.notice = Some(crate::folder::PICKER_FAILED);
        let ctx = egui::Context::default();
        let draw = |app: &mut Desktop, labels: &[&str]| {
            let screen = egui::Rect::from_min_size(egui::Pos2::ZERO, egui::vec2(730.0, 500.0));
            let input = egui::RawInput {
                screen_rect: Some(screen),
                ..Default::default()
            };
            let mut output = ctx.run_ui(input, |ui| app.view(ui));
            output.textures_delta.clear();
            for prefix in labels {
                assert!(
                    output.shapes.iter().any(|s| matches!(&s.shape,
                    egui::Shape::Text(t) if t.galley.text().starts_with(prefix)
                    && s.clip_rect.intersect(screen).contains_rect(t.visual_bounding_rect()))),
                    "missing {prefix}"
                );
            }
        };
        app.space_check.preflight(0);
        draw(
            &mut app,
            &[
                "Less than 1 min fits",
                "Last check   ·   Free another",
                "Record    F9",
            ],
        );
        let free = estimate(mode, 128).unwrap().bytes - 1;
        app.space_check.preflight(free);
        draw(
            &mut app,
            &[
                "Last check",
                "Set limit to 127 min",
                crate::folder::PICKER_FAILED,
                "Record    F9",
            ],
        );
        assert_eq!(app.minutes, 480);
        crate::retry::click_text(&ctx, &mut app, "Set limit to 127 min");
        assert_eq!(app.minutes, 127);
        assert_eq!(app.recorder.mode(), mode);
        assert_eq!(app.segment_seconds, 123);
        assert_eq!(app.folder, ".");
        assert_eq!(app.recorder.result, Some(Err("preflight failed".into())));
        assert!(app.recorder.control().is_none());
        assert!(app.space_check.worker.is_none());
        assert!(app.storage_estimate().unwrap().bytes <= free);
        draw(&mut app, &["Last check   ·   Fits"]);

        // A further time reduction crosses the 123 s split. Changing the
        // time limit must never silently accept a new split as well.
        app.space_check.preflight(estimate(mode, 2).unwrap().bytes);
        crate::retry::click_text(&ctx, &mut app, "Set limit to 2 min");
        assert_eq!(app.minutes, 2);
        assert_eq!(app.segment_seconds, 123);
        crate::retry::scroll_report(&ctx, &mut app, -1.0);
        crate::retry::click_text(&ctx, &mut app, "Use 60 s");
        assert_eq!(app.segment_seconds, 60);
        assert_eq!(app.minutes, 2);
        assert_eq!(app.recorder.mode(), mode);
        assert!(app.recorder.control().is_none());
        draw(&mut app, &["Last check   ·   Fits"]);
    }

    #[test]
    fn one_background_read_and_no_stale_result_after_an_edit() {
        let mut check = SpaceCheck::default();
        let (send, recv) = std::sync::mpsc::channel();
        let caller = std::thread::current().id();
        check.start(".", move |dir| {
            assert_eq!(dir, std::path::Path::new("."));
            assert_ne!(caller, std::thread::current().id());
            recv.recv().unwrap()
        });
        check.clear();
        check.start(".", |_| panic!("overlapping queries"));
        send.send(Ok(GB)).unwrap();
        finish(&mut check);
        assert!(check.result.is_none());
        check.start(".", |_| Err(io::ErrorKind::PermissionDenied.into()));
        finish(&mut check);
        assert!(matches!(check.result, Some(Err(_))));
        check.start(".", |_| Ok(3 * GB));
        finish(&mut check);
        assert_eq!(check.result.as_ref().unwrap().as_ref().unwrap(), &(3 * GB));
        check.clear();
        assert!(check.result.is_none());
    }

    #[test]
    fn space_comparison_tracks_the_current_limit_without_reading_again() {
        let mut app = Desktop::new(false);
        app.space_check.result = Some(Ok(3 * GB));
        let ctx = eframe::egui::Context::default();
        for (minutes, expected) in [(60, "Fits"), (120, "Free another"), (1, "Fits")] {
            app.minutes = minutes;
            let mut result = ctx.run_ui(Default::default(), |ui| app.space_report(ui));
            result.textures_delta.clear();
            assert!(result.shapes.iter().any(|shape| matches!(&shape.shape,
                eframe::egui::Shape::Text(label) if label.galley.text().contains(expected))));
            assert!(app.space_check.worker.is_none());
        }
        app.folder.clear();
        app.select_source();
        assert!(app.space_check.result.is_none());
        assert!(app.recorder.control().is_none());
    }

    #[cfg(any(
        windows,
        all(target_os = "macos", feature = "macos-recording"),
        all(target_os = "linux", feature = "linux-recording")
    ))]
    #[test]
    fn check_space_button_queries_the_real_folder_without_starting_capture() {
        use eframe::egui;
        let ctx = egui::Context::default();
        let mut app = Desktop::new(false);
        app.folder = ".".into();
        let mut input = egui::RawInput {
            screen_rect: Some(egui::Rect::from_min_size(
                egui::Pos2::ZERO,
                egui::vec2(730.0, 500.0),
            )),
            ..Default::default()
        };
        let mut idle = ctx.run_ui(input.clone(), |ui| app.view(ui));
        idle.textures_delta.clear();
        assert!(app.space_check.result.is_none() && app.space_check.worker.is_none());
        let pos = idle
            .shapes
            .iter()
            .find_map(|shape| match &shape.shape {
                egui::Shape::Text(label) if label.galley.text() == "Check space" => {
                    Some(label.visual_bounding_rect().center())
                }
                _ => None,
            })
            .expect("visible space check button");
        input.events.push(egui::Event::PointerMoved(pos));
        for pressed in [true, false] {
            input.events.push(egui::Event::PointerButton {
                pos,
                pressed,
                button: egui::PointerButton::Primary,
                modifiers: Default::default(),
            });
        }
        let screen = input.screen_rect.unwrap();
        ctx.run_ui(input, |ui| app.view(ui)).textures_delta.clear();
        finish(&mut app.space_check);
        assert!(matches!(app.space_check.result, Some(Ok(_))));
        assert!(app.recorder.control().is_none());
        assert!(app.recorder.result.is_none());
        assert!(!app.picker.pending());

        // A failed picker leaves the previous folder and its storage result intact.
        let notice = crate::folder::PICKER_FAILED;
        app.picker.notice = Some(notice);
        let mut output = ctx.run_ui(
            egui::RawInput {
                screen_rect: Some(screen),
                ..Default::default()
            },
            |ui| app.view(ui),
        );
        output.textures_delta.clear();
        for prefix in ["Last check", notice, "Record    F9"] {
            assert!(
                output.shapes.iter().any(|s| matches!(&s.shape,
                    egui::Shape::Text(t) if t.galley.text().starts_with(prefix)
                        && s.clip_rect.intersect(screen).contains_rect(t.visual_bounding_rect()))),
                "missing {prefix}"
            );
        }
    }

    #[test]
    fn decimal_units_round_up_at_boundaries() {
        for (bytes, text) in [
            (MB, "1 MB"),
            (MB + 1, "2 MB"),
            (GB - 1, "1000 MB"),
            (GB, "1.00 GB"),
            (GB + 1, "1.01 GB"),
            (1_999_999_999, "2.00 GB"),
            (35_113_000_640, "35.12 GB"),
        ] {
            assert_eq!(required_space(bytes), text);
        }
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn quality_controls_change_rate_and_storage_independently_of_resolution() {
        use studio_recorder::RecordingMode::*;
        let ctx = eframe::egui::Context::default();
        let mut app = Desktop::new(false);
        assert_eq!(app.recorder.mode(), Hd30);
        for (label, mode) in [
            ("60 fps", Hd60),
            ("1080p", FullHd60),
            ("30 fps", FullHd30),
            ("720p", Hd30),
        ] {
            crate::retry::click_text(&ctx, &mut app, label);
            assert_eq!(app.recorder.mode(), mode);
            assert_eq!(
                app.storage_estimate().unwrap(),
                studio_recorder::storage_estimate(mode, std::num::NonZeroU32::new(3600).unwrap())
                    .unwrap()
            );
            assert!(app.recorder.control().is_none());
        }
    }

    const HD_HOUR: &str = if cfg!(windows) { "2.08 GB" } else { "2.05 GB" };
    const FULL_HD_HOUR: &str = if cfg!(windows) { "4.43 GB" } else { "4.39 GB" };

    #[test]
    fn estimate_tracks_quality_and_limit_but_not_split_interval() {
        let mut app = Desktop::new(false);
        let hd = app.storage_estimate().unwrap();
        assert_eq!(required_space(hd.bytes), HD_HOUR);
        assert_eq!(hd.headroom_percent, 10);
        app.segment_seconds = 1;
        assert_eq!(app.storage_estimate(), Some(hd));
        app.recorder.set_profile(RecordingProfile::FullHd30);
        let full = app.storage_estimate().unwrap();
        assert_eq!(required_space(full.bytes), FULL_HD_HOUR);
        assert_eq!(full.headroom_percent, 20);
        app.minutes = 1;
        assert_eq!(
            required_space(app.storage_estimate().unwrap().bytes),
            "74 MB"
        );
        app.minutes = 480;
        assert_eq!(
            required_space(app.storage_estimate().unwrap().bytes),
            if cfg!(windows) {
                "35.39 GB"
            } else {
                "35.12 GB"
            }
        );
        app.minutes = 0;
        assert_eq!(app.storage_estimate(), None);
        app.minutes = u32::MAX;
        assert_eq!(app.storage_estimate(), None);
        assert!(app.recorder.control().is_none());
    }

    #[test]
    fn idle_editor_shows_the_current_requirement_only_when_recording_is_supported() {
        use eframe::egui;
        let ctx = egui::Context::default();
        let mut app = Desktop::new(false);
        for (profile, expected) in [
            (RecordingProfile::Hd30, HD_HOUR),
            (RecordingProfile::FullHd30, FULL_HD_HOUR),
        ] {
            app.recorder.set_profile(profile);
            let input = egui::RawInput {
                screen_rect: Some(egui::Rect::from_min_size(
                    egui::Pos2::ZERO,
                    egui::vec2(730.0, 880.0),
                )),
                ..Default::default()
            };
            let mut result = ctx.run_ui(input, |ui| app.view(ui));
            result.textures_delta.clear();
            let visible = result.shapes.iter().any(|shape| matches!(&shape.shape,
                egui::Shape::Text(label) if label.galley.text().starts_with("Est. for 60 min") && label.galley.text().ends_with(expected)));
            assert_eq!(visible, AVAILABLE);
        }
        assert!(!app.picker.pending());
        assert!(app.recorder.control().is_none());
    }
}
