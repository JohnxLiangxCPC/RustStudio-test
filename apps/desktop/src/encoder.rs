//! Keep the proposed codec pair distinct from the encoder actually opened.
use super::{AMBER, BG, CORAL, MUTED, PANEL, Recorder, State};
use eframe::egui::{Align2, FontId, Rect, RichText, Ui, vec2};
use studio_recorder::{AVAILABLE, EncoderBacklog, PreviewPause, RecordingEncoder};

pub(super) fn description(encoder: RecordingEncoder) -> String {
    match encoder {
        RecordingEncoder::OpenH264 { .. } => "OpenH264 (software) + VisualOn AAC",
        RecordingEncoder::LinuxHardware { factory, .. } => {
            return format!("{factory} (hardware) + VisualOn AAC");
        }
        RecordingEncoder::MediaFoundationSoftware { .. } => "Microsoft H.264 (software) + AAC",
        RecordingEncoder::VideoToolbox { hardware: true } => "VideoToolbox (hardware) + Apple AAC",
        RecordingEncoder::VideoToolbox { hardware: false } => "VideoToolbox (software) + Apple AAC",
    }
    .to_owned()
}

fn planned(_recorder: &Recorder) -> String {
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    if let Some(backend) = _recorder.hardware() {
        return format!("MP4 target  ·  {} + VisualOn AAC", backend.factory());
    }
    if !AVAILABLE {
        "Recording unavailable"
    } else if cfg!(windows) {
        "MP4 target  ·  Microsoft H.264 + AAC"
    } else if cfg!(target_os = "macos") {
        "MP4 target  ·  VideoToolbox + Apple AAC"
    } else {
        "MP4 target  ·  OpenH264 + VisualOn AAC"
    }
    .to_owned()
}

#[cfg(all(target_os = "linux", feature = "linux-recording"))]
pub(super) fn choose(ui: &mut Ui, recorder: &mut Recorder, editable: bool) {
    use studio_platform::linux_codecs::hardware::Backend;
    // Static choices keep startup and idle rendering independent of GStreamer.
    let name = |choice| match choice {
        None => "OpenH264 (CPU)",
        Some(Backend::Va) => "VA-API",
        Some(Backend::VaLowPower) => "VA-API low power",
        Some(Backend::Nvenc) => "NVIDIA NVENC",
    };
    let mut choice = recorder.hardware();
    ui.horizontal(|ui| {
        ui.label("Encoder");
        ui.add_enabled_ui(editable, |ui| {
            eframe::egui::ComboBox::from_id_salt("linux-h264")
                .selected_text(name(choice))
                .width(161.0)
                .show_ui(ui, |ui| {
                    ui.selectable_value(&mut choice, None, name(None));
                    for backend in Backend::ALL {
                        ui.selectable_value(&mut choice, Some(backend), name(Some(backend)))
                            .on_hover_text(format!(
                                "Require {}. No automatic fallback.",
                                backend.factory()
                            ));
                    }
                })
                .response
                .on_hover_text("Checked before source selection. Applies until you quit.");
        });
    });
    if editable {
        recorder.set_hardware(choice);
    }
}

