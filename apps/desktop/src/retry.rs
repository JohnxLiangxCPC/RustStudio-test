//! Retry is always a new preview. Keep the last recording failure available
//! while the user checks inputs, changes folders or cancels a selection.
use super::{CORAL, Desktop, INK, MINT, MUTED, PANEL};
use eframe::egui::{self, Align, Frame, Layout, RichText, Stroke, Ui};
use studio_recorder::{AVAILABLE, RecordingProfile};

enum Retry {
    Current,
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    Cursor(bool),
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    InheritedSlice,
    #[cfg(any(
        windows,
        all(target_os = "linux", feature = "linux-recording"),
        all(target_os = "macos", feature = "macos-recording")
    ))]
    DefaultMicrophone,
    LowerResolution,
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    Software,
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    LowerRate,
}

// Describe the point where the budget expired. A delayed poll alone is
// insufficient evidence of a disconnected device or an incorrect folder.
fn deadline_advice(
    stage: studio_recorder::PlayoutDeadline,
    sync: Option<studio_core::recording::SyncAtTimeout>,
) -> (&'static str, &'static str) {
    use studio_recorder::PlayoutDeadline::*;
    match stage {
        BeforePoll(_) => (
            "Late before the final input check",
            "Close busy applications and check the preview again.",
        ),
        AudioPoll(_) => (
            "Deadline missed while polling audio",
            "Reduce system load and check both audio meters in preview.",
        ),
        VideoProcessing(_) => (
            "Deadline missed while processing video",
            "Reduce graphics load and check the preview for stuttering.",
        ),
        SourcePoll => (
            "Deadline missed while polling inputs",
            "Check the picture and both audio meters in preview.",
        ),
        BeforeSubmission => (
            "Late before the first encoder submission attempt",
            "Reduce system load before retrying.",
        ),
        EncoderQueue if sync.is_some_and(|s| !s.retry_overlap.is_zero()) => (
            "Encoder queue full while syncing an MP4 segment",
            "Try a local drive or pause other disk activity. A lower recording setting may also help.",
        ),
        EncoderQueue => (
            "Deadline missed after the encoder queue filled",
            "Close other encoders or try a lower recording setting.",
        ),
    }
}

fn gap_summary(gap: studio_recorder::InputGapPublication) -> String {
    format!(
        "Longest input gap  ·  {} ms in saved video  ·  {} ms outside",
        gap.published_frames.div_ceil(48),
        gap.outside_frames.div_ceil(48),
    )
}

fn retained(
    ui: &mut Ui,
    viewer: &mut super::folder::Viewer,
    files: &super::session::Published,
    earlier: bool,
) {
    let label = if earlier {
        "Earlier take"
    } else {
        "Before interruption"
    };
    ui.horizontal_wrapped(|ui| {
        let saved = super::segment_label(files.count.get());
        ui.label(
            RichText::new(format!("{label}  ·  {}  ·  {saved}", files.mode.name())).color(MINT),
        );
        if !files.video_duration.is_zero() {
            ui.label(
                RichText::new(super::session::video_duration_label(files.video_duration))
                    .color(MINT),
            )
            .on_hover_text("Total video duration of published MP4s, including any black lead-in.");
        }
        if files.folder.is_none() {
            ui.label(RichText::new("Folder location unverified").color(MUTED));
        } else {
            viewer.button(ui, files, earlier);
            if earlier {
                super::folder::copy_path(ui, "Copy previous folder path", files.folder());
            }
        }
    });
    if let Some(gap) = files.input_gap {
        ui.add(egui::Label::new(RichText::new(gap_summary(gap)).color(super::AMBER)).wrap())
            .on_hover_text("One or both inputs were missing before volume changes. Each duration rounds up separately. Copy details for exact stereo frame counts.");
    }
    viewer.input_gap(ui, files, earlier);
}

impl Desktop {
    fn can_retry(&self) -> bool {
        AVAILABLE
            && self.recorder.control().is_none()
            && !self.picker.busy()
            && !self.confirm
            && !self.folder.trim().is_empty()
            && matches!(self.recorder.result, Some(Err(_)))
    }

    pub(super) fn failure_panel(&mut self, ui: &mut Ui) {
        let Some(Err(message)) = &self.recorder.result else {
            return;
        };
        let can_retry = self.can_retry();
        let preview_notice = self.preview_notice();
        let mut retry = None;
        let mut browse = false;
        Frame::new()
            .fill(PANEL)
            .stroke(Stroke::new(1.0, CORAL.gamma_multiply(0.65)))
            .corner_radius(10)
            .inner_margin(14)
            .show(ui, |ui| {
                ui.set_width(ui.available_width());
                ui.horizontal(|ui| {
                    ui.label(RichText::new("Recording failed").strong().color(CORAL));
                    ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                        if ui.button("Copy details").clicked() {
                            ui.ctx().copy_text(message.to_owned());
                        }
                        super::folder::copy_path(ui, "Copy folder path", self.recorder.published_folder());
                        if AVAILABLE && ui.add_enabled(
                                can_retry,
                                egui::Button::new(RichText::new("Retry preview").color(MINT)),
                            ).on_hover_text("Choose a source again. Recording waits for Record or F9.")
                             .on_disabled_hover_text("Finish choosing a save folder before retrying.")
                             .clicked() {
                            retry = Some(Retry::Current);
                        }
                    });
                });
                if let Some(stage) = self.recorder.deadline {
                    let (summary, advice) = deadline_advice(stage, self.recorder.queue_sync);
                    ui.add(egui::Label::new(RichText::new(summary).strong().color(super::AMBER)).wrap());
                    ui.add(egui::Label::new(RichText::new(advice).color(INK)).wrap());
                }
                if let Some(files) = self.recorder.interrupted_files() {
                    retained(ui, &mut self.viewer, files, false);
                }
                #[cfg(all(target_os = "linux", feature = "linux-recording"))]
                if self.recorder.slice_failure && self.recorder.short_audio_slice {
                    ui.horizontal_wrapped(|ui| {
                        if ui.add_enabled(can_retry, egui::Button::new("Preview with default time slice"))
                            .on_hover_text("Choose a source again. Recording waits for Record or F9.")
                            .clicked()
                        {
                            retry = Some(Retry::InheritedSlice);
                        }
                        ui.label(RichText::new("Turns off Short audio time slice.").color(MUTED));
                    });
                }
                #[cfg(all(target_os = "linux", feature = "linux-recording"))]
                if let Some(failure) = self.recorder.cursor_failure {
                    use studio_platform::linux::CursorFailure;
                    let option = match (failure, self.cursor) {
                        (CursorFailure::CannotInclude, true) => Some((false, "Preview without cursor", "Hides the cursor in the preview and recording.")),
                        (CursorFailure::CannotHide, false) => Some((true, "Preview with cursor", "Your pointer will be visible in the preview and recording.")),
                        _ => None,
                    };
                    if let Some((cursor, label, note)) = option {
                        ui.horizontal_wrapped(|ui| {
                            if ui.add_enabled(can_retry, egui::Button::new(label))
                                .on_hover_text("Choose a source again. Recording waits for Record or F9.")
                                .clicked()
                            {
                                retry = Some(Retry::Cursor(cursor));
                            }
                            ui.label(RichText::new(note).color(MUTED));
                        });
                    }
                }
                #[cfg(any(windows, all(target_os = "linux", feature = "linux-recording"), all(target_os = "macos", feature = "macos-recording")))]
                if self.recorder.failed_microphone_pin {
                    ui.horizontal_wrapped(|ui| {
                        if ui.add_enabled(can_retry, egui::Button::new("Preview with default mic"))
                            .on_hover_text("Release the original microphone and choose a source again. Recording waits for Record or F9.")
                            .clicked()
                        {
                            retry = Some(Retry::DefaultMicrophone);
                        }
                        ui.label(RichText::new("Turns off Keep the same microphone.").color(MUTED));
                    });
                }
                if AVAILABLE
                    && self.recorder.mode() == studio_recorder::RecordingMode::FullHd30
                    && self.recorder.suggested_profile == Some(RecordingProfile::Hd30)
                {
                    ui.horizontal_wrapped(|ui| {
                        if ui.add_enabled(can_retry, egui::Button::new("Preview at 720p"))
                            .on_hover_text("Switch to 1280 × 720 at 30 fps and choose a source again.")
                            .clicked()
                        {
                            retry = Some(Retry::LowerResolution);
                        }
                        ui.label(RichText::new("Lower resolution may reduce CPU load.").color(MUTED));
                    });
                }
                #[cfg(all(target_os = "linux", feature = "linux-recording"))]
                if self.recorder.rate_failure == Some(self.recorder.mode()) && self.recorder.hardware().is_none() {
                    ui.horizontal_wrapped(|ui| {
                        if ui.add_enabled(can_retry, egui::Button::new("Preview at 30 fps"))
                            .on_hover_text("Keep this resolution and check the software encoder again.")
                            .clicked()
                        {
                            retry = Some(Retry::LowerRate);
                        }
                        ui.label(RichText::new("Keep the resolution and reduce CPU load.").color(MUTED));
                    });
                }
                #[cfg(all(target_os = "linux", feature = "linux-recording"))]
                if self.recorder.offer_software() {
                    ui.horizontal_wrapped(|ui| {
                        if ui.add_enabled(can_retry, egui::Button::new("Try OpenH264 at 720p30"))
                            .on_hover_text("Check CPU encoding at 1280 × 720 and 30 fps, then choose a source for a new preview.")
                            .clicked()
                        {
                            retry = Some(Retry::Software);
                        }
                        ui.label(RichText::new("Uses CPU encoding. Recording waits for Record or F9.").color(MUTED));
                    });
                }
                if AVAILABLE && let Some(recovery) = &self.recorder.folder_recovery {
                    ui.horizontal_wrapped(|ui| {
                        browse = ui.add_enabled(!self.picker.busy() && !self.confirm,
                            egui::Button::new("Choose folder…")).clicked();
                        if self.picker.pending() {
                            ui.label("Waiting for folder selection.");
                        } else if let Some(notice) = self.picker.notice {
                            ui.label(notice);
                        } else if recovery.parent == std::path::Path::new(&self.folder) {
                            ui.label(recovery.advice);
                        } else if self.folder.trim().is_empty() {
                            ui.label("Enter or choose an existing folder.");
                        } else {
                            ui.label(format!("Retry preview will use {}", self.folder));
                        }
                    });
                }
                if let Some(text) = &self.recorder.interrupted_audio {
                    super::audio_report::copy_interrupted(ui, text, false);
                }
                if let Some(text) = &self.recorder.encoder_report {
                    super::encoder::report(ui, text, false);
                }
                details(ui, message);
                if AVAILABLE {
                    ui.add_space(4.0);
                    let hint = match (self.recorder.deadline, self.recorder.retry_hint) {
                        (Some(_), _) => String::new(),
                        (_, Some(text)) => format!("{text} "),
                        _ => "Check your settings and save folder. ".to_owned(),
                    };
                    ui.label(RichText::new(format!("{hint}{preview_notice} A new recording uses a separate folder.")).color(MUTED));
                }
            });
        if browse {
            self.choose_folder(ui.ctx());
        }
        if let Some(action) = retry {
            match action {
                Retry::Current => {}
                #[cfg(all(target_os = "linux", feature = "linux-recording"))]
                Retry::Cursor(cursor) => self.cursor = cursor,
                #[cfg(all(target_os = "linux", feature = "linux-recording"))]
                Retry::InheritedSlice => self.recorder.short_audio_slice = false,
                #[cfg(any(
                    windows,
                    all(target_os = "linux", feature = "linux-recording"),
                    all(target_os = "macos", feature = "macos-recording")
                ))]
                Retry::DefaultMicrophone => self.recorder.keep_microphone(false),
                Retry::LowerResolution => self.recorder.set_profile(RecordingProfile::Hd30),
                #[cfg(all(target_os = "linux", feature = "linux-recording"))]
                Retry::LowerRate => self.recorder.set_profile(self.recorder.profile()),
                #[cfg(all(target_os = "linux", feature = "linux-recording"))]
                Retry::Software => {
                    self.recorder.set_hardware(None);
                    self.recorder.set_profile(RecordingProfile::Hd30);
                }
            }
            self.select_source();
            ui.ctx().request_repaint();
        }
        ui.add_space(14.0);
    }

    pub(super) fn previous_failure(&mut self, ui: &mut Ui) {
        let Some(report) = &self.recorder.previous_failure else {
            return;
        };
        let mut dismiss = false;
        if let Some(files) = &report.published {
            retained(ui, &mut self.viewer, files, true);
        }
        ui.collapsing("Previous failed recording", |ui| {
            ui.horizontal_wrapped(|ui| {
                if ui.button("Copy previous details").clicked() {
                    ui.ctx().copy_text(report.message.clone());
                }
                if let Some(text) = &report.audio_report {
                    super::audio_report::copy_interrupted(ui, text, true);
                }
                dismiss = ui
                    .button("Dismiss report")
                    .on_hover_text("Forget this message. Files stay on disk.")
                    .clicked();
            });
            if let Some(stage) = report.deadline {
                let (summary, _) = deadline_advice(stage, report.queue_sync);
                ui.label(RichText::new(summary).color(super::AMBER));
            }
            if let Some(text) = &report.encoder_report {
                super::encoder::report(ui, text, true);
            }
            details(ui, &report.message);
        });
        if dismiss {
            self.recorder.previous_failure = None;
        }
    }
}