/// Show only current pressure. A past peak can remain high for an entire take.
pub(super) fn queue_warning(ui: &Ui, picture: Rect, state: State, queue: Option<EncoderBacklog>) {
    let Some(EncoderBacklog { waiting, capacity }) = queue else {
        return;
    };
    // At least three quarters of the queue, rounded up. Leave room for
    // the independent preview pause indicator at the bottom of the image.
    if state != State::Running
        || capacity == 0
        || waiting < capacity - capacity / 4
        || picture.width() < 220.0
        || picture.height() < 96.0
    {
        return;
    }
    let full = waiting == capacity;
    let color = if full { CORAL } else { AMBER };
    let bounds = Rect::from_center_size(picture.center_top() + vec2(0.0, 30.0), vec2(208.0, 40.0));
    let painter = ui.painter().with_clip_rect(picture);
    painter.rect_filled(bounds, 6, BG);
    let label = if full {
        "Encoder queue full"
    } else {
        "Encoder queue high"
    };
    painter.text(
        bounds.center() - vec2(0.0, 4.0),
        Align2::CENTER_CENTER,
        format!("{label}  ·  {waiting}/{capacity}"),
        FontId::proportional(14.0),
        color,
    );
    let mut bar = Rect::from_center_size(bounds.center_bottom() - vec2(0.0, 7.0), vec2(180.0, 3.0));
    painter.rect_filled(bar, 1, PANEL);
    bar.set_width(bar.width() * waiting as f32 / capacity as f32);
    painter.rect_filled(bar, 1, color);
    ui.interact(bounds, ui.scope_id().with("encoder-queue"), eframe::egui::Sense::hover())
        .on_hover_text("Frames are waiting to be encoded. Recording may stop if the queue stays full. Close other demanding apps to help it catch up.");
}

pub(super) fn preview_status(ui: &Ui, rect: Rect, pause: Option<PreviewPause>) {
    let text = match pause {
        None => return,
        Some(PreviewPause::Encoder) => "Preview paused while encoding",
        Some(PreviewPause::Deadline) => "Preview paused to catch up",
    };
    let painter = ui.painter().with_clip_rect(rect);
    let bounds = Rect::from_center_size(rect.center_bottom() - vec2(0.0, 26.0), vec2(240.0, 30.0));
    painter.rect_filled(bounds, 6, BG);
    painter.text(
        bounds.center(),
        Align2::CENTER_CENTER,
        text,
        FontId::proportional(14.0),
        AMBER,
    );
}

/// Snapshot the actual worker and mode before the next selection can change them.
/// Only include counters and codec names, never the destination or input identity.
pub(super) fn take_report(control: &studio_recorder::Control, interrupted: bool) -> Option<String> {
    let recovery = control.encoder_recovery_report();
    let timing = control.encoder_report();
    let pictures = control.picture_use();
    let finalization = control.slowest_finalization();
    if timing.is_none() && recovery.is_none() && pictures.is_none() && finalization.is_none() {
        return None;
    }
    let status = if interrupted {
        "Interrupted take  ·  May include unsaved frames"
    } else {
        "Saved take"
    };
    let mut report = format!(
        "{status}  ·  {}  ·  {}",
        control.mode().name(),
        description(control.encoder()?),
    );
    if let Some(pictures) = pictures {
        report.push('\n');
        report.push_str(&pictures.to_string());
        if let Some(cadence) = pictures.cadence_report(control.mode()) {
            report.push('\n');
            report.push_str(&cadence);
        }
    }
    if let Some(recovered) = recovery {
        report.push('\n');
        report.push_str(recovered);
    }
    if let Some(timing) = timing {
        report.push('\n');
        report.push_str(timing);
    }
    if let Some(sync) = control.file_sync_report() {
        report.push('\n');
        report.push_str(&sync);
    }
    if let Some(segment) = finalization {
        report.push('\n');
        report.push_str(&studio_recorder::finalization_report(segment));
    }
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    if let Some(edits) = control.linux_aac_edit_report() {
        report.push('\n');
        report.push_str(&edits);
    }
    report.push_str(&format!(
        "\nPreview updates skipped  ·  {} for encoder backlog ({} early), {} for deadlines",
        control.preview_skips(),
        control.early_encoder_skips(),
        control.preview_deadline_skips(),
    ));
    Some(report)
}

pub(super) fn report(ui: &mut Ui, text: &str, previous: bool) {
    let (title, copy) = if previous {
        ("Previous encoder report", "Copy previous encoder report")
    } else {
        ("Encoder report", "Copy encoder report")
    };
    ui.collapsing(title, |ui| {
        if ui.button(copy).clicked() {
            ui.ctx().copy_text(text.to_owned());
        }
        ui.label("Repeats reuse the previous source picture. A static screen or a slower source can cause repeats. Frame numbers start at zero.");
        ui.add(eframe::egui::Label::new(text).wrap().selectable(true));
    });
}

#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
pub(super) fn check_file_sync(control: &studio_recorder::Control, report: &str) {
    let sync = control.file_sync_report().expect("completed MP4 sync");
    let lines = report.lines().filter(|line| line.starts_with("MP4 sync "));
    assert!(lines.eq(sync.lines()));
    for line in sync.lines() {
        println!("Lite {line}");
    }
    let peak = control.slowest_finalization().unwrap();
    println!("Lite {}", studio_recorder::finalization_report(peak));
}

#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
pub(super) fn check_private_copy(
    ctx: &eframe::egui::Context,
    app: &mut super::Desktop,
    previous: bool,
) {
    use super::retry::click_text;
    use eframe::egui::OutputCommand;
    let (title, button, expected) = if previous {
        (
            "Previous encoder report",
            "Copy previous encoder report",
            app.recorder
                .previous_failure
                .as_ref()
                .unwrap()
                .encoder_report
                .clone(),
        )
    } else {
        (
            "Encoder report",
            "Copy encoder report",
            app.recorder.encoder_report.clone(),
        )
    };
    let expected = expected.expect("the drained worker must have a report");
    assert!(!expected.contains(&app.folder));
    assert!(!expected.contains("ruststudio-mic") && !expected.contains("tone-mic"));
    // An interruption before the first segment may complete fewer than 12 frames.
    let completed: u32 = expected
        .lines()
        .find_map(|line| line.strip_prefix("Encoder worker: "))
        .and_then(|line| line.split_once(" frames,"))
        .and_then(|(count, _)| count.parse().ok())
        .unwrap();
    assert!(completed > 0);
    assert_eq!(expected.contains("Encoder windows: "), completed >= 12);
    assert_eq!(expected.contains("OpenH264 window "), completed >= 12);
    assert!(expected.contains("Preview updates skipped"));
    assert_eq!(expected.matches("Source pictures: ").count(), 1);
    let animation = ctx.global_style().animation_time;
    ctx.global_style_mut(|style| style.animation_time = 0.0);
    if previous {
        click_text(ctx, app, "Previous failed recording");
    }
    let opened = click_text(ctx, app, title);
    assert!(opened.platform_output.commands.is_empty());
    let copied = click_text(ctx, app, button);
    assert!(matches!(copied.platform_output.commands.as_slice(),
        [OutputCommand::CopyText(text)] if text == &expected));
    click_text(ctx, app, title);
    if previous {
        click_text(ctx, app, "Previous failed recording");
    }
    ctx.global_style_mut(|style| style.animation_time = animation);
}

pub(super) fn status(
    ui: &mut Ui,
    recorder: &Recorder,
    delivery: &super::preview_latency::Delivery,
) {
    let active = recorder.control().and_then(|control| control.encoder());
    let label = active.map(description).unwrap_or_else(|| planned(recorder));
    ui.label(RichText::new(label).size(12.0).color(MUTED))
        .on_hover_ui(|ui| {
            if AVAILABLE {
                ui.label(format!(
                    "MP4 targets  ·  H.264 at {} Mbps  ·  AAC at 128 kbps",
                    recorder.mode().video_bps() / 1_000_000
                ));
            }
            if let Some(control) = recorder.control()
                && let Some(queue) = control.encoder_backlog()
            {
                ui.label(format!(
                    "Encoder queue  ·  {}/{} frames waiting",
                    queue.waiting, queue.capacity
                ));
                if let Some(peak) = control.peak_encoder_window() {
                    let budget = 12_000 / u64::from(recorder.mode().fps());
                    let label = RichText::new(format!(
                        "Slowest 12 frames  ·  {:.1} ms of work for {budget} ms of video",
                        peak.as_secs_f64() * 1000.0
                    ));
                    ui.label(if peak > std::time::Duration::from_millis(budget) {
                        label.color(AMBER)
                    } else {
                        label
                    });
                }
                let early = control.early_encoder_skips();
                worker_stats(
                    ui,
                    control.active_encoder_time(),
                    control.preview_skips(),
                    early,
                );
            }
            if let Some(control) = recorder.control() {
                ui.label(format!(
                    "Preview updates skipped to catch up  ·  {}",
                    control.preview_deadline_skips()
                ));
                delivery_stats(ui, delivery);
                reader_stats(
                    ui,
                    control.preview_reader_skips(),
                    control.expired_previews(),
                );
            }
            #[cfg(any(windows, all(target_os = "linux", feature = "linux-recording")))]
            if let Some(control) = recorder.control()
                && let Some(message) =
                    active.and_then(|encoder| preflight_text(encoder, control.mode()))
            {
                ui.label(message);
            }
        });
}