fn details(ui: &mut Ui, message: &str) {
    ui.add(
        egui::Label::new(RichText::new(message).color(INK))
            .wrap()
            .selectable(true),
    );
}

#[cfg(test)]
pub(super) fn click_text(
    ctx: &egui::Context,
    desktop: &mut Desktop,
    text: &str,
) -> egui::FullOutput {
    let (rendered, _) = super::draw(ctx, desktop, None, false);
    let position = rendered
        .shapes
        .iter()
        .find_map(|shape| match &shape.shape {
            egui::Shape::Text(label) if label.galley.text() == text => {
                Some(label.visual_bounding_rect().center())
            }
            _ => None,
        })
        .unwrap_or_else(|| panic!("Missing {text}"));
    let mut input = egui::RawInput {
        screen_rect: Some(egui::Rect::from_min_size(
            egui::Pos2::ZERO,
            egui::vec2(900.0, 600.0),
        )),
        ..Default::default()
    };
    input.events.push(egui::Event::PointerMoved(position));
    for pressed in [true, false] {
        input.events.push(egui::Event::PointerButton {
            pos: position,
            pressed,
            button: egui::PointerButton::Primary,
            modifiers: Default::default(),
        });
    }
    let mut output = ctx.run_ui(input, |ui| desktop.view(ui));
    output.textures_delta.clear();
    output
}

/// The private bus advertises exactly one cursor mode throughout this run.
#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
pub(super) fn cursor_private(ctx: &egui::Context, desktop: &mut Desktop, include: bool) {
    use std::time::{Duration, Instant};
    use studio_platform::linux::CursorFailure;
    let (failure, button) = if include {
        (CursorFailure::CannotHide, "Preview with cursor")
    } else {
        (CursorFailure::CannotInclude, "Preview without cursor")
    };
    desktop.cursor = !include;
    desktop.select_source();
    let deadline = Instant::now() + Duration::from_secs(6);
    while desktop.recorder.control().is_some() {
        assert!(Instant::now() < deadline);
        crate::draw(ctx, desktop, None, false);
        std::thread::sleep(Duration::from_millis(5));
    }
    assert_eq!(
        desktop.recorder.cursor_failure,
        Some(failure),
        "{:?}",
        desktop.recorder.result
    );
    assert_eq!(desktop.cursor, !include);
    assert_eq!(desktop.recorder.frames, 0);
    assert!(desktop.texture.is_none());
    assert!(std::fs::read_dir(&desktop.folder).unwrap().next().is_none());
    click_text(ctx, desktop, button);
    assert_eq!(desktop.cursor, include);
    assert!(desktop.recorder.cursor_failure.is_none());
    assert!(desktop.recorder.control().unwrap().waiting());
    assert!(!desktop.recorder.repeat_pending());
    assert!(desktop.recording_action().is_none());
    println!("Lite explicitly retried cursor={include} before manual preview.");
}

/// A nonzero nice value in the private session prevents a slice override.
#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
pub(super) fn slice_private(ctx: &egui::Context, desktop: &mut Desktop) {
    use std::time::{Duration, Instant};

    let hold = desktop.recorder.hold_period;
    let latency = desktop.recorder.audio_latency();
    click_text(ctx, desktop, "Short audio time slice (experimental)");
    assert!(desktop.recorder.short_audio_slice);
    desktop.select_source();
    let deadline = Instant::now() + Duration::from_secs(8);
    while desktop.recorder.control().is_some() {
        assert!(Instant::now() < deadline);
        crate::draw(ctx, desktop, None, false);
        std::thread::sleep(Duration::from_millis(5));
    }
    assert!(desktop.recorder.slice_failure);
    assert_eq!(desktop.recorder.frames, 0);
    assert!(desktop.texture.is_none());
    assert!(std::fs::read_dir(&desktop.folder).unwrap().next().is_none());
    click_text(ctx, desktop, "Preview with default time slice");
    let control = desktop.recorder.control().unwrap();
    assert!(!control.short_audio_slice());
    assert_eq!(control.linux_quantum_lock(), hold);
    assert_eq!(control.audio_latency(), latency);
    assert!(control.waiting() && desktop.recording_action().is_none());
    assert!(!desktop.recorder.slice_failure && !desktop.recorder.short_audio_slice);
    println!("Lite restarted preview with inherited scheduling.");
}