#[cfg(any(windows, all(target_os = "linux", feature = "linux-recording")))]
fn preflight_text(
    encoder: RecordingEncoder,
    mode: studio_recorder::RecordingMode,
) -> Option<String> {
    let (kind, elapsed) = match encoder {
        RecordingEncoder::LinuxHardware { preflight, .. } => ("Hardware", preflight),
        RecordingEncoder::OpenH264 { preflight }
        | RecordingEncoder::MediaFoundationSoftware { preflight } => ("Software", preflight),
        RecordingEncoder::VideoToolbox { .. } => return None,
    };
    let (frames, blocks) = studio_recorder::preflight_counts(mode);
    Some(format!(
        "{kind} check passed in {:.1} ms for {frames} frames and {blocks} AAC blocks.",
        elapsed.as_secs_f64() * 1000.0
    ))
}

#[cfg(any(windows, all(target_os = "linux", feature = "linux-recording")))]
#[test]
fn preflight_label_matches_the_active_session_rate_and_backend() {
    use studio_recorder::RecordingMode::{FullHd30, FullHd60, Hd30, Hd60};
    let preflight = std::time::Duration::from_micros(123_400);
    for (mode, frames) in [(Hd30, 32), (FullHd30, 32), (Hd60, 64), (FullHd60, 64)] {
        for (encoder, kind) in [
            (
                RecordingEncoder::LinuxHardware {
                    factory: "vah264enc",
                    preflight,
                },
                "Hardware",
            ),
            (RecordingEncoder::OpenH264 { preflight }, "Software"),
        ] {
            assert_eq!(
                preflight_text(encoder, mode),
                Some(format!(
                    "{kind} check passed in 123.4 ms for {frames} frames and 50 AAC blocks."
                ))
            );
        }
    }
    assert_eq!(
        preflight_text(
            RecordingEncoder::MediaFoundationSoftware { preflight },
            FullHd30
        ),
        preflight_text(RecordingEncoder::OpenH264 { preflight }, FullHd30)
    );
    assert_eq!(
        preflight_text(RecordingEncoder::VideoToolbox { hardware: true }, Hd30),
        None
    );
}

fn delivery_stats(ui: &mut Ui, delivery: &super::preview_latency::Delivery) {
    let reads = &delivery.reads;
    if reads.busy != 0 {
        ui.label(format!("Preview reads while busy  ·  {}", reads.busy));
        ui.label(format!(
            "Ready within two retries  ·  {}/{}",
            reads.recovered, reads.runs
        ));
    }
    for (name, phase) in delivery.phases() {
        if let Some(ms) = phase.p95_upper_ms() {
            ui.label(format!("{name} to UI  ·  p95 ≤ {ms} ms"));
            ui.label(format!(
                "New frames over 150 ms  ·  {}/{}",
                phase.over_limit(),
                phase.samples
            ));
            for (stage, count) in [
                "Before conversion",
                "Thumbnail conversion",
                "Waiting for UI",
                "Texture update",
            ]
            .into_iter()
            .zip(phase.crossings)
            {
                if count != 0 {
                    ui.label(format!("Crossed 150 ms  ·  {stage}  ·  {count}"));
                }
            }
        }
        if phase.held > 0 {
            ui.label(format!(
                "{name}  ·  Held frames excluded  ·  {}",
                phase.held
            ));
        }
    }
}