/// The private portal pauses only the first GStreamer preflight. The
/// recorder must return its real typed timeout before any selection.
#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
pub(super) fn rate_private(ctx: &egui::Context, desktop: &mut Desktop) {
    use std::time::{Duration, Instant};
    use studio_recorder::RecordingMode::{Hd30, Hd60};
    click_text(ctx, desktop, "60 fps");
    assert_eq!(desktop.recorder.mode(), Hd60);
    desktop.select_source();
    let deadline = Instant::now() + Duration::from_secs(6);
    while desktop.recorder.control().is_some() {
        assert!(Instant::now() < deadline);
        crate::draw(ctx, desktop, None, false);
        std::thread::sleep(Duration::from_millis(5));
    }
    assert_eq!(desktop.recorder.rate_failure, Some(Hd60));
    assert_eq!(desktop.recorder.deadline, None);
    let error = desktop
        .recorder
        .result
        .as_ref()
        .unwrap()
        .as_ref()
        .unwrap_err();
    assert!(
        error.contains("720p60 preflight exceeded the 64-frame budget"),
        "{error}"
    );
    assert_eq!(desktop.recorder.frames, 0);
    assert!(desktop.texture.is_none());
    assert!(std::fs::read_dir(&desktop.folder).unwrap().next().is_none());
    click_text(ctx, desktop, "Preview at 30 fps");
    let control = desktop.recorder.control().unwrap();
    assert_eq!(control.mode(), Hd30);
    assert_eq!(control.required_backend(), None);
    assert!(control.waiting() && !desktop.recorder.repeat_pending());
    assert!(desktop.recording_action().is_none());
    assert_eq!(desktop.recorder.rate_failure, None);
    println!("Lite retried 720p60 preflight timeout after explicit 720p30 preview choice.");
}

// The report and settings share a scrolling pane in the 900 × 600 test window.
#[cfg(test)]
pub(super) fn scroll_report(ctx: &egui::Context, desktop: &mut Desktop, pages: f32) {
    use egui::{Event, MouseWheelSource, MouseWheelUnit, TouchPhase};
    for phase in [TouchPhase::Start, TouchPhase::Move, TouchPhase::End] {
        let input = egui::RawInput {
            events: vec![
                Event::PointerMoved(egui::pos2(450.0, 200.0)),
                Event::MouseWheel {
                    unit: MouseWheelUnit::Page,
                    delta: egui::vec2(0.0, pages),
                    phase,
                    source: MouseWheelSource::Trackpad,
                    modifiers: Default::default(),
                },
            ],
            ..Default::default()
        };
        ctx.run_ui(input, |ui| desktop.view(ui))
            .textures_delta
            .clear();
    }
}

/// Exercise a real missing hardware plugin and a working OpenH264 session in
/// the same process. Never try an installed GPU or open a second portal.
#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
pub(super) fn hardware_private(ctx: &egui::Context, desktop: &mut Desktop) {
    use std::time::{Duration, Instant};
    use studio_platform::linux_codecs::hardware::{Backend, Registration};
    use studio_recorder::RecordingMode::{FullHd30, FullHd60, Hd30, Hd60};
    assert!(matches!(
        Backend::Va.registration().unwrap(),
        Registration::MissingPlugin
    ));
    click_text(ctx, desktop, "1080p");
    click_text(ctx, desktop, "60 fps");
    click_text(ctx, desktop, "OpenH264 (CPU)");
    crate::draw(ctx, desktop, None, false);
    click_text(ctx, desktop, "VA-API");
    assert_eq!(desktop.recorder.mode(), FullHd60);
    assert_eq!(desktop.recorder.hardware(), Some(Backend::Va));
    desktop.select_source();
    let deadline = Instant::now() + Duration::from_secs(3);
    while desktop.recorder.control().is_some() {
        assert!(Instant::now() < deadline);
        crate::draw(ctx, desktop, None, false);
        std::thread::sleep(Duration::from_millis(5));
    }
    assert!(desktop.recorder.offer_software());
    assert_eq!(desktop.recorder.frames, 0);
    assert!(desktop.texture.is_none());
    // Exercise the actual settings controls while the failure stays visible.
    for (label, mode) in [
        ("30 fps", FullHd30),
        ("720p", Hd30),
        ("60 fps", Hd60),
        ("1080p", FullHd60),
    ] {
        scroll_report(ctx, desktop, -1.0);
        click_text(ctx, desktop, label);
        assert_eq!(desktop.recorder.mode(), mode);
        assert_eq!(desktop.recorder.hardware(), Some(Backend::Va));
        assert!(desktop.recorder.control().is_none());
        scroll_report(ctx, desktop, 1.0);
        let (rendered, _) = crate::draw(ctx, desktop, None, false);
        let offered = rendered.shapes.iter().any(
            |shape| matches!(&shape.shape, egui::Shape::Text(label) if label.galley.text() == "Try OpenH264 at 720p30")
        );
        assert_eq!(offered, mode == FullHd60);
    }
    assert!(std::fs::read_dir(&desktop.folder).unwrap().next().is_none());
    click_text(ctx, desktop, "Try OpenH264 at 720p30");
    let control = desktop.recorder.control().unwrap();
    assert!(control.waiting() && !desktop.recorder.repeat_pending());
    assert_eq!(control.mode(), Hd30);
    assert_eq!(control.required_backend(), None);
    assert!(desktop.recording_action().is_none());
    println!("Lite retried missing 1080p60 vah264enc with explicit 720p30 OpenH264 preview.");
}