fn worker_stats(ui: &mut Ui, active: Option<std::time::Duration>, skipped: u32, early: u32) {
    if let Some(elapsed) = active {
        let text = RichText::new(format!("Current frame work  ·  {} ms", elapsed.as_millis()));
        ui.label(if elapsed >= studio_recorder::PreviewImage::INTERVAL {
            text.color(AMBER)
        } else {
            text
        });
    } else {
        ui.label("No frame in progress");
    }
    ui.label(format!(
        "Preview updates skipped for encoding  ·  {skipped}"
    ));
    if early > 0 {
        ui.label(format!("Of these, {early} before the queue was half full"));
    }
}

#[test]
fn live_worker_time_and_early_skips_fit_the_encoder_panel() {
    use eframe::egui::{Context, Shape};
    use std::time::Duration;
    let ctx = Context::default();
    let mut output = ctx.run_ui(Default::default(), |ui| {
        ui.set_max_width(320.);
        worker_stats(ui, None, 0, 0);
        worker_stats(ui, Some(Duration::from_micros(99_999)), 1, 0);
        worker_stats(ui, Some(Duration::from_millis(100)), 5, 2);
    });
    output.textures_delta.clear();
    let labels: Vec<_> = output
        .shapes
        .iter()
        .filter_map(|shape| {
            let Shape::Text(text) = &shape.shape else {
                return None;
            };
            assert!(text.visual_bounding_rect().width() <= 320.);
            let label = text.galley.text();
            assert_eq!(
                text.galley.job.sections[0].format.color == AMBER,
                label == "Current frame work  ·  100 ms"
            );
            Some(label)
        })
        .collect();
    assert_eq!(
        labels,
        [
            "No frame in progress",
            "Preview updates skipped for encoding  ·  0",
            "Current frame work  ·  99 ms",
            "Preview updates skipped for encoding  ·  1",
            "Current frame work  ·  100 ms",
            "Preview updates skipped for encoding  ·  5",
            "Of these, 2 before the queue was half full",
        ]
    );
}

fn reader_stats(ui: &mut Ui, skipped: u32, expired: u32) {
    ui.label(format!("Preview slot busy  ·  {skipped} updates skipped"));
    let age = studio_recorder::Control::PREVIEW_MAX_AGE.as_millis();
    ui.label(format!(
        "Previews older than {age} ms  ·  {expired} discarded"
    ));
}

#[test]
fn slow_reader_counts_are_distinct_and_fit_the_hover_panel() {
    use eframe::egui::{Context, Shape};
    let ctx = Context::default();
    let mut output = ctx.run_ui(Default::default(), |ui| {
        ui.set_max_width(320.);
        let now = std::time::Instant::now();
        let mut delivery = super::preview_latency::Delivery::default();
        delivery_stats(ui, &delivery);
        delivery.synthetic(now, false, now + std::time::Duration::from_millis(75));
        delivery.synthetic(now, true, now + std::time::Duration::from_millis(175));
        delivery.synthetic(
            now + std::time::Duration::from_millis(200),
            true,
            now + std::time::Duration::from_millis(351),
        );
        delivery.reads = super::preview_poll::Reads {
            busy: 12,
            runs: 9,
            recovered: 7,
        };
        delivery_stats(ui, &delivery);
        reader_stats(ui, 17, 5);
    });
    output.textures_delta.clear();
    let labels: Vec<_> = output
        .shapes
        .iter()
        .filter_map(|shape| match &shape.shape {
            Shape::Text(text) => {
                assert!(text.visual_bounding_rect().width() <= 320.);
                Some(text.galley.text())
            }
            _ => None,
        })
        .collect();
    assert_eq!(
        labels,
        [
            "Preview reads while busy  ·  12",
            "Ready within two retries  ·  7/9",
            "Preview to UI  ·  p95 ≤ 75 ms",
            "New frames over 150 ms  ·  0/1",
            "Recording to UI  ·  p95 ≤ 151 ms",
            "New frames over 150 ms  ·  1/1",
            "Crossed 150 ms  ·  Before conversion  ·  1",
            "Recording  ·  Held frames excluded  ·  1",
            "Preview slot busy  ·  17 updates skipped",
            "Previews older than 200 ms  ·  5 discarded",
        ]
    );
}