#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
pub(super) enum Interruption {
    Access,
    Input(&'static str),
    AudioServer,
    Playout { before_first_cut: bool },
}

#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
pub(super) struct PriorTake {
    pub folder: std::path::PathBuf,
    bytes: super::repeat::Snapshot,
    message: String,
    audio: String,
    mode: studio_recorder::RecordingMode,
    segments: u32,
    duration: std::time::Duration,
}

#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
impl PriorTake {
    pub fn verify(&self, ctx: &egui::Context, desktop: &mut Desktop) {
        assert!(
            super::repeat::snapshot(&self.folder) == self.bytes,
            "retry changed the original files"
        );
        let previous = desktop.recorder.previous_failure.as_ref().unwrap();
        assert_eq!(previous.message, self.message);
        assert_eq!(previous.audio_report.as_ref(), Some(&self.audio));
        if desktop.recorder.has_saved_take() {
            let clipped = desktop
                .recorder
                .saved_clipping
                .map_or(0, |clip| clip.frames);
            println!("Lite replacement clipping: {clipped} stereo frames");
        }
        let files = previous.published.as_ref().unwrap();
        assert_eq!(files.folder.as_ref(), Some(&self.folder));
        assert_eq!(files.mode, self.mode);
        assert_eq!(files.count.get(), self.segments);
        assert_eq!(files.video_duration, self.duration);
        let gap_label = files.input_gap.map(gap_summary);

        // A second failure scrolls the new report to the top. Preserve its
        // cause even if a later assertion about the archived UI fails.
        let (mut collapsed, _) = super::draw(ctx, desktop, None, false);
        if let Some(Err(error)) = &desktop.recorder.result {
            println!(
                "Lite replacement failure: {}",
                error.lines().next().unwrap_or_default()
            );
            for _ in 0..32 {
                // Leave room below the heading for the copy buttons.
                if collapsed.shapes.iter().any(|s| {
                    matches!(&s.shape, egui::Shape::Text(t)
                    if t.galley.text() == "Previous failed recording"
                    && s.clip_rect.contains_rect(t.visual_bounding_rect())
                    && t.visual_bounding_rect().bottom() < s.clip_rect.bottom() - 90.0)
                }) {
                    break;
                }
                scroll_report(ctx, desktop, -0.1);
                (collapsed, _) = super::draw(ctx, desktop, None, false);
            }
        }
        assert!(collapsed.platform_output.commands.is_empty());
        let parent = self.folder.parent().unwrap().to_str().unwrap();
        super::fonts::check_destination(ctx, &collapsed, parent);
        let duration = super::session::video_duration_label(self.duration);
        let summary = format!(
            "Earlier take  ·  {}  ·  {}",
            self.mode.name(),
            super::segment_label(self.segments)
        );
        for expected in [&duration, &summary].into_iter().chain(gap_label.as_ref()) {
            assert!(collapsed.shapes.iter().any(|s| matches!(&s.shape, egui::Shape::Text(t)
                if t.galley.text() == expected && s.clip_rect.contains_rect(t.visual_bounding_rect()))),
                "missing retained label: {expected}");
        }
        let copied = click_text(ctx, desktop, "Copy previous folder path");
        assert!(matches!(copied.platform_output.commands.as_slice(),
            [egui::OutputCommand::CopyText(text)] if Some(text.as_str()) == self.folder.to_str()));
        let animation = ctx.global_style().animation_time;
        ctx.global_style_mut(|style| style.animation_time = 0.0);
        let opened = click_text(ctx, desktop, "Previous failed recording");
        assert!(opened.platform_output.commands.is_empty());
        let copied = click_text(ctx, desktop, "Copy previous details");
        assert!(matches!(copied.platform_output.commands.as_slice(),
            [egui::OutputCommand::CopyText(text)] if text == &self.message));
        let copied = click_text(ctx, desktop, "Copy previous audio report");
        assert!(matches!(copied.platform_output.commands.as_slice(),
            [egui::OutputCommand::CopyText(text)] if text == &self.audio));
        // Keep the recording directory, failure and absolute clocks out of
        // the archived input comparison. The retry has its own input rows.
        let pause_retry = std::env::var_os("RUSTSTUDIO_PRIVATE_PAUSE_RETRY").is_some();
        for row in self.audio.lines() {
            if row.starts_with("Input timestamp gaps  ·")
                || row.starts_with("PipeWire dequeue  ·")
                || (pause_retry
                    && (row.starts_with("Rejected repeated starts  ·")
                        || row.starts_with("First rejected repeat  ·")
                        || row.starts_with("Return to first rejected repeat  ·")
                        || row.starts_with("First repeat dispatch  ·")
                        || row.starts_with("First all-zero return positions  ·")
                        || row.starts_with("First all-zero return clock  ·")
                        || row.starts_with("Pause-marked gaps  ·")
                        || row.starts_with("Pause and EMPTY  ·")
                        || row.starts_with("PipeWire stream pause  ·")
                        || row.starts_with("Short PipeWire packets  ·")))
            {
                println!("Lite archived {row}");
            } else if pause_retry && row.starts_with("Clock estimate  ·") {
                println!("Lite prior clock {row}");
            } else if row.starts_with("Missing through end of mix  ·") {
                println!("Lite trailing loss {row}");
            }
        }
        click_text(ctx, desktop, "Previous failed recording");
        ctx.global_style_mut(|style| style.animation_time = animation);
        println!("Lite retained {summary}  ·  {duration}");
    }
}

/// Run only inside the private-graph integration test. Start the first take,
/// observe the real loss report and click the same button used by Lite.
#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
pub(super) fn retry_private(
    ctx: &egui::Context,
    desktop: &mut Desktop,
    cause: Interruption,
    refused_pin: Option<&str>,
) -> PriorTake {
    use super::{State, draw};
    use std::time::{Duration, Instant};
    use studio_recorder::RecordingMode::{Hd30, Hd60};
    if matches!(cause, Interruption::Playout { .. }) {
        click_text(ctx, desktop, "60 fps");
        assert_eq!(desktop.recorder.mode(), Hd60);
    }
    desktop.select_source();
    let signal = desktop.recorder.control().unwrap().clone();
    let deadline = Instant::now() + Duration::from_secs(10);
    let mut started = false;
    while desktop.recorder.control().is_some() {
        assert!(Instant::now() < deadline, "first take did not fail");
        let start =
            !started && desktop.texture.is_some() && desktop.peaks.iter().all(|&p| p > 0.02);
        started |= start;
        draw(ctx, desktop, start.then_some(egui::Key::F9), false);
        std::thread::sleep(Duration::from_millis(25));
    }
    assert!(started && desktop.failure_visible);
    assert!(matches!(desktop.recorder.state(), State::Failed(_)));
    assert!(desktop.can_retry() && desktop.texture.is_none());
    let message = desktop
        .recorder
        .result
        .as_ref()
        .unwrap()
        .as_ref()
        .unwrap_err()
        .clone();
    let deadline_phase = desktop.recorder.deadline;
    let button = match cause {
        Interruption::Access => {
            assert!(desktop.recorder.failed_microphone_pin);
            assert!(desktop.recorder.fixed_microphone().unwrap().is_bound());
            let hint = desktop.recorder.retry_hint.unwrap();
            assert!(hint.contains("audio permissions") && message.contains(hint));
            "Retry preview"
        }
        Interruption::AudioServer => {
            let hint = desktop.recorder.retry_hint.unwrap_or_default();
            assert!(
                hint.contains("PipeWire"),
                "Missing service advice: {message}"
            );
            "Retry preview"
        }
        Interruption::Input(hint) => {
            let advice = desktop.recorder.retry_hint.unwrap_or_default();
            assert!(
                advice.contains(hint),
                "Expected a {hint} interruption. Actual failure: {message}"
            );
            if desktop.recorder.fixed_microphone().is_some() {
                assert!(advice.contains("original microphone"));
            }
            "Retry preview"
        }
        Interruption::Playout { .. } => {
            assert_eq!(desktop.recorder.rate_failure, Some(Hd60), "{message}");
            assert!(
                message.contains("Software 720p60 missed the 100 ms playout limit"),
                "{message}"
            );
            assert!(desktop.recorder.retry_hint.is_none());
            assert!(desktop.recorder.fixed_microphone().is_some());
            "Preview at 30 fps"
        }
    };
    assert_eq!(
        deadline_phase.is_some(),
        matches!(cause, Interruption::Playout { .. }),
        "{message}"
    );
    if let Some(stage) = deadline_phase {
        let (frame, _) = draw(ctx, desktop, None, false);
        let (summary, advice) = deadline_advice(stage, desktop.recorder.queue_sync);
        for expected in [summary, advice] {
            assert!(frame.shapes.iter().any(|s| matches!(&s.shape, egui::Shape::Text(t)
                if t.galley.text() == expected && s.clip_rect.contains_rect(t.visual_bounding_rect()))),
                "missing deadline guidance: {expected}");
        }
        println!("Lite deadline phase: {stage:?}");
    }
    if let Some(pin) = desktop.recorder.fixed_microphone() {
        assert!(pin.is_bound());
        assert!(desktop.preview_notice().contains("the fixed microphone"));
        assert!(
            desktop
                .microphone_lock_help()
                .contains("require the original microphone")
        );
    }
    assert_eq!(desktop.recorder.suggested_profile, None);
    let files = desktop
        .recorder
        .interrupted_files()
        .expect("missing published MP4 summary");
    assert_eq!(files.mode, desktop.recorder.mode());
    let published = format!(
        "Published video {} segments={} duration_ms={}",
        files.mode.name(),
        files.count,
        files.video_duration.as_millis()
    );
    assert_eq!(
        message
            .lines()
            .filter(|line| line.starts_with("Published video"))
            .collect::<Vec<_>>(),
        [published.as_str()]
    );
    match cause {
        Interruption::Playout { before_first_cut } => {
            // The failed slot never entered the encoder. A clean drain seals
            // the accepted prefix, including the two black lead-in pictures.
            let frames = desktop.recorder.frames;
            assert!(frames > 0);
            let pictures = frames + 2;
            assert_eq!(pictures <= 60, before_first_cut, "{message}");
            assert!(
                message.contains(&format!("Saved all {frames} submitted frames.")),
                "{message}"
            );
            assert!(!message.contains(".partial.mp4"), "{message}");
            assert_eq!(files.count.get(), pictures.div_ceil(60));
            assert_eq!(
                files.video_duration.as_nanos(),
                u128::from(pictures) * 1_000_000_000 / 60
            );
        }
        Interruption::Input(_) | Interruption::AudioServer | Interruption::Access => {
            let confirmed = files.count.get();
            if desktop.recorder.aac_preroll && confirmed == 2 {
                assert!(message.contains("Published MP4 files: 00001.mp4 through 00002.mp4"));
                assert!(message.contains("00003.partial.mp4"), "{message}");
            } else {
                assert!(message.contains("Published MP4: 00001.mp4"), "{message}");
                assert!(message.contains("00002.partial.mp4"), "{message}");
                assert_eq!(confirmed, 1);
            }
            assert_eq!(files.video_duration, Duration::from_secs(confirmed.into()));
        }
    }
    if let Interruption::Input(hint) = cause
        && hint != "screen sharing"
    {
        let channel = if hint == "microphone" {
            "Microphone"
        } else {
            "System"
        };
        assert_eq!(message.matches("Interrupted mix (").count(), 1, "{message}");
        assert!(
            message.contains(&format!("{channel} missing ")),
            "{message}"
        );
    }
    let (mode, segments, duration) = (files.mode, files.count.get(), files.video_duration);
    let audio = desktop.recorder.interrupted_audio.clone().unwrap();
    if std::env::var_os("RUSTSTUDIO_PRIVATE_PAUSE_RETRY").is_some() {
        super::audio_report::print_retry_returns(&signal.input_diagnostics().unwrap());
    }
    super::audio_report::check_worker_timing(&audio, &signal);
    super::audio_report::check_interrupted_tail(&signal, &audio);
    assert!(audio.starts_with(&format!("Interrupted take audio  ·  {}", mode.name())));
    assert_eq!(audio.matches("Input timestamp gaps  ·").count(), 2);
    assert_eq!(audio.matches("Input activity  ·").count(), 2);
    for line in audio
        .lines()
        .filter(|line| line.starts_with("Input activity  ·"))
    {
        println!("Lite interrupted {line}");
    }
    assert_eq!(audio.matches("PipeWire dequeue  ·").count(), 2);
    assert_eq!(audio.matches("Clock estimate  ·").count(), 2);
    let submitted = u64::from(signal.frames()) * u64::from(mode.ticks_per_frame());
    assert!(audio.contains(&format!("{submitted} stereo frames sent to the encoder.")));
    // The private Linux source has one 1600-sample black lead-in per take.
    // A clean deadline drain saves every submission. Losing the input
    // instead leaves only the complete one-second files confirmed.
    let saved = match cause {
        Interruption::Playout { .. } => submitted,
        Interruption::Input(_) | Interruption::AudioServer | Interruption::Access => u64::from(segments) * 48_000 - 1_600,
    };
    let outside = submitted.checked_sub(saved).unwrap();
    assert!(audio.contains(&format!(
        "{saved} within published video, {outside} outside"
    )));
    println!(
        "Lite submitted audio: {submitted} stereo frames, {saved} published, {outside} outside"
    );
    if let Some(clip) = signal.submitted_clipping() {
        println!(
            "Lite submitted clipping: {submitted} stereo frames, {} clipped, first {}",
            clip.frames, clip.first
        );
        assert!(audio.contains(&format!("Clipped  ·  {} stereo frame", clip.frames)));
        assert!(audio.contains(&format!(
            "(frame {} from the first submitted sample",
            clip.first
        )));
    } else {
        assert!(audio.contains("No clipping detected in submitted audio."));
    }
    assert!(!audio.contains(&desktop.folder) && !audio.contains("tone-mic"));
    if let Some(mix) = signal.interrupted_mix() {
        assert!(audio.contains(&mix));
    }
    let copied = click_text(ctx, desktop, "Copy interrupted audio report");
    assert!(matches!(copied.platform_output.commands.as_slice(),
        [egui::OutputCommand::CopyText(text)] if text == &audio));
    let timing = desktop.recorder.encoder_report.clone().unwrap();
    assert!(timing.starts_with("Interrupted take  ·  May include unsaved frames"));
    if desktop.recorder.aac_preroll {
        let edits = signal.linux_aac_edit_report().unwrap();
        assert_eq!(timing.lines().filter(|line| *line == edits).count(), 1);
        assert!(!audio.contains("Published AAC extends "));
        assert_eq!(
            audio.matches("AAC preroll").count(),
            usize::from(signal.completed_segments() > 1)
        );
        println!("{edits}");
    }
    let segment = signal.slowest_finalization().unwrap();
    assert!((1..=segments).contains(&segment.segment));
    assert!(timing.contains(&studio_recorder::finalization_report(segment)));
    super::encoder::check_file_sync(&signal, &timing);
    let pictures = timing
        .lines()
        .find(|line| line.starts_with("Source pictures: "))
        .unwrap();
    assert_eq!(message.matches(pictures).count(), 1);
    assert!(timing.contains(desktop.recorder.mode().name()));
    super::encoder::check_private_copy(ctx, desktop, false);
    let copied = click_text(ctx, desktop, "Copy details");
    assert!(matches!(copied.platform_output.commands.as_slice(),
        [egui::OutputCommand::CopyText(text)] if text == &message));
    let first = std::fs::read_dir(&desktop.folder)
        .unwrap()
        .next()
        .unwrap()
        .unwrap()
        .path();
    assert!(message.contains(first.to_str().unwrap()));
    {
        let copied = click_text(ctx, desktop, "Copy folder path");
        assert!(copied.platform_output.commands.iter().any(|cmd|
        matches!(cmd, egui::OutputCommand::CopyText(text) if Some(text.as_str()) == first.to_str())));
    }
    println!("Lite first failure: {message}");
    desktop.recorder.trace_recording_gaps = desktop.recorder.trace_preview
        && std::env::var_os("RUSTSTUDIO_PRIVATE_TRACE_REPLACEMENT").as_deref()
            == Some(std::ffi::OsStr::new("1"));
    println!("Lite finished first attempt.");
    let original = super::repeat::snapshot(&first);
    let switch = std::env::var_os("RUSTSTUDIO_PRIVATE_SWITCH_MIC").is_some();
    let button = if switch {
        assert!(matches!(cause, Interruption::Access));
        let root = std::path::PathBuf::from(std::env::var_os("PIPEWIRE_RUNTIME_DIR").unwrap());
        std::fs::File::create_new(root.join("mic-stopped")).unwrap();
        "Preview with default mic"
    } else {
        button
    };
    if switch || matches!(cause, Interruption::AudioServer) {
        let ready = std::path::PathBuf::from(std::env::var_os("PIPEWIRE_RUNTIME_DIR").unwrap())
            .join("audio-ready");
        let deadline = Instant::now() + Duration::from_secs(6);
        while !ready.is_file() {
            assert!(Instant::now() < deadline, "audio graph did not become ready");
            std::thread::sleep(Duration::from_millis(20));
        }
        assert!(desktop.recorder.control().is_none());
    }
    click_text(ctx, desktop, button);
    assert_eq!(desktop.recorder.deadline, None);
    assert_eq!(
        desktop.recorder.previous_failure.as_ref().unwrap().deadline,
        deadline_phase
    );
    if let Some(reason) = refused_pin {
        // Ordinary Retry preview keeps the pin even after the original
        // source disappears or a new server reuses the same serial.
        let deadline = Instant::now() + Duration::from_secs(6);
        while desktop.recorder.control().is_some() {
            assert!(
                Instant::now() < deadline,
                "fixed input unexpectedly resumed"
            );
            draw(ctx, desktop, None, false);
            std::thread::sleep(Duration::from_millis(20));
        }
        assert!(
            desktop.recorder.failed_microphone_pin,
            "{:?}",
            desktop.recorder.result
        );
        assert!(
            desktop.recorder.retry_hint.unwrap().contains(reason),
            "{:?}",
            desktop.recorder.retry_hint
        );
        assert!(desktop.recorder.fixed_microphone().unwrap().is_bound());
        assert_eq!(desktop.recorder.frames, 0);
        assert!(desktop.texture.is_none());
        assert_eq!(std::fs::read_dir(&desktop.folder).unwrap().count(), 1);
        assert_eq!(
            desktop.recorder.previous_failure.as_ref().unwrap().message,
            message
        );
        click_text(ctx, desktop, "Preview with default mic");
        assert!(desktop.recorder.fixed_microphone().is_none());
        println!(
            "Lite refused the old microphone and requested the default input by explicit choice."
        );
    }
    assert!(desktop.texture.is_none());
    assert!(desktop.recorder.retry_hint.is_none());
    assert!(desktop.recorder.saved_inputs.is_none());
    if switch {
        assert!(desktop.recorder.fixed_microphone().is_none());
        assert!(desktop.microphone_lock_help().starts_with("Each selection"));
        assert!(desktop.preview_notice().contains("the default microphone"));
        println!("Lite requested the default input after source access loss by explicit choice.");
    } else if matches!(cause, Interruption::Access) {
        assert!(desktop.recorder.fixed_microphone().unwrap().is_bound());
        assert!(!desktop.recorder.failed_microphone_pin);
        println!("Lite retried with the fixed microphone after source access loss.");
    }
    let control = desktop.recorder.control().unwrap();
    assert!(control.waiting() && !desktop.recorder.repeat_pending());
    assert_eq!(control.mode(), Hd30);
    assert_eq!(control.required_backend(), None);
    assert_eq!(desktop.recorder.rate_failure, None);
    if matches!(cause, Interruption::Playout { .. }) {
        println!("Lite chose 720p30 preview after 720p60 interruption.");
    }
    assert!(desktop.recorder.result.is_none());
    let previous = desktop.recorder.previous_failure.as_ref().unwrap();
    assert_eq!(previous.message, message);
    assert!(desktop.recorder.encoder_report.is_none());
    assert_eq!(previous.encoder_report.as_ref(), Some(&timing));
    assert_eq!(previous.audio_report.as_ref(), Some(&audio));
    assert!(desktop.recorder.interrupted_audio.is_none());
    assert_eq!(
        previous
            .published
            .as_ref()
            .and_then(|files| files.folder.as_ref()),
        Some(&first)
    );
    assert_eq!(desktop.recorder.published_folder(), None);
    assert_eq!(desktop.recorder.frames, 0);
    assert_eq!(desktop.recorder.missing, [0; 2]);
    assert_eq!(desktop.recorder.both_missing, 0);
    assert_eq!(desktop.peaks, [0.0; 2]);
    assert_eq!(desktop.rms, [0.0; 2]);
    assert!(desktop.recording_action().is_none());
    PriorTake {
        folder: first,
        bytes: original,
        message,
        audio,
        mode,
        segments,
        duration,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn overlapping_sync() -> studio_core::recording::SyncAtTimeout {
        use std::time::Duration;
        studio_core::recording::SyncAtTimeout {
            segment: 1,
            elapsed: Duration::from_millis(250),
            total: Duration::from_millis(400),
            retry_overlap: Duration::from_millis(100),
        }
    }

    #[test]
    fn drive_advice_requires_a_queue_deadline_and_positive_sync_overlap() {
        use studio_recorder::PlayoutDeadline::{AudioPoll, EncoderQueue};
        let ctx = egui::Context::default();
        let mut app = Desktop::new(false);
        app.recorder.result = Some(Err("MP4 sync at queue timeout: segment 1".into()));
        let mut sync = overlapping_sync();
        let visible = |app: &mut Desktop| {
            crate::draw(&ctx, app, None, false).0.shapes.iter().any(
                |s| matches!(&s.shape, egui::Shape::Text(t) if t.galley.text().contains("Try a local drive")),
            )
        };
        app.recorder.deadline = Some(EncoderQueue);
        assert!(!visible(&mut app));
        app.recorder.queue_sync = Some(sync);
        assert!(visible(&mut app));
        app.recorder.deadline = Some(AudioPoll(1));
        assert!(!visible(&mut app));
        app.recorder.deadline = Some(EncoderQueue);
        sync.retry_overlap = std::time::Duration::ZERO;
        app.recorder.queue_sync = Some(sync);
        assert!(!visible(&mut app));
    }

    #[test]
    fn only_typed_deadlines_show_phase_specific_recovery_guidance() {
        use studio_recorder::PlayoutDeadline::*;
        let ctx = egui::Context::default();
        let mut app = Desktop::new(false);
        app.recorder.result = Some(Err(
            "Linux software encoder queue full at playout deadline".into()
        ));
        let labels = |app: &mut Desktop| {
            crate::draw(&ctx, app, None, false)
                .0
                .shapes
                .iter()
                .filter_map(|s| {
                    if let egui::Shape::Text(t) = &s.shape {
                        return Some(t.galley.text().to_string());
                    }
                    None
                })
                .collect::<Vec<_>>()
        };
        assert!(
            !labels(&mut app)
                .iter()
                .any(|s| s == deadline_advice(EncoderQueue, None).0)
        );
        for phase in [
            BeforePoll(3),
            AudioPoll(141),
            VideoProcessing(7),
            SourcePoll,
            BeforeSubmission,
            EncoderQueue,
        ] {
            app.recorder.deadline = Some(phase);
            let shown = labels(&mut app);
            let (summary, advice) = deadline_advice(phase, None);
            assert!(shown.iter().any(|s| s == summary));
            assert!(shown.iter().any(|s| s == advice));
            assert!(
                !shown
                    .iter()
                    .any(|s| s.contains("Check your settings and save folder"))
            );
            assert!(app.recorder.control().is_none());
        }
    }

    #[test]
    fn interrupted_report_without_a_file_can_be_copied_before_and_after_retry() {
        let ctx = egui::Context::default();
        ctx.all_styles_mut(|style| style.animation_time = 0.0);
        let mut app = Desktop::new(false);
        let interrupted =
            "Interrupted take  ·  May include unsaved frames\nEncoder worker: 12 frames";
        app.recorder.frames = 13;
        app.recorder.result = Some(Err("Disk full".into()));
        app.recorder.encoder_report = Some(interrupted.into());
        let audio = "Interrupted take audio  ·  720p30  ·  48 kHz stereo, before volume";
        app.recorder.interrupted_audio = Some(audio.into());
        let click = |app: &mut Desktop, button, expected: Option<&str>| {
            let frame = click_text(&ctx, app, button);
            match expected {
                None => assert!(frame.platform_output.commands.is_empty()),
                Some(want) => assert!(matches!(frame.platform_output.commands.as_slice(),
                    [egui::OutputCommand::CopyText(text)] if text == want)),
            }
        };
        click(&mut app, "Copy interrupted audio report", Some(audio));
        click(&mut app, "Encoder report", None);
        click(&mut app, "Copy encoder report", Some(interrupted));
        click(&mut app, "Copy details", Some("Disk full"));
        app.recorder.select("", true, 1, 2, [100; 2]);
        assert!(app.recorder.encoder_report.is_none());
        assert!(
            app.recorder
                .previous_failure
                .as_ref()
                .unwrap()
                .published
                .is_none()
        );
        app.recorder.result = Some(Err("Second error".into()));
        assert!(app.recorder.interrupted_audio.is_none());
        app.recorder.interrupted_audio = Some("other audio".into());
        app.recorder.encoder_report = Some("other measurements".into());
        click(&mut app, "Previous failed recording", None);
        click(&mut app, "Copy previous audio report", Some(audio));
        click(&mut app, "Previous encoder report", None);
        click(&mut app, "Copy previous encoder report", Some(interrupted));
        click(&mut app, "Dismiss report", None);
        assert_eq!(
            app.recorder.interrupted_audio.as_deref(),
            Some("other audio")
        );
        assert!(app.recorder.previous_failure.is_none());
        assert_eq!(
            app.recorder.encoder_report.as_deref(),
            Some("other measurements")
        );
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn long_replacement_error_still_allows_verifying_the_original_take() {
        let ctx = egui::Context::default();
        crate::fonts::install(&ctx);
        let root = tempfile::tempdir().unwrap();
        let folder = root.path().join("first");
        std::fs::create_dir(&folder).unwrap();
        std::fs::write(folder.join("00001.mp4"), b"original").unwrap();
        let take = PriorTake {
            bytes: crate::repeat::snapshot(&folder),
            folder: folder.clone(),
            message: "Microphone disconnected".into(),
            audio: "Input timestamp gaps  ·  Microphone".into(),
            mode: studio_recorder::RecordingMode::Hd30,
            segments: 1,
            duration: std::time::Duration::from_secs(1),
        };
        let mut app = Desktop::new(false);
        app.folder = root.path().to_str().unwrap().into();
        app.recorder.previous_failure = Some(crate::session::FailedTake {
            deadline: None,
            queue_sync: None,
            message: take.message.clone(),
            encoder_report: None,
            audio_report: Some(take.audio.clone()),
            published: Some(crate::session::Published {
                input_gap: None,
                video_duration: take.duration,
                count: std::num::NonZeroU32::new(1).unwrap(),
                mode: take.mode,
                folder: Some(folder),
            }),
        });
        let error = format!(
            "Replacement missed its deadline\n{}",
            "Diagnostics\n".repeat(48)
        );
        app.recorder.result = Some(Err(error.clone()));
        take.verify(&ctx, &mut app);
        assert_eq!(app.recorder.result, Some(Err(error)));
    }

    #[test]
    fn previous_report_can_be_copied_or_dismissed_without_changing_current_result() {
        let ctx = egui::Context::default();
        crate::fonts::install(&ctx);
        ctx.all_styles_mut(|style| style.animation_time = 0.0);
        let mut app = Desktop::new(false);
        let old = format!(
            "Published MP4: 00001.mp4\nPublished video 720p60 segments=1 duration_ms=700\nInterrupted mix (48 kHz, before volume). May include unsaved audio.\n{}",
            "Microphone missing 48 frames (1 ms), longest 1 ms at 00:00:00.010\n".repeat(32)
        );
        app.recorder.previous_failure = Some(crate::session::FailedTake {
            deadline: None,
            queue_sync: None,
            message: old.clone(),
            encoder_report: None,
            audio_report: None,
            published: Some(crate::session::Published {
                input_gap: None,
                video_duration: std::time::Duration::from_millis(700),
                count: std::num::NonZeroU32::new(1).unwrap(),
                mode: studio_recorder::RecordingMode::Hd60,
                folder: Some("previous/錄影".into()),
            }),
        });
        app.recorder.result = Some(Ok("Saved new recording".into()));
        let (collapsed, _) = crate::draw(&ctx, &mut app, None, false);
        assert!(collapsed.platform_output.commands.is_empty());
        assert!(
            collapsed
                .shapes
                .iter()
                .any(|s| matches!(&s.shape, egui::Shape::Text(t)
            if t.galley.text() == "Earlier take  ·  720p60  ·  1 MP4 saved  ·  00001.mp4"
                && s.clip_rect.contains_rect(t.visual_bounding_rect())))
        );
        assert!(
            collapsed
                .shapes
                .iter()
                .any(|s| matches!(&s.shape, egui::Shape::Text(t)
            if t.galley.text() == "Saved video  ·  00:00:00.700"
                && s.clip_rect.contains_rect(t.visual_bounding_rect())))
        );
        let copied = click_text(&ctx, &mut app, "Copy previous folder path");
        assert!(copied.platform_output.commands.iter().any(
            |cmd| matches!(cmd, egui::OutputCommand::CopyText(text) if text == "previous/錄影")
        ));
        let opened = click_text(&ctx, &mut app, "Previous failed recording");
        assert!(opened.platform_output.commands.is_empty());
        let copied = click_text(&ctx, &mut app, "Copy previous details");
        assert!(matches!(copied.platform_output.commands.as_slice(),
            [egui::OutputCommand::CopyText(text)] if text == &old));
        click_text(&ctx, &mut app, "Dismiss report");
        assert!(app.recorder.previous_failure.is_none());
        assert_eq!(app.recorder.result, Some(Ok("Saved new recording".into())));
    }

    // The invalid path fails storage preflight before any native picker.
    fn check_failed_preflight(app: &mut Desktop) {
        let start = std::time::Instant::now();
        assert!(app.recorder.control().unwrap().waiting());
        while app.recorder.control().is_some() {
            assert!(start.elapsed() < std::time::Duration::from_secs(3));
            app.recorder.poll();
            std::thread::yield_now();
        }
        assert!(app.recorder.result.as_ref().unwrap().is_err());
        assert_eq!(app.recorder.frames, 0);
    }

    #[test]
    fn missing_repeat_destination_never_arms_a_retry_or_falls_back_to_another_folder() {
        let root = tempfile::tempdir().unwrap();
        let missing = root.path().join("old");
        let mut app = Desktop::new(false);
        app.folder = missing.to_str().unwrap().into();
        app.select_source();
        app.recorder.arm_repeat(None);
        check_failed_preflight(&mut app);
        assert!(!app.recorder.repeat_pending());
        assert!(app.recorder.previous_failure.is_none());
        assert_eq!(
            app.recorder.folder_recovery.as_ref().unwrap().parent,
            missing
        );
        assert_eq!(app.recorder.published_folder(), None);
        let ctx = egui::Context::default();
        let labels = |app: &mut Desktop| {
            super::super::draw(&ctx, app, None, false)
                .0
                .shapes
                .into_iter()
                .filter_map(|shape| {
                    if let egui::Shape::Text(label) = shape.shape {
                        Some(label.galley.text().to_owned())
                    } else {
                        None
                    }
                })
                .collect::<Vec<_>>()
        };
        assert_eq!(
            labels(&mut app).iter().any(|t| t == "Choose folder…"),
            AVAILABLE
        );
        app.folder = root.path().to_str().unwrap().into();
        assert_eq!(
            labels(&mut app)
                .iter()
                .any(|t| t.starts_with("Retry preview will use ")),
            AVAILABLE
        );
        assert!(app.recorder.control().is_none());
        assert!(root.path().read_dir().unwrap().next().is_none());
        app.recorder.launch("other".into(), [100; 2], |_| {
            Err(std::io::ErrorKind::NotFound.into())
        });
        check_failed_preflight(&mut app);
        assert!(app.recorder.folder_recovery.is_none());
        assert!(!labels(&mut app).iter().any(|t| t == "Choose folder…"));
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn cursor_change_requires_explicit_consent_and_only_applies_to_the_failed_setting() {
        use std::{io, num::NonZeroU32};
        use studio_core::recording::RecordingSession;
        use studio_platform::linux::CursorFailure::*;
        let root = tempfile::tempdir().unwrap();
        for (cursor, failure, label) in [
            (true, CannotInclude, "Preview without cursor"),
            (false, CannotHide, "Preview with cursor"),
        ] {
            let ctx = egui::Context::default();
            let mut app = Desktop::new(false);
            app.cursor = cursor;
            app.recorder.keep_microphone(true);
            app.recorder.set_profile(RecordingProfile::FullHd30);
            let fail = |app: &mut Desktop, reason| {
                let path = root.path().join("unused");
                app.recorder.launch(path.clone(), [100; 2], move |control| {
                    let session =
                        RecordingSession::with_profile(&path, NonZeroU32::MIN, control.mode())?;
                    Err(session
                        .progress()
                        .failure(io::Error::new(io::ErrorKind::Unsupported, reason)))
                });
                check_failed_preflight(app);
            };
            let offered = |app: &mut Desktop| {
                crate::draw(&ctx,app,None,false).0.shapes.iter().any(
                    |shape| matches!(&shape.shape,egui::Shape::Text(text) if text.galley.text()==label)
                )
            };
            app.recorder.result = Some(Err(failure.to_string()));
            assert!(!offered(&mut app));
            fail(&mut app, NoSupportedMode);
            assert!(!offered(&mut app));
            assert!(app.recorder.retry_hint.unwrap().contains("desktop portal"));
            fail(&mut app, failure);
            assert!(offered(&mut app));
            assert!(app.recorder.retry_hint.unwrap().contains("pointer"));
            app.cursor = !cursor;
            assert!(!offered(&mut app));
            app.cursor = cursor;
            app.folder.clear();
            click_text(&ctx, &mut app, label);
            assert_eq!(app.cursor, cursor);
            assert!(app.recorder.control().is_none());
            app.folder = root.path().join("missing").to_str().unwrap().into();
            click_text(&ctx, &mut app, "Retry preview");
            assert_eq!(app.cursor, cursor);
            assert!(app.recorder.cursor_failure.is_none());
            assert!(app.recorder.retry_hint.is_none());
            check_failed_preflight(&mut app);
            fail(&mut app, failure);
            click_text(&ctx, &mut app, label);
            assert_eq!(app.cursor, !cursor);
            assert!(app.recorder.cursor_failure.is_none());
            assert_eq!(app.recorder.profile(), RecordingProfile::FullHd30);
            assert!(app.recorder.fixed_microphone().is_some());
            assert!(!app.recorder.repeat_pending());
            check_failed_preflight(&mut app);
            assert!(root.path().read_dir().unwrap().next().is_none());
        }
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn slice_retry_requires_a_rejected_request_and_an_explicit_click() {
        use std::io;
        use std::time::{Duration, Instant};
        use studio_platform::linux::audio::AudioFailure;

        let label = "Preview with default time slice";
        for (requested, typed, action) in [
            (false, true, None),
            (true, false, None),
            (true, true, Some("Retry preview")),
            (true, true, Some(label)),
        ] {
            let mut app = Desktop::new(false);
            let ctx = egui::Context::default();
            app.recorder.short_audio_slice = requested;
            app.recorder.hold_period = true;
            app.recorder.launch("preview".into(), [100; 2], move |_| {
                let error: io::Error =
                    AudioFailure::ShortSlice(io::ErrorKind::Unsupported.into()).into();
                Err(if typed {
                    error
                } else {
                    io::Error::other(error.to_string())
                })
            });
            let deadline = Instant::now() + Duration::from_secs(3);
            while app.recorder.control().is_some() {
                assert!(Instant::now() < deadline);
                app.recorder.poll();
                std::thread::yield_now();
            }
            let offered = |app: &mut Desktop| {
                crate::draw(&ctx, app, None, false).0.shapes.iter().any(
                    |shape| matches!(&shape.shape, egui::Shape::Text(t) if t.galley.text() == label)
                )
            };
            assert_eq!(offered(&mut app), action.is_some());
            let Some(action) = action else { continue };
            app.recorder.short_audio_slice = false;
            assert!(!offered(&mut app));
            app.recorder.short_audio_slice = true;
            app.folder.clear();
            click_text(&ctx, &mut app, label);
            assert!(app.recorder.short_audio_slice);
            assert!(app.recorder.control().is_none());
            app.folder = "invalid\0folder".into();
            click_text(&ctx, &mut app, action);
            assert_eq!(app.recorder.short_audio_slice, action != label);
            assert!(app.recorder.hold_period);
            assert!(!app.recorder.slice_failure);
        }
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn rate_retry_is_explicit_and_scoped_to_the_failed_software_mode() {
        use studio_recorder::RecordingMode::*;
        for (high, lower, other) in [(Hd60, Hd30, FullHd60), (FullHd60, FullHd30, Hd60)] {
            let ctx = egui::Context::default();
            let mut app = Desktop::new(false);
            app.recorder.set_mode(high);
            app.recorder.result = Some(Err("Software timeout".into()));
            app.recorder.frames = 72;
            let offered = |app: &mut Desktop| {
                crate::draw(&ctx, app, None, false).0.shapes.iter().any(
                    |shape| matches!(&shape.shape, egui::Shape::Text(label) if label.galley.text() == "Preview at 30 fps")
                )
            };
            assert!(!offered(&mut app));
            app.recorder.rate_failure = Some(high);
            app.recorder.deadline = Some(studio_recorder::PlayoutDeadline::EncoderQueue);
            app.recorder.queue_sync = Some(overlapping_sync());
            app.recorder.set_mode(other);
            assert!(!offered(&mut app));
            app.recorder.set_mode(high);
            app.folder.clear();
            assert!(offered(&mut app));
            click_text(&ctx, &mut app, "Preview at 30 fps");
            assert_eq!(app.recorder.mode(), high);
            assert!(app.recorder.control().is_none());
            app.folder = "invalid\0folder".into();
            click_text(&ctx, &mut app, "Preview at 30 fps");
            assert_eq!(app.recorder.mode(), lower);
            assert_eq!(app.recorder.deadline, None);
            assert_eq!(app.recorder.queue_sync, None);
            assert_eq!(
                app.recorder.previous_failure.as_ref().unwrap().queue_sync,
                Some(overlapping_sync())
            );
            assert_eq!(
                app.recorder.previous_failure.as_ref().unwrap().deadline,
                Some(studio_recorder::PlayoutDeadline::EncoderQueue)
            );
            assert_eq!(app.recorder.rate_failure, None);
            assert_eq!(
                app.recorder.previous_failure.as_ref().unwrap().message,
                "Software timeout"
            );
            check_failed_preflight(&mut app);
            app.recorder.set_mode(high);
            app.recorder.rate_failure = Some(high);
            app.recorder
                .set_hardware(Some(studio_platform::linux_codecs::hardware::Backend::Va));
            assert!(!offered(&mut app));
            assert!(app.recorder.rate_failure.is_none());
        }
    }

    #[test]
    fn lower_quality_requires_an_explicit_enabled_click_and_matching_advice() {
        if !AVAILABLE {
            return;
        }
        let ctx = egui::Context::default();
        let mut app = Desktop::new(false);
        app.recorder.set_profile(RecordingProfile::FullHd30);
        app.recorder.result = Some(Err("Software timing failure".into()));
        app.recorder.frames = 45;
        let offers_hd = |app: &mut Desktop| {
            super::super::draw(&ctx, app, None, false).0.shapes.iter().any(
                |shape| matches!(&shape.shape, egui::Shape::Text(label) if label.galley.text() == "Preview at 720p")
            )
        };
        assert!(!offers_hd(&mut app));
        app.recorder.suggested_profile = Some(RecordingProfile::Hd30);
        app.recorder.set_profile(RecordingProfile::Hd30);
        assert!(!offers_hd(&mut app));
        app.recorder.set_profile(RecordingProfile::FullHd30);
        app.folder.clear();
        assert!(offers_hd(&mut app));
        click_text(&ctx, &mut app, "Preview at 720p");
        assert_eq!(app.recorder.profile(), RecordingProfile::FullHd30);
        assert_eq!(app.recorder.frames, 45);
        app.folder = "invalid\0folder".into();
        click_text(&ctx, &mut app, "Preview at 720p");
        assert_eq!(app.recorder.profile(), RecordingProfile::Hd30);
        assert_eq!(app.recorder.suggested_profile, None);
        assert_eq!(
            app.recorder.previous_failure.as_ref().unwrap().message,
            "Software timing failure"
        );
        check_failed_preflight(&mut app);
    }

    #[test]
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    fn hardware_retry_with_an_empty_registry() {
        use studio_platform::linux_codecs::hardware::Backend;
        const CHILD: &str = "RUSTSTUDIO_EMPTY_REGISTRY_TEST";
        if std::env::var_os(CHILD).is_none() {
            // GStreamer caches the registry process-wide. Keep the rest of the
            // test suite and the user's registry independent of this test.
            let dir = tempfile::tempdir().unwrap();
            let result = std::process::Command::new(std::env::current_exe().unwrap())
                .args([
                    "--exact",
                    "retry::tests::hardware_retry_with_an_empty_registry",
                    "--nocapture",
                ])
                .env(CHILD, "1")
                .env("GST_PLUGIN_SYSTEM_PATH_1_0", "")
                .env("GST_PLUGIN_PATH_1_0", "")
                .env("GST_REGISTRY_1_0", dir.path().join("registry"))
                .env("DBUS_SESSION_BUS_ADDRESS", "unix:path=/dev/null/no-bus")
                .output()
                .unwrap();
            assert!(
                result.status.success(),
                "{}",
                String::from_utf8_lossy(&result.stderr)
            );
            assert!(String::from_utf8_lossy(&result.stdout).contains("1 passed"));
            return;
        }
        assert_eq!(
            std::env::var("GST_PLUGIN_SYSTEM_PATH_1_0").as_deref(),
            Ok("")
        );
        assert_eq!(
            std::env::var("DBUS_SESSION_BUS_ADDRESS").as_deref(),
            Ok("unix:path=/dev/null/no-bus")
        );
        let root = tempfile::tempdir().unwrap();
        let ctx = egui::Context::default();
        let mut app = Desktop::new(false);
        // Reach the encoder check even when the temporary filesystem lacks
        // the 4.39 GB required for the default one-hour Full HD recording.
        app.minutes = 1;
        let button = "Try OpenH264 at 720p30";
        let offered = |app: &mut Desktop| {
            crate::draw(&ctx, app, None, false).0.shapes.iter().any(
                |shape| matches!(&shape.shape, egui::Shape::Text(label) if label.galley.text() == button)
            )
        };
        for backend in Backend::ALL {
            use studio_recorder::RecordingMode::{FullHd30, FullHd60, Hd30, Hd60};
            app.folder = root.path().to_str().unwrap().into();
            app.recorder.set_mode(FullHd60);
            app.recorder.set_hardware(Some(backend));
            app.recorder.result = Some(Err(format!("{} is not registered", backend.factory())));
            assert!(!offered(&mut app));
            app.select_source();
            check_failed_preflight(&mut app);
            assert!(offered(&mut app), "{:?}", app.recorder.result);
            assert_eq!(app.recorder.hardware(), Some(backend));
            for mode in [FullHd30, Hd60, Hd30] {
                app.recorder.set_mode(mode);
                assert!(!offered(&mut app));
                assert_eq!(app.recorder.hardware(), Some(backend));
                assert!(app.recorder.control().is_none());
            }
            app.recorder.set_mode(FullHd60);
            assert!(offered(&mut app));
            app.folder.clear();
            click_text(&ctx, &mut app, button);
            assert!(app.recorder.control().is_none());
            assert_eq!(app.recorder.hardware(), Some(backend));
            app.folder = root.path().to_str().unwrap().into();
            click_text(&ctx, &mut app, "Retry preview");
            assert_eq!(
                app.recorder.control().unwrap().required_backend(),
                Some(backend)
            );
            check_failed_preflight(&mut app);
            assert_eq!(app.recorder.mode(), FullHd60);
            click_text(&ctx, &mut app, button);
            let control = app.recorder.control().unwrap();
            assert_eq!(control.required_backend(), None);
            assert_eq!(control.mode(), Hd30);
            assert!(!app.recorder.repeat_pending());
            check_failed_preflight(&mut app);
            assert!(!offered(&mut app));
            assert!(
                app.recorder
                    .result
                    .as_ref()
                    .unwrap()
                    .as_ref()
                    .unwrap_err()
                    .contains("openh264enc")
            );
            assert!(root.path().read_dir().unwrap().next().is_none());
        }
    }

    #[test]
    #[cfg(any(
        windows,
        all(target_os = "linux", feature = "linux-recording"),
        all(target_os = "macos", feature = "macos-recording")
    ))]
    fn default_mic_preview_requires_explicit_consent_after_a_failed_pin() {
        let root = tempfile::tempdir().unwrap();
        let mut app = Desktop::new(false);
        let ctx = egui::Context::default();
        let button = "Preview with default mic";
        let fail = |app: &mut Desktop| {
            app.recorder.launch("fixed".into(), [100; 2], |_| {
                #[cfg(target_os = "linux")]
                let failure = studio_platform::linux::audio::AudioFailure::FixedMicrophone;
                #[cfg(any(windows, target_os = "macos"))]
                let failure = studio_platform::FixedMicrophoneError::Changed;
                Err(std::io::Error::other(failure))
            });
            check_failed_preflight(app);
        };
        fail(&mut app);
        assert!(!app.recorder.failed_microphone_pin);
        app.recorder.keep_microphone(true);
        fail(&mut app);
        assert!(app.recorder.failed_microphone_pin);
        app.recorder.keep_microphone(false);
        app.recorder.keep_microphone(true);
        assert!(!app.recorder.failed_microphone_pin);
        fail(&mut app);
        app.folder.clear();
        click_text(&ctx, &mut app, button);
        assert!(app.recorder.fixed_microphone().is_some());
        assert!(app.recorder.control().is_none());
        app.folder = root.path().join("missing").to_str().unwrap().into();
        click_text(&ctx, &mut app, "Retry preview");
        assert!(app.recorder.fixed_microphone().is_some());
        check_failed_preflight(&mut app);
        assert!(!app.recorder.failed_microphone_pin);
        fail(&mut app);
        click_text(&ctx, &mut app, button);
        assert!(app.recorder.fixed_microphone().is_none());
        assert!(!app.recorder.repeat_pending());
        check_failed_preflight(&mut app);
        assert!(root.path().read_dir().unwrap().next().is_none());
    }

    #[test]
    fn ordinary_retry_keeps_the_selected_quality_even_with_advice() {
        if !AVAILABLE {
            return;
        }
        let ctx = egui::Context::default();
        let mut app = Desktop::new(false);
        app.recorder.set_profile(RecordingProfile::FullHd30);
        app.recorder.suggested_profile = Some(RecordingProfile::Hd30);
        app.recorder.result = Some(Err("Late video".into()));
        app.folder = "invalid\0folder".into();
        click_text(&ctx, &mut app, "Retry preview");
        assert_eq!(app.recorder.profile(), RecordingProfile::FullHd30);
        assert_eq!(app.recorder.suggested_profile, None);
        check_failed_preflight(&mut app);
    }

    #[test]
    fn retry_requires_a_failure_and_an_idle_recorder_with_a_folder() {
        let mut app = Desktop::new(false);
        app.folder = "test".into();
        assert!(!app.can_retry());
        app.recorder.result = Some(Err("failed".into()));
        assert_eq!(app.can_retry(), AVAILABLE);
        app.confirm = true;
        assert!(!app.can_retry());
        app.confirm = false;
        app.folder.clear();
        assert!(!app.can_retry());
        if AVAILABLE {
            let ctx = egui::Context::default();
            click_text(&ctx, &mut app, "Retry preview");
            assert!(app.recorder.control().is_none());
        }
    }
}