#[test]
fn only_prepared_video_toolbox_hardware_is_labeled_as_accelerated() {
    use RecordingEncoder::*;
    let proposed = planned(&Recorder::default());
    assert!(!proposed.contains("(hardware)"));
    assert_eq!(
        description(VideoToolbox { hardware: true }),
        "VideoToolbox (hardware) + Apple AAC"
    );
    for encoder in [
        VideoToolbox { hardware: false },
        MediaFoundationSoftware {
            preflight: std::time::Duration::from_millis(100),
        },
        OpenH264 {
            preflight: std::time::Duration::from_millis(250),
        },
    ] {
        assert!(description(encoder).contains("(software)"));
        assert_ne!(description(encoder), proposed);
    }
}

#[test]
fn queue_pressure_is_live_and_does_not_cover_preview_pause_or_survive_stop() {
    use eframe::egui::{Context, Pos2, Shape};
    let ctx = Context::default();
    let picture = Rect::from_min_size(Pos2::new(15.0, 29.0), vec2(320.0, 180.0));
    let queued = |waiting, capacity| Some(EncoderBacklog { waiting, capacity });
    for (state, queue, expected) in [
        (State::Running, None, None),
        (State::Starting, queued(12, 12), None),
        (State::Running, queued(8, 12), None),
        (
            State::Running,
            queued(9, 12),
            Some(("Encoder queue high  ·  9/12", AMBER)),
        ),
        (
            State::Running,
            queued(12, 12),
            Some(("Encoder queue full  ·  12/12", CORAL)),
        ),
        (State::Running, queued(0, 12), None),
        (State::Running, queued(4, 6), None),
        (
            State::Running,
            queued(5, 6),
            Some(("Encoder queue high  ·  5/6", AMBER)),
        ),
        (
            State::Running,
            queued(6, 6),
            Some(("Encoder queue full  ·  6/6", CORAL)),
        ),
        (State::Stopping, queued(6, 6), None),
        (State::Idle, queued(6, 6), None),
    ] {
        let mut output = ctx.run_ui(Default::default(), |ui| {
            queue_warning(ui, picture, state, queue);
            preview_status(ui, picture, Some(PreviewPause::Encoder));
        });
        output.textures_delta.clear();
        let mut labels = output.shapes.iter().filter_map(|s| match &s.shape {
            Shape::Text(text) => Some(text),
            _ => None,
        });
        if let Some((label, color)) = expected {
            let warning = labels.next().unwrap();
            assert_eq!(warning.galley.text(), label);
            assert_eq!(warning.galley.job.sections[0].format.color, color);
            assert!(picture.contains_rect(warning.visual_bounding_rect()));
            assert!(warning.visual_bounding_rect().bottom() < picture.center().y);
        }
        let pause = labels.next().unwrap();
        assert_eq!(pause.galley.text(), "Preview paused while encoding");
        assert!(pause.visual_bounding_rect().top() > picture.center().y);
        assert!(labels.next().is_none());
    }
}

#[test]
fn paused_badge_fits_inside_the_picture_and_disappears_on_recovery() {
    use eframe::egui::{Context, Pos2, Shape};
    let ctx = Context::default();
    let picture = Rect::from_min_size(Pos2::new(15.0, 29.0), vec2(320.0, 180.0));
    for (paused, expected) in [
        (None, None),
        (
            Some(PreviewPause::Encoder),
            Some("Preview paused while encoding"),
        ),
        (
            Some(PreviewPause::Deadline),
            Some("Preview paused to catch up"),
        ),
        (None, None),
    ] {
        let mut output = ctx.run_ui(Default::default(), |ui| preview_status(ui, picture, paused));
        output.textures_delta.clear();
        let badge = output.shapes.iter().find_map(|s| match &s.shape {
            Shape::Text(text) if text.galley.text().starts_with("Preview paused") => {
                let bounds = text.visual_bounding_rect();
                assert!(s.clip_rect.contains_rect(bounds) && picture.contains_rect(bounds));
                Some(text.galley.text())
            }
            _ => None,
        });
        assert_eq!(badge, expected);
    }
}

#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
mod linux_tests {
    use super::*;
    use crate::{Desktop, draw, retry::click_text};
    use std::time::{Duration, Instant};
    use studio_platform::linux_codecs::hardware::Backend;
    use studio_recorder::{Outcome, RecordingProfile};

    #[test]
    fn linux_menu_only_plans_an_encoder_until_a_worker_confirms_it() {
        let ctx = eframe::egui::Context::default();
        let mut app = Desktop::new(false);
        assert_eq!(app.recorder.hardware(), None);
        let mut current = "OpenH264 (CPU)";
        for (label, choice) in [
            ("VA-API", Some(Backend::Va)),
            ("VA-API low power", Some(Backend::VaLowPower)),
            ("NVIDIA NVENC", Some(Backend::Nvenc)),
            ("OpenH264 (CPU)", None),
        ] {
            click_text(&ctx, &mut app, current);
            draw(&ctx, &mut app, None, false);
            click_text(&ctx, &mut app, label);
            assert_eq!(app.recorder.hardware(), choice, "{label}");
            assert!(app.recorder.control().is_none());
            let name = choice.map_or("OpenH264", Backend::factory);
            assert_eq!(
                planned(&app.recorder),
                format!("MP4 target  ·  {name} + VisualOn AAC")
            );
            if let Some(backend) = choice {
                let actual = description(RecordingEncoder::LinuxHardware {
                    factory: backend.factory(),
                    preflight: Duration::from_millis(123),
                });
                assert_eq!(actual, format!("{name} (hardware) + VisualOn AAC"));
            }
            current = label;
        }
    }

    #[test]
    fn each_hardware_preview_keeps_its_choice_through_worker_join() {
        let mut recorder = Recorder::default();
        recorder.set_profile(RecordingProfile::FullHd30);
        for backend in Backend::ALL {
            recorder.set_hardware(Some(backend));
            for _ in 0..2 {
                let (release, wait) = std::sync::mpsc::channel();
                recorder.launch("selection".into(), [100; 2], move |control| {
                    assert!(control.waiting());
                    assert_eq!(control.profile(), RecordingProfile::FullHd30);
                    assert_eq!(control.required_backend(), Some(backend));
                    assert_eq!(control.encoder(), None);
                    wait.recv().unwrap();
                    Ok(Outcome::Cancelled)
                });
                recorder.set_hardware(None);
                assert_eq!(recorder.hardware(), Some(backend));
                release.send(()).unwrap();
                let until = Instant::now() + Duration::from_secs(3);
                while recorder.control().is_some() {
                    assert!(Instant::now() < until);
                    recorder.poll();
                    std::thread::yield_now();
                }
                assert!(matches!(recorder.result, Some(Ok(_))));
            }
        }
        recorder.set_hardware(None);
        assert_eq!(recorder.hardware(), None);
    }
}
