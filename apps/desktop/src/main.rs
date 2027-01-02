#![cfg_attr(all(windows, not(debug_assertions)), windows_subsystem = "windows")]

#[cfg(all(target_os = "linux", feature = "linux-recording"))]
mod aac_preroll;
mod audio_report;
#[cfg(all(target_os = "linux", feature = "linux-recording"))]
fn packet_label(frames: [Option<u64>; 2]) -> String {
    let [system, mic] = frames.map(|n| n.map_or_else(|| "—".to_owned(), |value| value.to_string()));
    format!("Packet frames  ·  System {system}  ·  Mic {mic}")
}
mod encoder;
mod folder;
mod fonts;
#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
mod live_activity;
#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
mod live_files;
mod local_keys;
mod mix_warning;
mod preferences;
mod preview_latency;
mod preview_poll;
mod preview_upload;
#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
mod repeat;
mod retry;
mod session;
#[cfg(any(
    windows,
    all(target_os = "macos", feature = "macos-recording"),
    all(target_os = "linux", feature = "linux-recording")
))]
mod shortcut;
mod storage;
mod studio;
mod text_input;
mod window_close;

use eframe::egui::{
    self, Align, Align2, Color32, FontId, Frame, Layout, RichText, Sense, Stroke, StrokeKind,
    TextureHandle, Ui, vec2,
};
#[cfg(test)]
use egui::{Key, ViewportCommand};
use session::Recorder;
use std::time::Duration;
use studio_core::{output::State, recording::RecordingConfig};
use studio_recorder::{AVAILABLE, Outcome, RecordingProfile};

const CONTROLS_HEIGHT: f32 = 52.0;
const LIVE_REPAINT: Duration = Duration::from_millis(80);
const BG: Color32 = Color32::from_rgb(17, 21, 30);
const PANEL: Color32 = Color32::from_rgb(29, 36, 48);
const INK: Color32 = Color32::from_rgb(233, 239, 247);
const MUTED: Color32 = Color32::from_rgb(158, 173, 195);
const MINT: Color32 = Color32::from_rgb(94, 225, 190);
const AMBER: Color32 = Color32::from_rgb(255, 196, 107);
const CORAL: Color32 = Color32::from_rgb(255, 124, 119);

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum RecordingAction {
    Start,
    Stop,
}

struct Desktop {
    studio: studio::Workspace,
    #[cfg(any(
        windows,
        all(target_os = "macos", feature = "macos-recording"),
        all(target_os = "linux", feature = "linux-recording")
    ))]
    shortcut: shortcut::GlobalShortcut,
    recorder: Recorder,
    preferences: preferences::Preferences,
    report_startup: bool,
    cursor: bool,
    space_check: storage::SpaceCheck,
    picker: folder::Picker,
    viewer: folder::Viewer,
    folder: String,
    minutes: u32,
    segment_seconds: u32,
    volume: [u8; 2],
    muted: [bool; 2],
    peaks: [f32; 2],
    rms: [f32; 2],
    texture: Option<TextureHandle>,
    poll: preview_poll::Schedule,
    delivery: preview_latency::Delivery,
    previous_rgb: Option<Vec<u8>>,
    failure_visible: bool,
    unseen_result: bool,
    confirm: bool,
}

impl Desktop {
    fn new(report_startup: bool) -> Self {
        let folder = std::env::home_dir()
            .or_else(|| std::env::current_dir().ok())
            .and_then(|p| p.into_os_string().into_string().ok())
            .unwrap_or_default();
        Self {
            #[cfg(any(
                windows,
                all(target_os = "macos", feature = "macos-recording"),
                all(target_os = "linux", feature = "linux-recording")
            ))]
            shortcut: Default::default(),
            studio: Default::default(),
            recorder: Recorder::default(),
            preferences: Default::default(),
            report_startup,
            cursor: true,
            space_check: Default::default(),
            picker: Default::default(),
            viewer: Default::default(),
            folder,
            minutes: 60,
            segment_seconds: RecordingConfig::DEFAULT_SEGMENT_SECONDS.get(),
            volume: [100; 2],
            muted: [false; 2],
            peaks: [0.0; 2],
            rms: [0.0; 2],
            texture: None,
            poll: Default::default(),
            delivery: Default::default(),
            previous_rgb: None,
            failure_visible: false,
            unseen_result: false,
            confirm: false,
        }
    }

    fn gains(&self) -> [u8; 2] {
        std::array::from_fn(|i| if self.muted[i] { 0 } else { self.volume[i] })
    }

    fn select_source(&mut self) {
        if self.picker.busy() || self.recorder.control().is_some() || self.confirm {
            return;
        }
        // A hidden window may have observed worker exit before repainting.
        // Only a frame from the new worker can arm recording again.
        self.clear_preview();
        self.delivery = Default::default();
        self.peaks = [0.0; 2];
        self.rms = [0.0; 2];
        self.space_check.clear();
        self.picker.notice = None;
        self.failure_visible = false;
        self.recorder.select(
            &self.folder,
            self.cursor,
            self.minutes,
            self.segment_seconds,
            self.gains(),
        );
    }

    fn offer_repeat(&self) -> bool {
        AVAILABLE
            && (self.recorder.has_saved_take()
                || (self.preferences.remembered()
                    && self.recorder.control().is_none()
                    && self.recorder.result.is_none()))
    }

    fn can_repeat(&self) -> bool {
        self.offer_repeat()
            && !self.picker.busy()
            && !self.confirm
            && !self.folder.trim().is_empty()
    }

    fn update_session(&mut self, ctx: &egui::Context) {
        self.poll_recording();
        let visible = ctx.input(|i| i.viewport().visible() != Some(false));
        if !visible || self.confirm {
            self.recorder.disarm_repeat();
        }
        if let Some(signal) = self.recorder.control() {
            self.rms = signal.rms();
            let peaks = signal.take_peaks();
            let decay = ctx.input(|i| (-4.0 * i.stable_dt).exp());
            for (value, peak) in self.peaks.iter_mut().zip(peaks) {
                *value = (*value * decay).max(peak);
            }
            signal.set_preview_visible(visible);
            if !visible {
                self.poll = Default::default();
                self.previous_rgb = None;
            } else if let Some(image) = self
                .poll
                .read(signal.poll_preview(), &mut self.delivery.reads)
            {
                let taken = std::time::Instant::now();
                self.poll.expect(image.recording, image.next_preview_at());
                self.upload_preview(ctx, image.rgb);
                self.delivery.observe(
                    image.recording,
                    [
                        image.received,
                        image.conversion_started,
                        image.converted,
                        taken,
                        std::time::Instant::now(),
                    ],
                );
                self.recorder.fresh_preview();
            }
        } else {
            self.peaks = [0.0; 2];
            self.rms = [0.0; 2];
            self.clear_preview();
            self.confirm = false;
        }
    }

    fn header(&mut self, ui: &mut Ui) {
        ui.horizontal(|ui| {
            let (rect, _) = ui.allocate_exact_size(vec2(30.0, 30.0), Sense::hover());
            ui.painter().rect_filled(rect, 8, MINT);
            for (i, height) in [8.0, 18.0, 12.0].into_iter().enumerate() {
                let center = rect.center() + vec2((i as f32 - 1.0) * 6.0, 0.0);
                ui.painter().rect_filled(
                    egui::Rect::from_center_size(center, vec2(3.0, height)),
                    2,
                    BG,
                );
            }
            ui.label(RichText::new("RustStudio").size(21.0).strong().color(INK));
            ui.label(RichText::new("LITE").strong().size(12.0).color(MINT));
            self.studio.toggle(ui);
            if let Some(control) = self.recorder.control()
                && control.overlay_active()
            {
                ui.strong("Overlay on");
            }
            ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                let seconds = self.recorder.elapsed_seconds();
                ui.label(
                    RichText::new(format!(
                        "{:02}:{:02}:{:02}",
                        seconds / 3600,
                        seconds / 60 % 60,
                        seconds % 60
                    ))
                    .monospace()
                    .size(20.0)
                    .color(INK),
                );
                ui.add_space(6.0);
                let (text, color) = match self.recorder.state() {
                    State::Starting if self.texture.is_none() => ("Connecting", MUTED),
                    State::Starting if self.recorder.control().is_some_and(|c| c.waiting()) => {
                        ("Preview", MINT)
                    }
                    State::Starting => ("Starting", MINT),
                    State::Running => ("Recording", CORAL),
                    State::Stopping => ("Stopping", MUTED),
                    State::Failed(_) => ("Failed", CORAL),
                    State::Idle => match self.recorder.outcome {
                        Some(Outcome::Saved { .. }) => ("Finished", MINT),
                        Some(Outcome::Cancelled) => ("Cancelled", MUTED),
                        None => ("Idle", MUTED),
                    },
                    _ => ("Idle", MUTED),
                };
                ui.label(RichText::new(text).color(color).strong());
                let (dot, _) = ui.allocate_exact_size(vec2(8.0, 8.0), Sense::hover());
                ui.painter().circle_filled(dot.center(), 4.0, color);
                if let Some(Outcome::Saved { segments }) = self.recorder.outcome {
                    ui.label(RichText::new(segment_label(segments)).size(13.0).color(MINT))
                        .on_hover_text("Recording complete. Use Copy folder path to locate these MP4s.");
                } else if let Some(count) = self.recorder.live_segments() {
                    ui.label(RichText::new(segment_label(count)).size(13.0)
                        .color(if count == 0 { MUTED } else { MINT }))
                        .on_hover_text("Only finished MP4s are counted. Wait for the final result before closing Lite.");
                }
            });
        });
    }

    #[cfg(any(
        windows,
        all(target_os = "linux", feature = "linux-recording"),
        all(target_os = "macos", feature = "macos-recording")
    ))]
    fn microphone_lock_help(&self) -> &'static str {
        match self.recorder.fixed_microphone() {
            None => {
                "Each selection uses the default microphone. Enable this to keep the next microphone for retries and new takes."
            }
            Some(pin) if pin.is_bound() => {
                "Retries and new takes require the original microphone. Lite stops if it cannot verify that input. Uncheck when idle to use the default next time."
            }
            Some(_) => {
                "Waiting to lock the default microphone. Once locked, Lite keeps it until you uncheck this option or exit."
            }
        }
    }

    fn preview_notice(&self) -> &'static str {
        #[cfg(any(
            windows,
            all(target_os = "linux", feature = "linux-recording"),
            all(target_os = "macos", feature = "macos-recording")
        ))]
        if let Some(pin) = self.recorder.fixed_microphone() {
            return match (self.recorder.repeat_pending(), pin.is_bound()) {
                (true, true) => {
                    "Cancel in the picker to exit. Recording uses system audio and the fixed microphone."
                }
                (true, false) => {
                    "Cancel in the picker to exit. Recording uses system audio and locks the current default microphone."
                }
                (false, true) => {
                    "Preview uses system audio and the fixed microphone. Uncheck to use the current default."
                }
                (false, false) => {
                    "Preview opens system audio and locks the current default microphone for later takes."
                }
            };
        }
        if self.recorder.repeat_pending() {
            "Cancel in the picker to exit. Recording uses system audio and the default microphone."
        } else {
            "Preview opens system audio and the default microphone."
        }
    }

    fn preview(&mut self, ui: &mut Ui, repeat_key: bool) {
        let width = ui.available_width();
        let mut height = width * 9.0 / 16.0;
        // Leave room for repeat, report and preference actions under the
        // placeholder. A live texture always keeps its 16:9 aspect ratio.
        if self.texture.is_none() && (self.recorder.has_saved_take() || self.offer_repeat()) {
            height = height.min(168.0);
        }
        let (rect, _) = ui.allocate_exact_size(vec2(width, height), Sense::hover());
        if let Some(texture) = &self.texture {
            egui::Image::new(texture)
                .corner_radius(10)
                .paint_at(ui, rect);
            if let Some(control) = self.recorder.control() {
                encoder::queue_warning(ui, rect, self.recorder.state(), control.encoder_backlog());
                encoder::preview_status(ui, rect, control.preview_pause());
            }
        } else {
            let p = ui.painter();
            p.rect_filled(rect, 10, Color32::from_rgb(9, 13, 20));
            p.rect_stroke(rect, 10, Stroke::new(1.0, PANEL), StrokeKind::Inside);
            let center = rect.center();
            let display = egui::Rect::from_center_size(center - vec2(0.0, 32.0), vec2(48.0, 30.0));
            let line = Stroke::new(2.0, MUTED);
            p.rect_stroke(display, 4, line, StrokeKind::Inside);
            p.line_segment(
                [
                    display.center_bottom(),
                    display.center_bottom() + vec2(0.0, 6.0),
                ],
                line,
            );
            p.hline(
                center.x - 10.0..=center.x + 10.0,
                display.bottom() + 6.0,
                line,
            );
            let control = self.recorder.control();
            let (title, hint) = if self.recorder.state() == State::Stopping {
                ("Stopping", "Wait for the result before closing Lite")
            } else if control.is_some_and(|c| c.encoder().is_none()) {
                (
                    "Checking storage and codecs",
                    "The system picker opens after the checks pass",
                )
            } else if self.recorder.repeat_pending() {
                (
                    "Choose a source to record",
                    "Recording starts on the first new preview",
                )
            } else if control.is_some() {
                (
                    "Waiting for source",
                    "Choose a source or cancel in the system picker",
                )
            } else {
                ("No source selected", "Select a screen or window to preview")
            };
            p.text(
                center + vec2(0.0, 16.0),
                Align2::CENTER_CENTER,
                title,
                FontId::proportional(20.0),
                INK,
            );
            p.text(
                center + vec2(0.0, 42.0),
                Align2::CENTER_CENTER,
                hint,
                FontId::proportional(14.0),
                MUTED,
            );
        }
        ui.add_space(10.0);
        ui.horizontal_wrapped(|ui| {
            if self.recorder.control().is_none() {
                if action(ui, "Select source", MINT, AVAILABLE && !self.picker.busy()) {
                    self.select_source();
                    ui.ctx().request_repaint();
                }
            } else if action(
                ui,
                if self.recording_action() == Some(RecordingAction::Start) {
                    "Cancel preview"
                } else {
                    "Stop all outputs"
                },
                CORAL,
                self.recorder.state() != State::Stopping,
            ) {
                self.recorder.stop();
            }
            ui.add_enabled(
                self.recorder.control().is_none(),
                egui::Checkbox::new(&mut self.cursor, "Include cursor"),
            );
            if !matches!(self.recorder.result, Some(Err(_))) {
                if let Some(files) = self.recorder.saved_files() {
                    self.viewer.button(ui, files, false);
                }
                folder::copy_path(ui, "Copy folder path", self.recorder.published_folder());
                folder::copy_path(
                    ui,
                    "Copy previous folder",
                    self.recorder.cancelled_repeat_folder(),
                );
            }
        });
        ui.add_space(6.0);
        if self.offer_repeat() {
            ui.horizontal_wrapped(|ui| {
                let enabled = self.can_repeat();
                let repeat = egui::Button::new("Record again…").shortcut_text("Shift+F9");
                if ui.add_enabled(enabled, repeat).clicked() || (repeat_key && enabled) {
                    let earlier = self.recorder.published_folder().map(str::to_owned);
                    self.select_source();
                    self.recorder.arm_repeat(earlier);
                    ui.ctx().request_repaint();
                }
                ui.label(RichText::new("Choose a source again to avoid recording the wrong screen. Recording starts automatically.").color(MINT));
            });
        }
        if self.recorder.has_saved_take()
            && let Some(text) = &self.recorder.encoder_report
        {
            encoder::report(ui, text, false);
        }
        let hint = if self.recorder.slow_stop() {
            "Still waiting for the final result. Dismiss any open system picker."
        } else if !AVAILABLE {
            if cfg!(target_os = "linux") {
                "Recording disabled. Build desktop with --features linux-recording."
            } else if cfg!(target_os = "macos") {
                "Recording disabled. Build desktop with --features macos-recording."
            } else {
                "Native recording is unavailable on this platform."
            }
        } else {
            self.preview_notice()
        };
        ui.label(RichText::new(hint).size(13.0).color(MUTED));
        self.preference_controls(ui);
        #[cfg(any(
            windows,
            all(target_os = "macos", feature = "macos-recording"),
            all(target_os = "linux", feature = "linux-recording")
        ))]
        self.shortcut.settings(ui);
    }

    fn gap_notice(&self, index: usize) -> Option<String> {
        self.loss_notice(self.recorder.missing[index], "filled with silence")
    }

    fn saved_gap_notice(&self, index: usize) -> Option<String> {
        self.saved_gap_time(
            self.recorder.saved_gaps[index].as_ref()?,
            self.recorder.missing[index],
        )
    }

    fn saved_shared_gap_notice(&self) -> Option<String> {
        self.saved_gap_time(
            self.recorder.saved_shared_gap.as_ref()?,
            self.recorder.both_missing,
        )
    }

    fn saved_gap_time(&self, gap: &std::ops::Range<u64>, total: u64) -> Option<String> {
        if self.recorder.control().is_some() {
            return None;
        }
        let duration = gap.end.checked_sub(gap.start)?;
        if duration == 0 || duration > total {
            return None;
        }
        // Round start down and duration up so sub-millisecond losses are visible.
        Some(format!(
            "Longest gap  ·  {} ms at {}",
            duration.div_ceil(48),
            audio_report::audio_time(gap.start),
        ))
    }

    fn shared_gap_notice(&self) -> Option<String> {
        self.loss_notice(self.recorder.both_missing, "missing from both inputs")
    }

    fn loss_notice(&self, count: u64, detail: &str) -> Option<String> {
        if count == 0 {
            return None;
        }
        let scope = match self.recorder.control() {
            Some(signal) if signal.waiting() => "Preview",
            Some(_) if self.recorder.frames == 0 => return None,
            Some(_) => "Recording",
            None => "Last take",
        };
        // Round up so even a single missing stereo sample is visible.
        let ms = count.div_ceil(48);
        let duration = if ms >= 1000 {
            format!("{:.2} s", count as f64 / 48_000.0)
        } else {
            format!("{ms} ms")
        };
        Some(format!("{scope}  ·  {duration} {detail}"))
    }

    fn interruption_hint(&self, index: usize) -> Option<(&'static str, Color32)> {
        let signal = self.recorder.control()?;
        let preview = signal.waiting();
        if self.gains()[index] == 0
            || signal.stop_requested()
            || (!preview && self.recorder.frames == 0)
        {
            return None;
        }
        #[cfg(windows)]
        let waiting_for_playback = !signal.system_audio_seen();
        #[cfg(not(windows))]
        let waiting_for_playback = false;
        input_notice(
            index,
            signal.current_audio_gaps()[index],
            waiting_for_playback,
            preview,
        )
        .or_else(|| dropout_hint(index, signal.recent_audio_loss()[index]).map(|s| (s, CORAL)))
    }

    // Separate short gaps on different inputs can keep the mix incomplete
    // without either input reaching its own warning threshold.
    fn alternating_loss_hint(&self, frames: u64, already_warned: bool) -> Option<&'static str> {
        let signal = self.recorder.control()?;
        if already_warned
            || frames < u64::from(ALERT_FRAMES)
            || self.gains().contains(&0)
            || signal.stop_requested()
            || (!signal.waiting() && self.recorder.frames == 0)
        {
            return None;
        }
        Some("Audio is dropping out across inputs. Check both devices and CPU load.")
    }

    fn silent_hint(&self, index: usize) -> Option<&'static str> {
        let signal = self.recorder.control()?;
        if self.gains()[index] == 0 || signal.stop_requested() || !signal.silent_inputs()[index] {
            return None;
        }
        Some(if index == 0 {
            "Silent input. Play audio and check the default output device."
        } else {
            "Silent input. Check the mic switch and selected input device."
        })
    }

    fn shorter_split(&self) -> Option<u32> {
        let seconds = self.minutes * 60;
        // Leave room for a second segment even on a one-minute take.
        (self.segment_seconds >= seconds).then(|| {
            RecordingConfig::DEFAULT_SEGMENT_SECONDS
                .get()
                .min(seconds / 2)
        })
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    fn latency_advice(&mut self, ui: &mut Ui) {
        // Prefer the observed outcome of a larger request to another
        // suggestion based solely on the last recording.
        if let Some(tip) = self.recorder.gap_comparison.latency_tip(&self.recorder) {
            ui.add(egui::Label::new(RichText::new(tip).size(12.0).color(AMBER)).wrap());
        } else if let Some(next) = self.recorder.suggested_latency() {
            ui.horizontal_wrapped(|ui| {
                let (label, hint) = if self.recorder.has_saved_take() {
                    ("Saved input gaps", "An input with gaps in the saved video received shorter packets. Try a longer interval for both inputs next time. This may increase delay and may not prevent gaps.")
                } else {
                    ("Preview gaps", "Request a longer input interval next time. Select a source to preview again.")
                };
                ui.label(RichText::new(label).size(12.0).color(AMBER));
                if ui.small_button(format!("Try {} frames", next as u32))
                    .on_hover_text(hint)
                    .clicked()
                {
                    self.recorder.set_audio_latency(next);
                    ui.ctx().request_repaint();
                }
            });
        }
    }

    fn settings(&mut self, ui: &mut Ui) {
        Frame::new()
            .fill(PANEL)
            .corner_radius(10)
            .inner_margin(16)
            .show(ui, |ui| {
                ui.set_width(ui.available_width());
                section(ui, "Audio mixer");
                #[cfg(all(target_os = "linux", feature = "linux-recording"))]
                audio_report::preview_cpu_hint(
                    ui,
                    self.recording_action(),
                    self.recorder.control().and_then(|signal| signal.audio_cpus_at_open()),
                );
                #[cfg(all(target_os = "linux", feature = "linux-recording"))]
                if let Some(signal) = self.recorder.control().filter(|s| !s.stop_requested()) {
                    audio_report::steady::preview_tip(
                        ui,
                        self.recording_action(),
                        signal.probe_mix_length(),
                        self.recorder.missing,
                        signal.fixed_input_packet_frames(),
                        signal.audio_latency(),
                    );
                }
                let hints = [self.interruption_hint(0), self.interruption_hint(1)];
                ui.add_space(5.0);
                for (i, name) in ["System audio", "Microphone"].into_iter().enumerate() {
                    ui.push_id(i, |ui| {
                        ui.horizontal(|ui| {
                            ui.label(RichText::new(name).color(INK));
                            ui.with_layout(Layout::right_to_left(Align::Center), |ui| {
                                ui.checkbox(&mut self.muted[i], "Mute");
                            });
                        });
                        let active = self.gains()[i] != 0;
                        let (rms, peak) = if active {
                            (self.rms[i], self.peaks[i].max(self.rms[i]))
                        } else {
                            (0.0, 0.0)
                        };
                        level_meter(ui, rms, peak);
                        ui.spacing_mut().slider_width = ui.available_width() - 66.0;
                        ui.add_enabled(
                            !self.muted[i],
                            egui::Slider::new(&mut self.volume[i], 0..=100).suffix("%"),
                        );
                        if let Some((text, color)) = hints[i] {
                            ui.label(RichText::new(text).color(color).size(12.0));
                        } else if let Some(text) = self.silent_hint(i) {
                            ui.label(RichText::new(text).color(AMBER).size(12.0));
                        }
                        if let Some(text) = self.gap_notice(i) {
                            ui.label(RichText::new(text).color(AMBER).size(12.0))
                                .on_hover_text(format!(
                                    "{} missing stereo frames at 48 kHz. Check the device and audio routing.",
                                    self.recorder.missing[i]
                                ));
                        }
                        if let Some(text) = self.saved_gap_notice(i) {
                            ui.add(egui::Label::new(RichText::new(text).color(MUTED).size(12.0)).wrap())
                                .on_hover_text("Time from the start of the full audio mix, across all segments. The first gap is shown if several have the same length.");
                        }
                        ui.add_space(9.0);
                    });
                }
                if self.gains() == [0, 0]
                    && let Some(action) = self.recording_action()
                    && self.recorder.control().is_some_and(|s| !s.stop_requested())
                {
                    mix_warning::silent(ui, action);
                }
                #[cfg(any(windows, all(target_os = "linux", feature = "linux-recording"), all(target_os = "macos", feature = "macos-recording")))]
                {
                    let mut keep = self.recorder.fixed_microphone().is_some();
                    let response = ui.add_enabled(
                        self.recorder.control().is_none() && !self.confirm,
                        egui::Checkbox::new(&mut keep, "Keep the same microphone"),
                    );
                    if response.changed() {
                        self.recorder.keep_microphone(keep);
                    }
                    let help = self.microphone_lock_help();
                    response.on_hover_text(help).on_disabled_hover_text(help);
                }
                #[cfg(all(target_os = "linux", feature = "linux-recording"))]
                {
                    let editable = self.recorder.control().is_none() && !self.confirm && !self.picker.busy();
                    let help = "Ask PipeWire to keep its current processing interval during preview and recording. Try this if audio cuts out when another player starts or stops. An existing short interval may stay short.";
                    ui.add_enabled(
                        editable,
                        egui::Checkbox::new(&mut self.recorder.hold_period, "Keep audio period steady"),
                    )
                    .on_hover_text(help)
                    .on_disabled_hover_text(help);
                    let show_period_tip = editable && self.recorder.gap_comparison.latest_settings_match();
                    if self.recorder.hold_period {
                        ui.add(egui::Label::new(RichText::new(
                            "Other apps may have more playback delay during preview and recording."
                        ).size(12.0).color(AMBER)).wrap());
                        if show_period_tip && let Some(tip) = audio_report::steady::short_period(&self.recorder) {
                            ui.add(egui::Label::new(RichText::new(tip).size(12.0).color(AMBER)).wrap());
                        }
                    } else if show_period_tip && let Some(tip) = audio_report::steady_period_tip(&self.recorder) {
                        ui.add(egui::Label::new(RichText::new(tip).size(12.0).color(AMBER)).wrap());
                    }
                    let help = "Try a 500 µs CPU time slice for the audio capture thread if audio cuts out under load. Requires Linux 6.12 or later with kernel support. If preview fails, turn this off and try again.";
                    ui.add_enabled(
                        editable,
                        egui::Checkbox::new(&mut self.recorder.short_audio_slice, "Short audio time slice (experimental)"),
                    )
                    .on_hover_text(help)
                    .on_disabled_hover_text(help);
                    if editable && let Some(tip) = self.recorder.gap_comparison.short_slice_tip(&self.recorder) {
                        ui.add(egui::Label::new(RichText::new(tip).size(12.0).color(AMBER)).wrap());
                    }
                }
                #[cfg(all(target_os = "linux", feature = "linux-recording"))]
                if self.recorder.control().is_none() && !self.confirm && !self.picker.busy() {
                    self.latency_advice(ui);
                }
                if let Some(text) = self.shared_gap_notice() {
                    ui.add(egui::Label::new(RichText::new(text).color(CORAL).size(12.0)).wrap())
                        .on_hover_text(format!(
                            "Both inputs lacked data at the same {} stereo frames. This time is included in each input total.",
                            self.recorder.both_missing
                        ));
                    if let Some(range) = self.saved_shared_gap_notice() {
                        ui.add(egui::Label::new(RichText::new(range).color(MUTED).size(12.0)).wrap())
                            .on_hover_text("Longest time both inputs lacked samples together. Measured from the start of the full audio mix.");
                    }
                }
                if let Some(signal) = self.recorder.control() {
                    if let Some(levels) = mix_warning::show(
                        ui, signal.mix_clipped(), signal.stop_requested(), self.gains()
                    ) {
                        self.volume = levels;
                        ui.ctx().request_repaint();
                    }
                    if let Some(text) = self.alternating_loss_hint(
                        signal.current_incomplete_frames(), hints.iter().any(Option::is_some)
                    ) {
                        ui.add(egui::Label::new(RichText::new(text).color(CORAL).size(12.0)).wrap())
                            .on_hover_text("At least one input has lacked samples for 50 ms or longer. The affected input changed during this time.");
                    }
                    signal.set_volume(self.gains());
                }
                self.offer_audio_report(ui);
                ui.separator();
                ui.add_space(8.0);
                section(ui, "Recording");
                ui.add_space(4.0);
                let mut profile = self.recorder.profile();
                let editable = AVAILABLE && self.recorder.control().is_none();
                let fps = self.recorder.mode().fps();
                ui.horizontal(|ui| {
                    ui.label("Quality");
                    ui.add_enabled_ui(editable, |ui| {
                        ui.selectable_value(&mut profile, RecordingProfile::Hd30, "720p")
                            .on_hover_text(if fps == 60 { "1280 × 720 at 6 Mbps" } else { "1280 × 720 at 4 Mbps" });
                        ui.selectable_value(&mut profile, RecordingProfile::FullHd30, "1080p")
                            .on_hover_text(if fps == 60 { "1920 × 1080 at 12 Mbps" } else { "1920 × 1080 at 8 Mbps" });
                    });
                    #[cfg(not(all(target_os = "linux", feature = "linux-recording")))]
                    ui.label(RichText::new("30 fps").size(12.0).color(MUTED));
                });
                #[cfg(all(target_os = "linux", feature = "linux-recording"))]
                let fps = {
                    let mut rate = fps;
                    ui.horizontal(|ui| {
                        ui.label("Frame rate");
                        ui.add_enabled_ui(editable, |ui| {
                            ui.selectable_value(&mut rate, 30, "30 fps");
                            ui.selectable_value(&mut rate, 60, "60 fps")
                                .on_hover_text("Requires a faster encoder and more disk space. Preview stays at 10 fps.");
                        });
                    });
                    rate
                };
                let mode = match (profile, fps) {
                    (RecordingProfile::Hd30, 60) => studio_recorder::RecordingMode::Hd60,
                    (RecordingProfile::FullHd30, 60) => studio_recorder::RecordingMode::FullHd60,
                    _ => profile.mode(),
                };
                self.recorder.set_mode(mode);
                #[cfg(all(target_os = "linux", feature = "linux-recording"))]
                encoder::choose(ui, &mut self.recorder, editable);
                encoder::status(ui, &self.recorder, &self.delivery);
                ui.add_space(6.0);
                ui.horizontal(|ui| {
                    ui.label("Time limit");
                    ui.add_enabled(
                        self.recorder.control().is_none(),
                        egui::DragValue::new(&mut self.minutes)
                            .range(1..=480)
                            .suffix(" min"),
                    );
                });
                ui.horizontal(|ui| {
                    ui.label("Split every");
                    ui.add_enabled(
                        self.recorder.control().is_none(),
                        egui::DragValue::new(&mut self.segment_seconds)
                            .range(1..=480 * 60)
                            .suffix(" s"),
                    )
                    .on_hover_text("Each new MP4 starts at the next keyframe.");
                    if let Some(split) = self.shorter_split()
                        && self.recorder.control().is_none() && !self.confirm && !self.picker.busy()
                        && ui.small_button(format!("Use {split} s"))
                            .on_hover_text("Save the first MP4 earlier. Keep the time limit and quality unchanged.")
                            .clicked()
                    {
                        self.segment_seconds = split;
                        ui.ctx().request_repaint();
                    }
                });
                #[cfg(all(target_os = "linux", feature = "linux-recording"))]
                {
                    aac_preroll::choose(ui, &mut self.recorder, editable && !self.confirm && !self.picker.busy());
                    self.viewer.first_cut(ui, &self.recorder);
                }
                if self.shorter_split().is_some() {
                    ui.label(
                        RichText::new("A crash could lose the whole take until the first MP4 is saved.")
                            .size(12.0)
                            .color(AMBER),
                    );
                }
            });
    }

    fn recording_action(&self) -> Option<RecordingAction> {
        if self.confirm {
            return None;
        }
        match self.recorder.state() {
            State::Running => Some(RecordingAction::Stop),
            State::Starting
                if !self.recorder.repeat_pending()
                    && self.texture.is_some()
                    && self.recorder.control()?.waiting() =>
            {
                Some(RecordingAction::Start)
            }
            _ => None,
        }
    }

    fn perform(&mut self, action: RecordingAction) {
        match action {
            RecordingAction::Start => {
                if let Some(signal) = self.recorder.control() {
                    signal.start();
                }
            }
            RecordingAction::Stop => self.recorder.stop(),
        }
    }

    fn controls(&mut self, ui: &mut Ui, hotkey: Option<RecordingAction>) {
        let running = self.recorder.state() == State::Running;
        ui.horizontal(|ui| {
            ui.allocate_ui_with_layout(
                vec2(ui.available_width() - 188.0, CONTROLS_HEIGHT),
                Layout::top_down(Align::Min),
                |ui| self.folder_editor(ui),
            );
            let label = if running {
                "Stop    F9"
            } else {
                "Record    F9"
            };
            let available = self.recording_action();
            let clicked = action(ui, label, CORAL, available.is_some());
            if let Some(action) = available
                && (clicked || hotkey == Some(action))
            {
                self.perform(action);
            }
        });
    }

    fn view(&mut self, ui: &mut Ui) {
        let ctx = ui.ctx().clone();
        if self.report_startup {
            if ctx.cumulative_frame_nr() == 0 {
                ctx.request_repaint();
            } else {
                println!("RUSTSTUDIO_FIRST_FRAME");
                self.report_startup = false;
            }
        }
        self.prepare_folder_input(&ctx);
        let close = self.close_input(&ctx);
        // Check before polling so a key pressed during finalization or a folder
        // picker cannot begin another selection as the previous job finishes.
        let repeat_key = !close && !self.unseen_result && self.repeat_requested(&ctx);
        // A key pressed before the first preview cannot start recording
        // when that preview arrives in this very poll. Recheck at dispatch.
        let hotkey = self.recording_key(&ctx);
        self.space_check.poll(&ctx);
        self.poll_folder(&ctx);
        self.viewer.poll(&ctx);
        self.update_session(&ctx);
        egui::CentralPanel::default()
            .frame(Frame::new().fill(BG).inner_margin(22))
            .show(ui, |ui| {
                ui.visuals_mut().override_text_color = Some(INK);
                ui.visuals_mut().selection.bg_fill = MINT.gamma_multiply(0.6);
                ui.spacing_mut().item_spacing = vec2(10.0, 6.0);
                self.header(ui);
                ui.add_space(14.0);
                // Keep the destination and Record/Stop outside the report scroll area.
                // Paint them last so cancelling preview can still veto a pending F9.
                let notices = u8::from(self.space_check.has_report())
                    + u8::from(self.picker.notice.is_some());
                let spacing = ui.spacing().item_spacing.y;
                let line = ui.text_style_height(&egui::TextStyle::Body) + spacing;
                let footer = CONTROLS_HEIGHT + 2.0 * spacing + 6.0 + f32::from(notices) * line;
                let body_height = ui.available_height() - footer;
                let mut scroll = egui::ScrollArea::vertical()
                    .max_height(body_height)
                    .auto_shrink([false, false]);
                let failed = matches!(self.recorder.result, Some(Err(_)));
                if (failed && !self.failure_visible)
                    || (self.unseen_result && self.recorder.previous_failure.is_some())
                {
                    scroll = scroll.vertical_scroll_offset(0.0);
                }
                self.failure_visible = failed;
                scroll.show(ui, |ui| {
                    self.failure_panel(ui);
                    let active = self.recorder.control().is_some();
                    if !active {
                        self.previous_failure(ui);
                    }
                    ui.horizontal_top(|ui| {
                        let width = ui.available_width();
                        ui.allocate_ui_with_layout(
                            vec2(width - 286.0, 0.0),
                            Layout::top_down(Align::Min),
                            |ui| {
                                // Keep cancellation and live recording warnings above draft controls.
                                if self.recorder.control().is_some() {
                                    self.preview(ui, repeat_key);
                                    self.studio.show(ui, self.recorder.control());
                                } else {
                                    self.studio.show(ui, self.recorder.control());
                                    self.preview(ui, repeat_key);
                                }
                            },
                        );
                        ui.allocate_ui_with_layout(
                            vec2(276.0, 0.0),
                            Layout::top_down(Align::Min),
                            |ui| {
                                if body_height < 460.0 {
                                    ui.spacing_mut().item_spacing.y = 4.0;
                                }
                                self.settings(ui);
                            },
                        );
                    });
                    if active {
                        self.previous_failure(ui);
                    }
                    if let Some(Ok(message)) = &self.recorder.result {
                        ui.add_space(8.0);
                        ui.label(RichText::new(message).color(MINT));
                    }
                });
                ui.separator();
                self.controls(ui, hotkey);
            });
        #[cfg(any(
            windows,
            all(target_os = "macos", feature = "macos-recording"),
            all(target_os = "linux", feature = "linux-recording")
        ))]
        self.process_shortcut();
        if self.confirm {
            egui::Modal::new(egui::Id::unique("stop-confirmation")).show(&ctx, |ui| {
                ui.set_max_width(340.0);
                ui.heading("Stop all outputs?");
                ui.label("Keep this window open until the recording result appears. Cancel any open system picker to finish.");
                ui.add_space(8.0);
                ui.horizontal(|ui| {
                    if ui.button("Keep open").clicked() {
                        self.confirm = false;
                    }
                    if ui.button("Stop and finish").clicked() {
                        self.recorder.stop();
                        self.confirm = false;
                    }
                });
            });
        }
        if ctx.input(|i| i.viewport().visible() != Some(false)) {
            self.unseen_result = false;
        }
        // Schedule after buttons and shortcuts so that Start cannot leave
        // an old preview prediction active for the first recording frame.
        if let Some(signal) = self.recorder.control() {
            let delay = if signal.preview_enabled()
                && !signal.stop_requested()
                && ctx.input(|i| i.viewport().visible() != Some(false))
            {
                self.poll
                    .delay(std::time::Instant::now(), !signal.waiting())
            } else {
                LIVE_REPAINT
            };
            ctx.request_repaint_after(delay);
        }
    }
}

// 50 ms at 48 kHz, either continuously or across recent dropouts.
const ALERT_FRAMES: u16 = 2400;

fn dropout_hint(index: usize, loss: studio_core::audio::RecentLoss) -> Option<&'static str> {
    (loss.runs >= 2 && loss.frames >= ALERT_FRAMES).then_some(if index == 0 {
        "System audio dropped out repeatedly. Check playback and CPU load."
    } else {
        "Mic audio dropped out repeatedly. Check the mic and CPU load."
    })
}

fn input_notice(
    index: usize,
    missing: u64,
    waiting_for_playback: bool,
    preview: bool,
) -> Option<(&'static str, Color32)> {
    let warning = interrupted_input(index, missing)?;
    if index == 0 && waiting_for_playback {
        let text = if preview {
            "Waiting for playback. You can start recording or play sound on the default Windows output to check system audio."
        } else {
            "Recording continues without system audio. If sound is playing, check the default Windows output."
        };
        Some((text, MUTED))
    } else {
        Some((warning, CORAL))
    }
}

#[test]
fn waiting_for_playback_only_softens_the_first_system_gap() {
    for preview in [true, false] {
        assert_eq!(input_notice(0, 2399, true, preview), None);
        let (text, color) = input_notice(0, 2400, true, preview).unwrap();
        assert_eq!(text.contains("Waiting for playback"), preview);
        assert_eq!(text.contains("start recording"), preview);
        assert_eq!(text.contains("Recording continues"), !preview);
        assert!(text.contains("default Windows output"));
        assert_eq!(color, MUTED);
        assert_eq!(input_notice(0, 2400, false, preview).unwrap().1, CORAL);
        assert_eq!(input_notice(1, 2400, true, preview).unwrap().1, CORAL);
        assert_eq!(input_notice(0, 0, false, preview), None);
    }
}

fn interrupted_input(index: usize, missing: u64) -> Option<&'static str> {
    (missing >= u64::from(ALERT_FRAMES)).then_some(if index == 0 {
        "System audio interrupted. Check the playback device."
    } else {
        "Mic audio interrupted. Check the input device."
    })
}

#[test]
fn repeated_loss_requires_multiple_runs_and_fifty_milliseconds() {
    use studio_core::audio::RecentLoss;
    for i in 0..2 {
        assert_eq!(
            dropout_hint(
                i,
                RecentLoss {
                    frames: 2399,
                    runs: 12
                }
            ),
            None
        );
        assert_eq!(
            dropout_hint(
                i,
                RecentLoss {
                    frames: 3200,
                    runs: 1
                }
            ),
            None
        );
        assert_eq!(dropout_hint(i, RecentLoss::default()), None);
        let text = dropout_hint(
            i,
            RecentLoss {
                frames: 2400,
                runs: 2,
            },
        )
        .unwrap();
        assert!(text.contains(["playback", "mic"][i]));
    }
}

#[test]
fn interruption_threshold_uses_contiguous_audio_time() {
    assert_eq!(interrupted_input(0, 2399), None);
    assert!(interrupted_input(0, 2400).unwrap().contains("playback"));
    assert!(interrupted_input(1, 4800).unwrap().contains("input device"));
    assert_eq!(interrupted_input(1, 0), None);
}

fn meter_fraction(amplitude: f32) -> f32 {
    // Map -60 to 0 dBFS into the width of the meter.
    (1.0 + amplitude.log10() / 3.0).clamp(0.0, 1.0)
}

fn dbfs(amplitude: f32) -> String {
    if amplitude <= 0.0 {
        "silent".into()
    } else {
        format!("{:.1} dBFS", 20.0 * amplitude.log10())
    }
}

fn level_meter(ui: &mut Ui, rms: f32, peak: f32) {
    let (rect, response) = ui.allocate_exact_size(vec2(ui.available_width(), 9.0), Sense::hover());
    let p = ui.painter();
    p.rect_filled(rect, 2, BG);
    if meter_fraction(rms) > 0.0 {
        let mut bar = rect;
        bar.set_width(rect.width() * meter_fraction(rms));
        p.rect_filled(bar, 2, MINT);
    }
    if meter_fraction(peak) > 0.0 {
        let x = rect.left() + 1.0 + (rect.width() - 2.0) * meter_fraction(peak);
        p.vline(
            x,
            rect.y_range(),
            Stroke::new(2.0, if peak >= 1.0 { CORAL } else { INK }),
        );
    }
    response.on_hover_ui(|ui| {
        ui.label(format!("RMS (10 ms)   {}", dbfs(rms)));
        ui.label(format!("Peak hold   {}", dbfs(peak)));
    });
}

#[test]
fn meter_scale_covers_sixty_db_without_showing_infinity() {
    assert_eq!(meter_fraction(0.0), 0.0);
    assert_eq!(meter_fraction(0.0001), 0.0);
    assert!((meter_fraction(0.1) - 2.0 / 3.0).abs() < 1e-6);
    assert_eq!(meter_fraction(1.0), 1.0);
    assert_eq!(dbfs(0.0), "silent");
    assert_eq!(dbfs(0.5), "-6.0 dBFS");
}

fn segment_label(count: u32) -> String {
    match count {
        0 => "No MP4 saved yet".into(),
        1 => "1 MP4 saved  ·  00001.mp4".into(),
        n => format!("{n} MP4s saved  ·  Latest {n:05}.mp4"),
    }
}

#[test]
fn live_segment_names_follow_the_writer_numbering() {
    assert_eq!(segment_label(0), "No MP4 saved yet");
    assert_eq!(segment_label(1), "1 MP4 saved  ·  00001.mp4");
    assert_eq!(segment_label(42), "42 MP4s saved  ·  Latest 00042.mp4");
    assert!(segment_label(100_000).ends_with("100000.mp4"));
}

fn section(ui: &mut Ui, label: &str) {
    ui.label(RichText::new(label).size(17.0).color(INK).strong());
}

fn action(ui: &mut Ui, label: &str, color: Color32, enabled: bool) -> bool {
    let button = egui::Button::new(RichText::new(label).size(15.0).strong().color(BG))
        .min_size(vec2(168.0, 38.0))
        .fill(color)
        .corner_radius(7);
    ui.add_enabled(enabled, button).clicked()
}

impl eframe::App for Desktop {
    #[cfg(any(
        windows,
        all(target_os = "macos", feature = "macos-recording"),
        all(target_os = "linux", feature = "linux-recording")
    ))]
    fn logic(&mut self, ctx: &egui::Context, _: &mut eframe::Frame) {
        self.background(ctx);
    }

    fn ui(&mut self, ui: &mut Ui, _: &mut eframe::Frame) {
        self.view(ui);
    }
}

fn main() -> eframe::Result {
    if std::env::args_os().skip(1).any(|arg| arg == "--version") {
        println!(
            "RustStudio Lite {} ({} {}) recording={}",
            env!("CARGO_PKG_VERSION"),
            std::env::consts::OS,
            std::env::consts::ARCH,
            if AVAILABLE { "enabled" } else { "disabled" }
        );
        return Ok(());
    }
    let report_startup = std::env::args_os().any(|arg| arg == "--benchmark");
    let options = eframe::NativeOptions {
        // Install the same native provider lazily after egui exhausts its own fonts.
        system_font_fallback: false,
        viewport: egui::ViewportBuilder::default()
            .with_inner_size([900.0, 600.0])
            .with_min_inner_size([730.0, 500.0]),
        ..Default::default()
    };
    let mut desktop = Desktop::new(report_startup);
    if AVAILABLE {
        desktop.load_preferences(preferences::location());
    }
    eframe::run_native(
        "RustStudio",
        options,
        Box::new(move |cc| {
            fonts::install(&cc.egui_ctx);
            cc.egui_ctx.set_visuals(egui::Visuals::dark());
            Ok(Box::new(desktop))
        }),
    )
}

#[cfg(test)]
fn draw(
    ctx: &egui::Context,
    desktop: &mut Desktop,
    key: Option<Key>,
    minimized: bool,
) -> (egui::FullOutput, bool) {
    use egui::{Event, RawInput};
    let mut input = RawInput {
        screen_rect: Some(egui::Rect::from_min_size(
            egui::Pos2::ZERO,
            vec2(900.0, 600.0),
        )),
        events: key
            .into_iter()
            .flat_map(|key| {
                [true, false].into_iter().map(move |pressed| Event::Key {
                    key,
                    physical_key: None,
                    pressed,
                    repeat: false,
                    modifiers: Default::default(),
                })
            })
            .collect(),
        ..Default::default()
    };
    input
        .viewports
        .get_mut(&input.viewport_id)
        .unwrap()
        .minimized = Some(minimized);
    let mut output = ctx.run_ui(input, |ui| desktop.view(ui));
    let uploaded = desktop.texture.as_ref().is_some_and(|texture| {
        output
            .textures_delta
            .set
            .iter()
            .any(|(id, _)| *id == texture.id())
    });
    output.textures_delta.clear();
    (output, uploaded)
}

#[cfg(any(
    windows,
    all(target_os = "linux", feature = "linux-recording"),
    all(target_os = "macos", feature = "macos-recording")
))]
#[test]
fn microphone_lock_hover_follows_selection_without_arming_capture() {
    let ctx = egui::Context::default();
    let mut app = Desktop::new(false);
    let render = |app: &mut Desktop, time, events| {
        let input = egui::RawInput {
            screen_rect: Some(egui::Rect::from_min_size(
                egui::Pos2::ZERO,
                vec2(900.0, 600.0),
            )),
            time: Some(time),
            events,
            ..Default::default()
        };
        let mut output = ctx.run_ui(input, |ui| app.view(ui));
        output.textures_delta.clear();
        assert!(output.platform_output.commands.is_empty());
        output.shapes
    };
    let pos = render(&mut app, 0.0, vec![])
        .iter()
        .find_map(|item| match &item.shape {
            egui::Shape::Text(t) if t.galley.text() == "Keep the same microphone" => {
                Some(t.visual_bounding_rect().center())
            }
            _ => None,
        })
        .unwrap();
    render(&mut app, 0.1, vec![egui::Event::PointerMoved(pos)]);
    render(&mut app, 1.0, vec![]);
    for (time, keep, expected) in [
        (1.1, false, "Each selection"),
        (1.2, true, "Waiting to lock"),
        (1.3, false, "Each selection"),
    ] {
        app.recorder.keep_microphone(keep);
        let help = app.microphone_lock_help();
        assert!(help.starts_with(expected));
        assert!(render(&mut app, time, vec![]).iter().any(|item| matches!(
            &item.shape, egui::Shape::Text(t) if t.galley.text() == help
        )));
        assert!(app.recorder.control().is_none());
        assert_eq!(app.recorder.fixed_microphone().is_some(), keep);
    }
}

#[cfg(any(
    windows,
    all(target_os = "linux", feature = "linux-recording"),
    all(target_os = "macos", feature = "macos-recording")
))]
#[test]
fn locked_microphone_can_only_be_released_after_the_worker_stops() {
    let ctx = egui::Context::default();
    let mut app = Desktop::new(false);
    let label = "Keep the same microphone";
    retry::click_text(&ctx, &mut app, label);
    assert!(app.recorder.fixed_microphone().is_some());
    let (release, wait) = std::sync::mpsc::channel();
    app.recorder.launch("preview".into(), [100; 2], move |_| {
        wait.recv_timeout(std::time::Duration::from_secs(3))
            .unwrap();
        Ok(studio_recorder::Outcome::Cancelled)
    });
    retry::click_text(&ctx, &mut app, label);
    assert!(app.recorder.fixed_microphone().is_some());
    release.send(()).unwrap();
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(3);
    while app.recorder.control().is_some() {
        assert!(std::time::Instant::now() < deadline);
        app.recorder.poll();
        std::thread::yield_now();
    }
    retry::click_text(&ctx, &mut app, label);
    assert!(app.recorder.fixed_microphone().is_none());
    assert!(app.preview_notice().contains("the default microphone"));
}

#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
#[test]
fn short_audio_slice_is_opt_in_and_locked_during_preview() {
    let ctx = egui::Context::default();
    let mut app = Desktop::new(false);
    let label = "Short audio time slice (experimental)";
    assert!(!app.recorder.short_audio_slice);
    retry::click_text(&ctx, &mut app, label);
    assert!(app.recorder.short_audio_slice);
    assert!(!app.recorder.hold_period);
    let (release, wait) = std::sync::mpsc::channel();
    app.recorder.launch("preview".into(), [100; 2], move |_| {
        wait.recv_timeout(std::time::Duration::from_secs(3))
            .unwrap();
        Ok(studio_recorder::Outcome::Cancelled)
    });
    retry::click_text(&ctx, &mut app, label);
    assert!(app.recorder.control().unwrap().short_audio_slice());
    assert!(app.recorder.short_audio_slice);
    release.send(()).unwrap();
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(3);
    while app.recorder.control().is_some() {
        assert!(std::time::Instant::now() < deadline);
        app.recorder.poll();
        std::thread::yield_now();
    }
    assert!(!Desktop::new(false).recorder.short_audio_slice);
    retry::click_text(&ctx, &mut app, label);
    assert!(!app.recorder.short_audio_slice);
}

#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
#[test]
fn period_checkbox_only_changes_idle_sessions() {
    let ctx = egui::Context::default();
    let mut app = Desktop::new(false);
    let label = "Keep audio period steady";
    retry::click_text(&ctx, &mut app, label);
    assert!(app.recorder.hold_period);
    assert!(app.recorder.fixed_microphone().is_none());
    let (release, wait) = std::sync::mpsc::channel();
    app.recorder.launch("preview".into(), [100; 2], move |_| {
        wait.recv_timeout(std::time::Duration::from_secs(3))
            .unwrap();
        Ok(studio_recorder::Outcome::Cancelled)
    });
    retry::click_text(&ctx, &mut app, label);
    assert!(app.recorder.control().unwrap().linux_quantum_lock());
    release.send(()).unwrap();
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(3);
    while app.recorder.control().is_some() {
        assert!(std::time::Instant::now() < deadline);
        app.recorder.poll();
        std::thread::yield_now();
    }
    assert!(app.recorder.hold_period);
    assert!(!Desktop::new(false).recorder.hold_period);
    retry::click_text(&ctx, &mut app, label);
    assert!(!app.recorder.hold_period);
}

#[test]
fn split_suggestion_only_appears_at_or_beyond_the_limit() {
    let mut app = Desktop::new(false);
    for minutes in 1..=480 {
        app.minutes = minutes;
        app.segment_seconds = minutes * 60 - 1;
        assert_eq!(app.shorter_split(), None);
        for split in [minutes * 60, 480 * 60] {
            app.segment_seconds = split;
            assert_eq!(app.shorter_split(), Some((minutes * 30).min(300)));
        }
    }
}

#[test]
fn shorter_split_requires_an_explicit_idle_click() {
    let ctx = egui::Context::default();
    let mut app = Desktop::new(false);
    app.minutes = 1;
    app.recorder
        .set_mode(studio_recorder::RecordingMode::FullHd30);
    let visible = |app: &mut Desktop, text: &str| {
        draw(&ctx, app, None, false).0.shapes.iter().any(|shape| {
            matches!(&shape.shape, egui::Shape::Text(label)
                if label.galley.text().contains(text) &&
                    shape.clip_rect.contains_rect(label.visual_bounding_rect()))
        })
    };
    draw(&ctx, &mut app, None, false);
    retry::scroll_report(&ctx, &mut app, -1.0);
    assert!(visible(&mut app, "Use 30 s"));
    assert!(visible(&mut app, "A crash could lose"));
    assert_eq!(app.segment_seconds, 300);
    retry::click_text(&ctx, &mut app, "Use 30 s");
    assert_eq!(app.segment_seconds, 30);
    assert_eq!(app.minutes, 1);
    assert_eq!(app.recorder.profile(), RecordingProfile::FullHd30);
    assert!(app.recorder.control().is_none());
    assert!(!visible(&mut app, "Use 30 s"));
    assert!(!visible(&mut app, "A crash could lose"));

    app.segment_seconds = 60;
    let (release, wait) = std::sync::mpsc::channel();
    app.recorder.launch("preview".into(), [100; 2], move |_| {
        wait.recv_timeout(Duration::from_secs(3)).unwrap();
        Ok(Outcome::Cancelled)
    });
    retry::scroll_report(&ctx, &mut app, -1.0);
    assert!(visible(&mut app, "A crash could lose"));
    assert!(!visible(&mut app, "Use 30 s"));
    assert_eq!(app.segment_seconds, 60);
    release.send(()).unwrap();
    let deadline = std::time::Instant::now() + Duration::from_secs(3);
    while app.recorder.control().is_some() {
        assert!(std::time::Instant::now() < deadline);
        app.recorder.poll();
        std::thread::yield_now();
    }
    assert!(visible(&mut app, "Use 30 s"));
}

#[test]
fn failure_details_are_visible_and_copy_only_on_request() {
    let ctx = egui::Context::default();
    let mut desktop = Desktop::new(false);
    let message = "Disk full\nPublished MP4: 00001.mp4\n00002.partial.mp4 may be unplayable.";
    desktop.recorder.result = Some(Err(message.to_owned()));
    let (output, _) = draw(&ctx, &mut desktop, None, false);
    assert!(desktop.failure_visible);
    assert!(output.platform_output.commands.is_empty());
    let locate = |text: &str| {
        output
            .shapes
            .iter()
            .find_map(|shape| match &shape.shape {
                egui::Shape::Text(label) if label.galley.text() == text => {
                    Some(label.visual_bounding_rect().center())
                }
                _ => None,
            })
            .unwrap()
    };
    assert!(locate(message).y < 240.0);
    let pos = locate("Copy details");
    let mut input = egui::RawInput::default();
    input.events.push(egui::Event::PointerMoved(pos));
    for pressed in [true, false] {
        input.events.push(egui::Event::PointerButton {
            pos,
            pressed,
            button: egui::PointerButton::Primary,
            modifiers: Default::default(),
        });
    }
    let copied = ctx.run_ui(input, |ui| desktop.view(ui));
    assert!(
        copied
            .platform_output
            .commands
            .iter()
            .any(|cmd| matches!(cmd, egui::OutputCommand::CopyText(text) if text == message))
    );
    desktop.recorder.result = None;
    draw(&ctx, &mut desktop, None, false);
    assert!(!desktop.failure_visible);
}

#[test]
fn repeat_requires_a_completed_save_and_disarms_on_close() {
    let ctx = egui::Context::default();
    let mut app = Desktop::new(false);
    assert!(!app.can_repeat());
    app.recorder.launch("saved".into(), [100; 2], |_| {
        Ok(studio_recorder::Outcome::Saved { segments: 1 })
    });
    let start = std::time::Instant::now();
    while app.recorder.control().is_some() {
        assert!(!app.can_repeat());
        app.recorder.poll();
        assert!(start.elapsed() < Duration::from_secs(2));
    }
    assert_eq!(app.can_repeat(), AVAILABLE);
    app.folder = " ".into();
    assert!(!app.can_repeat());
    let (release, wait) = std::sync::mpsc::channel();
    app.recorder.launch("repeat".into(), [100; 2], move |_| {
        wait.recv().unwrap();
        Ok(studio_recorder::Outcome::Cancelled)
    });
    app.recorder.arm_repeat(None);
    app.texture = Some(ctx.load_texture(
        "old",
        egui::ColorImage::filled([1, 1], MINT),
        Default::default(),
    ));
    draw(&ctx, &mut app, Some(Key::F9), false);
    assert!(app.recorder.repeat_pending());
    draw(&ctx, &mut app, Some(Key::Escape), false);
    assert!(app.confirm && !app.recorder.repeat_pending());
    app.recorder.fresh_preview();
    assert!(app.recorder.control().unwrap().waiting());
    release.send(()).unwrap();
}

#[test]
fn cancel_preview_stops_monitoring_without_arming_the_recorder() {
    let ctx = egui::Context::default();
    let mut app = Desktop::new(false);
    let (release, wait) = std::sync::mpsc::channel();
    app.recorder.launch("preview".into(), [100; 2], move |_| {
        wait.recv_timeout(Duration::from_secs(3)).unwrap();
        Ok(Outcome::Cancelled)
    });
    let control = app.recorder.control().unwrap().clone();
    app.texture = Some(ctx.load_texture(
        "frame",
        egui::ColorImage::filled([1, 1], MINT),
        Default::default(),
    ));
    let clicked = retry::click_text(&ctx, &mut app, "Cancel preview");
    assert!(clicked.platform_output.commands.is_empty());
    assert_eq!(app.recorder.state(), State::Stopping);
    assert!(control.waiting() && control.stop_requested());
    draw(&ctx, &mut app, Some(Key::F9), false);
    assert!(control.waiting());
    release.send(()).unwrap();
    let start = std::time::Instant::now();
    while app.recorder.control().is_some() {
        app.update_session(&ctx);
        assert!(start.elapsed() < Duration::from_secs(2));
    }
    assert_eq!(app.recorder.outcome, Some(Outcome::Cancelled));
    assert!(app.texture.is_none() && app.recorder.published_folder().is_none());
    assert_eq!(control.published_video_report(), None);
}

#[test]
fn record_requires_a_preview_and_closing_requires_confirmation() {
    let ctx = egui::Context::default();
    let mut desktop = Desktop::new(false);
    let press = |desktop: &mut Desktop, key: Key| draw(&ctx, desktop, Some(key), false).0;
    let (release, wait) = std::sync::mpsc::channel();
    desktop.recorder.launch("test".into(), [100; 2], move |_| {
        wait.recv().unwrap();
        Ok(studio_recorder::Outcome::Cancelled)
    });
    let signal = desktop.recorder.control().unwrap().clone();
    let opening = press(&mut desktop, Key::F9);
    let has_text = |output: &egui::FullOutput, text: &str| {
        output
            .shapes
            .iter()
            .any(|shape| matches!(&shape.shape, egui::Shape::Text(t) if t.galley.text() == text))
    };
    assert!(has_text(&opening, "Checking storage and codecs"));
    assert!(!has_text(&opening, "Waiting for source"));
    assert!(!has_text(&opening, "Cancel preview"));
    assert!(signal.waiting());
    desktop.texture = Some(ctx.load_texture(
        "frame",
        egui::ColorImage::filled([1, 1], MINT),
        Default::default(),
    ));
    desktop.poll.expect(
        false,
        std::time::Instant::now() + Duration::from_millis(100),
    );
    let start = press(&mut desktop, Key::F9);
    assert!(has_text(&start, "Cancel preview"));
    assert!(
        start.viewport_output[&egui::ViewportId::ROOT].repaint_delay <= Duration::from_millis(25)
    );
    assert!(!signal.waiting());
    let recording = draw(&ctx, &mut desktop, None, false).0;
    assert!(has_text(&recording, "Stop all outputs"));
    assert!(!has_text(&recording, "Cancel preview"));
    let output = press(&mut desktop, Key::Escape);
    assert!(desktop.confirm);
    assert!(
        output.viewport_output[&egui::ViewportId::ROOT]
            .commands
            .iter()
            .any(|c| matches!(c, ViewportCommand::CancelClose))
    );
    assert!(!signal.stop_requested());
    desktop.recorder.stop();
    release.send(()).unwrap();
    let start = std::time::Instant::now();
    while desktop.recorder.control().is_some() {
        desktop.update_session(&ctx);
        assert!(start.elapsed() < Duration::from_secs(2));
    }
    assert!(!desktop.confirm && desktop.texture.is_none());
}

#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
fn steady_failure(
    deadline: Option<studio_recorder::PlayoutDeadline>,
    frames: u32,
    files: u32,
) -> String {
    use studio_recorder::PlayoutDeadline::*;
    let cause = match deadline {
        Some(BeforePoll(_)) => "before-poll",
        Some(AudioPoll(_)) => "audio-poll",
        Some(VideoProcessing(_)) => "video-processing",
        Some(SourcePoll) => "source-poll",
        Some(BeforeSubmission) => "before-submission",
        Some(EncoderQueue) => "encoder-queue",
        None => "unclassified",
    };
    format!("Lite steady failure {cause} frames={frames} files={files}")
}

#[cfg(all(target_os = "linux", feature = "linux-recording"))]
#[test]
fn steady_failure_keeps_only_stage_and_progress() {
    use studio_recorder::PlayoutDeadline::*;
    for deadline in [
        Some(BeforePoll(10)),
        Some(AudioPoll(30)),
        Some(VideoProcessing(60)),
        Some(SourcePoll),
        Some(BeforeSubmission),
        Some(EncoderQueue),
        None,
    ] {
        println!("{}", steady_failure(deadline, 75, 2));
    }
    assert_eq!(
        steady_failure(Some(AudioPoll(30)), 0, 0),
        "Lite steady failure audio-poll frames=0 files=0"
    );
}

/// The default test takes the invalid-path branch before any devices open.
/// benches/pipewire_av.py supplies a private audio graph and test portal to
/// run the rest of the user flow with the exact same desktop and worker.
#[cfg(all(target_os = "linux", feature = "linux-recording"))]
#[test]
fn lite_session() {
    // In serial mode libtest leaves "test lite_session ... " on stdout
    // without a newline. Keep the first diagnostic independently parseable.
    println!();
    use std::{env, time::Instant};
    let ctx = egui::Context::default();
    let mut desktop = Desktop::new(false);
    let parent = env::var("RUSTSTUDIO_PRIVATE_LITE").ok();
    if parent.is_some() {
        fonts::install(&ctx);
        assert_eq!(
            env::var("PIPEWIRE_REMOTE").unwrap(),
            "ruststudio-audio-test"
        );
        assert!(env::var_os("DBUS_SESSION_BUS_ADDRESS").is_some());
        desktop.recorder.trace_recording_gaps = env::var_os("RUSTSTUDIO_PRIVATE_TRACE_GAPS")
            .as_deref()
            == Some(std::ffi::OsStr::new("1"));
        desktop.recorder.trace_preview = desktop.recorder.trace_recording_gaps;
    }
    let scenario = env::var("RUSTSTUDIO_PRIVATE_CASE").unwrap_or_default();
    let preroll_trial = parent.is_some()
        && (matches!(
            scenario.as_str(),
            "lite-paced" | "lite-720p60" | "lite-paced-full-hd" | "lite-1080p60"
        ) || env::var_os("RUSTSTUDIO_PRIVATE_PAUSE_RETRY").is_some()
            || (scenario == "lite-repeat" && repeat::period_pair().is_some()))
        && env::var_os("RUSTSTUDIO_PRIVATE_AAC_PREROLL").as_deref() == Some("1".as_ref());
    desktop.recorder.aac_preroll = preroll_trial;
    if let Some(expected) = parent.as_deref()
        && matches!(
            scenario.as_str(),
            "lite-repeat-reopen"
                | "lite-reopened"
                | "lite-repeat-key-reopen"
                | "lite-key-reopened"
                | "lite-repeat-key-edit-reopen"
                | "lite-key-edit-reopened"
        )
    {
        repeat::load_private(&mut desktop);
        if scenario.ends_with("-reopened") {
            repeat::reopened(&ctx, &mut desktop, expected, &scenario);
            return;
        }
        assert!(!desktop.can_repeat());
    }
    desktop.folder = parent.clone().unwrap_or_else(|| "invalid\0folder".into());
    let parent_move = (parent.is_some() && scenario == "lite-parent-moved").then(|| {
        let sandbox = tempfile::tempdir_in(&desktop.folder).unwrap();
        let selected = sandbox.path().join("selected");
        std::fs::create_dir(&selected).unwrap();
        desktop.folder = selected.to_str().unwrap().into();
        sandbox
    });
    desktop.cursor = false;
    desktop.minutes = 1;
    let space_change = parent.is_some() && scenario == "lite-space-change";
    let mut allocation = None;
    if space_change {
        storage::change::configure(&mut desktop);
    }
    if scenario == "lite"
        && let Some(expected) = &parent
    {
        desktop.browse_private(&ctx, expected);
    }
    if matches!(
        scenario.as_str(),
        "lite-full-hd" | "lite-cadence-full-hd" | "lite-paced-full-hd"
    ) {
        desktop.recorder.set_profile(RecordingProfile::FullHd30);
    }
    if matches!(scenario.as_str(), "lite-720p60" | "lite-1080p60") {
        if scenario == "lite-1080p60" {
            retry::click_text(&ctx, &mut desktop, "1080p");
        }
        retry::click_text(&ctx, &mut desktop, "60 fps");
        assert_eq!(desktop.recorder.mode().name(), &scenario[5..]);
    }
    let mut live =
        (scenario == "lite-publication" && parent.is_some()).then(live_files::Check::default);
    let global = parent.is_some() && scenario == "lite-shortcut";
    if global {
        desktop.shortcut.bind_private(&ctx);
    }
    let across_cut = scenario == "lite-cut-gap" && parent.is_some();
    let mut cut_marker = across_cut.then(|| env::var_os("RUSTSTUDIO_PRIVATE_CUT_MARKER").unwrap());
    let both_gap = scenario == "lite-both-gap" || across_cut;
    let bursts = scenario == "lite-bursts";
    let gap_test = scenario == "lite-gap" || both_gap || bursts;
    let mut activity =
        (scenario == "lite-activity" && parent.is_some()).then(live_activity::Check::default);
    let audio_trial = gap_test || activity.is_some();
    let mut saw_bursts = false;
    let mut cleared_bursts = false;
    let publication_failure = matches!(
        scenario.as_str(),
        "lite-denied" | "lite-moved" | "lite-replaced" | "lite-file-limit"
    );
    assert_eq!(desktop.segment_seconds, 300);
    let shorter_split = parent.is_some() && scenario == "lite-shorter-split";
    if shorter_split {
        draw(&ctx, &mut desktop, None, false);
        retry::scroll_report(&ctx, &mut desktop, -1.0);
        retry::click_text(&ctx, &mut desktop, "Use 30 s");
        assert_eq!(desktop.segment_seconds, 30);
        assert_eq!(desktop.minutes, 1);
        assert!(desktop.recorder.control().is_none());
        retry::scroll_report(&ctx, &mut desktop, 1.0);
    } else if !audio_trial || across_cut {
        desktop.segment_seconds = 1;
    }
    let refused_pin = match scenario.as_str() {
        "lite-retry-server-fixed-mic" => Some("PipeWire service changed"),
        "lite-retry-missing-mic" | "lite-mic-picker-cancel" | "lite-mic-preview-cancel" => {
            Some("original microphone is no longer available")
        }
        _ => None,
    };
    let retry_visibility = scenario == "lite-retry-loss"
        && env::var_os("RUSTSTUDIO_PRIVATE_RETRY_VISIBILITY").is_some();
    let fixed = retry_visibility
        || scenario == "lite-retry-source-hidden"
        || refused_pin.is_some()
        || matches!(
            scenario.as_str(),
            "lite-retry-fixed-mic"
                | "lite-repeat-fixed-mic"
                | "lite-rate-live"
                | "lite-rate-preview-cancel"
                | "lite-rate-live-cancel"
                | "lite-rate-early-cancel"
        );
    if fixed {
        retry::click_text(&ctx, &mut desktop, "Keep the same microphone");
        assert!(!desktop.recorder.fixed_microphone().unwrap().is_bound());
    }
    let cancel_preview = matches!(
        scenario.as_str(),
        "lite-rate-preview-cancel" | "lite-mic-preview-cancel"
    );
    let retry_cancel = cancel_preview
        || matches!(
            scenario.as_str(),
            "lite-retry-cancel"
                | "lite-rate-live-cancel"
                | "lite-rate-early-cancel"
                | "lite-mic-picker-cancel"
        );
    use retry::Interruption::{Input, Playout};
    let interruption = match scenario.as_str() {
        "lite-retry"
        | "lite-retry-fixed-mic"
        | "lite-retry-missing-mic"
        | "lite-mic-picker-cancel"
        | "lite-mic-preview-cancel"
        | "lite-retry-cancel"
        | "lite-retry-loss"
        | "lite-retry-overlap" => Some(Input("microphone")),
        "lite-retry-source-hidden" => Some(retry::Interruption::Access),
        "lite-retry-video" => Some(Input("screen sharing")),
        "lite-retry-system" => Some(Input("playback device")),
        "lite-retry-audio-server" | "lite-retry-server-fixed-mic" => {
            Some(retry::Interruption::AudioServer)
        }
        "lite-rate-live"
        | "lite-rate-preview-cancel"
        | "lite-rate-live-cancel"
        | "lite-rate-early-cancel" => Some(Playout {
            before_first_cut: scenario == "lite-rate-early-cancel",
        }),
        _ => None,
    };
    let period_pair = if parent.is_some() && scenario == "lite-repeat" {
        repeat::period_pair()
    } else {
        None
    };
    if period_pair == Some(true) {
        retry::click_text(&ctx, &mut desktop, "Keep audio period steady");
        assert!(desktop.recorder.hold_period);
    }
    let prior_take = if let (Some(_), Some(cause)) = (&parent, interruption) {
        Some(retry::retry_private(&ctx, &mut desktop, cause, refused_pin))
    } else if let Some(expected) = parent.as_deref()
        && matches!(
            scenario.as_str(),
            "lite-folder-repair" | "lite-folder-cancel"
        )
    {
        let cancel = scenario == "lite-folder-cancel";
        preferences::repair_private(&ctx, &mut desktop, expected, cancel);
        if cancel {
            return;
        }
        None
    } else if parent.is_some()
        && matches!(scenario.as_str(), "lite-cursor-hide" | "lite-cursor-show")
    {
        retry::cursor_private(&ctx, &mut desktop, scenario == "lite-cursor-show");
        None
    } else if parent.is_some() && scenario == "lite-space-retry" {
        storage::retry_private(&ctx, &mut desktop);
        None
    } else if parent.is_some()
        && scenario == "lite-repeat"
        && std::env::var_os("RUSTSTUDIO_PRIVATE_SLICE_RETRY").is_some()
    {
        retry::slice_private(&ctx, &mut desktop);
        None
    } else if parent.is_some() && scenario == "lite-rate-retry" {
        retry::rate_private(&ctx, &mut desktop);
        None
    } else if parent.is_some() && scenario == "lite-hardware-retry" {
        retry::hardware_private(&ctx, &mut desktop);
        None
    } else if parent.is_some() && scenario == "lite-720p-retry" {
        // Inject the post-preflight UI state, not an artificial delay on a live device.
        desktop.recorder.set_profile(RecordingProfile::FullHd30);
        desktop.recorder.result = Some(Err("Simulated Full HD software overload".into()));
        desktop.recorder.suggested_profile = Some(RecordingProfile::Hd30);
        retry::click_text(&ctx, &mut desktop, "Preview at 720p");
        assert_eq!(desktop.recorder.profile(), RecordingProfile::Hd30);
        assert_eq!(desktop.recorder.suggested_profile, None);
        let pending = desktop.recorder.control().unwrap();
        assert_eq!(pending.profile(), RecordingProfile::Hd30);
        assert!(pending.waiting());
        assert!(desktop.recording_action().is_none());
        println!("Lite switched to 720p preview after explicit choice.");
        None
    } else {
        desktop.select_source();
        None
    };
    let steady = parent.is_some()
        && matches!(
            scenario.as_str(),
            "lite-paced" | "lite-720p60" | "lite-paced-full-hd" | "lite-1080p60"
        )
        && env::var_os("RUSTSTUDIO_PRIVATE_STEADY").as_deref() == Some("1".as_ref());
    let (timeout, max_seconds) = if steady {
        (38, 27)
    } else if shorter_split {
        (40, 32)
    } else if activity.is_some() {
        (18, 16)
    } else {
        (8, 6)
    };
    let deadline = Instant::now() + Duration::from_secs(timeout);
    let prior_folder = prior_take.as_ref().map(|take| &take.folder);
    let slow_reader = scenario == "lite-slow-reader" && parent.is_some();
    let cadence =
        matches!(scenario.as_str(), "lite-cadence" | "lite-cadence-full-hd") && parent.is_some();
    let paced = steady
        || (matches!(scenario.as_str(), "lite-paced" | "lite-paced-full-hd") && parent.is_some());
    let (mut passes, mut adjusted) = (0u32, 0u32);
    let mut longest = Duration::ZERO;
    let fps = desktop.recorder.mode().fps();
    let target = if period_pair.is_some() {
        123
    } else if steady {
        24 * fps
    } else if shorter_split {
        31 * fps
    } else if cadence || paced {
        120
    } else if bursts {
        84
    } else if scenario == "lite-retry-loss" {
        3 * fps
    } else if gap_test || slow_reader {
        60
    } else {
        fps + fps / 10
    };
    let mut saw_encoder = [false; 2];
    let mut monitored = None;
    let mut sampled_peak = 0;
    let mut sampled_work = None;
    let mut hid_preview = false;
    let mut resumed = false;
    let mut interrupted = [false; 2];
    let mut recovered = [false; 2];
    let mut saw_both = false;
    let mut saw_warning = false;
    let mut started = false;
    let mut stop = None;
    let adjust_mix = steady && env::var_os("RUSTSTUDIO_PRIVATE_LOUD_MIX").is_some();
    let mut adjusted_at = None;
    let mut settled_clips = None;
    let mut draft = (steady && env::var_os("RUSTSTUDIO_PRIVATE_DRAFT").is_some())
        .then(studio::live::Trial::default);
    while desktop.recorder.control().is_some() {
        if let Some(trial) = &mut draft
            && stop.is_none()
        {
            trial.observe(&ctx, &mut desktop);
        }
        assert!(
            Instant::now() < deadline,
            "Lite took too long at {} frames, hidden {hid_preview}, resumed {resumed}, sampled peak {sampled_peak}",
            desktop.recorder.frames
        );
        if adjust_mix && stop.is_none() && desktop.recorder.frames >= 2 * fps {
            let signal = desktop.recorder.control().unwrap().clone();
            if adjusted_at.is_none() {
                assert_eq!(desktop.gains(), [100; 2]);
                assert!(signal.mix_clipped() && signal.submitted_clipping().is_some());
                retry::click_text(&ctx, &mut desktop, "Use system 50% and mic 50%");
                assert_eq!(desktop.gains(), [50; 2]);
                adjusted_at = Some(desktop.recorder.frames);
            } else if desktop.recorder.frames >= 5 * fps && settled_clips.is_none() {
                assert!(!signal.mix_clipped());
                settled_clips = signal.submitted_clipping();
            }
        }
        let ready = desktop.texture.is_some() && desktop.peaks.iter().all(|&p| p > 0.02);
        let key = if monitored.is_none() && ready {
            assert_eq!(desktop.recorder.frames, 0);
            assert_eq!(desktop.recorder.live_segments(), None);
            assert_eq!(desktop.recorder.control().unwrap().completed_segments(), 0);
            assert_eq!(desktop.recorder.published_folder(), None);
            let signal = desktop.recorder.control().unwrap();
            let queue = signal.encoder_backlog().unwrap();
            assert_eq!(queue.waiting, 0);
            assert_eq!(signal.preview_skips(), 0);
            assert_eq!(signal.early_encoder_skips(), 0);
            assert_eq!(signal.active_encoder_time(), None);
            assert_eq!(signal.preview_deadline_skips(), 0);
            assert!(!signal.preview_paused());
            monitored = Some(signal.clone());
            let elapsed = signal.software_preflight().unwrap();
            assert_eq!(
                desktop.recorder.control().unwrap().encoder(),
                Some(studio_recorder::RecordingEncoder::OpenH264 { preflight: elapsed })
            );
            assert_eq!(signal.mode(), desktop.recorder.mode());
            let (pictures, _) = studio_recorder::preflight_counts(signal.mode());
            assert!(
                !elapsed.is_zero()
                    && elapsed.as_nanos() * u128::from(signal.mode().fps())
                        <= u128::from(pictures) * 1_000_000_000
            );
            assert_eq!(
                std::fs::read_dir(&desktop.folder).unwrap().count(),
                usize::from(prior_folder.is_some())
            );
            if cancel_preview {
                assert_eq!(desktop.recording_action(), Some(RecordingAction::Start));
                assert_eq!(signal.mode().name(), "720p30");
                assert!(signal.waiting() && !signal.stop_requested());
                stop = Some(Instant::now());
                retry::click_text(&ctx, &mut desktop, "Cancel preview");
                assert_eq!(desktop.recorder.state(), State::Stopping);
                continue;
            }
            if space_change {
                allocation = Some(storage::change::reduce_space(&desktop));
            }
            if let Some(sandbox) = &parent_move {
                let selected = sandbox.path().join("selected");
                std::fs::rename(&selected, sandbox.path().join("original")).unwrap();
                std::fs::create_dir(selected).unwrap();
            }
            started = true;
            Some(Key::F9)
        } else if !publication_failure
            && stop.is_none()
            && desktop.recorder.frames >= target
            // The restore trial needs one fresh texture before we hide
            // the window again to drive Stop. Busy encoders can skip
            // every eligible thumbnail between frames 18 and 33.
            && (audio_trial || resumed)
            && activity.as_ref().is_none_or(live_activity::Check::ready)
            && live.as_ref().is_none_or(live_files::Check::ready)
        {
            if shorter_split {
                assert_eq!(desktop.recorder.live_segments(), Some(1));
                let take = std::path::Path::new(desktop.recorder.published_folder().unwrap());
                assert!(take.join("00001.mp4").is_file());
                assert!(take.join("00002.partial.mp4").is_file());
                println!("Lite published the 30 s split before Stop.");
            }
            stop = Some(Instant::now());
            if let Some(trial) = &draft {
                trial.stop(&ctx, &mut desktop);
                continue;
            }
            Some(Key::F9)
        } else {
            None
        };
        if scenario == "lite-close" && parent.is_some() && key.is_some() && stop.is_some() {
            window_close::private_trial(&ctx, &mut desktop);
            continue;
        }
        if global
            && started
            && (desktop.recorder.control().unwrap().waiting()
                || (stop.is_some() && desktop.recorder.state() == State::Running))
        {
            if key.is_some() {
                println!("LITE_SHORTCUT");
            }
            let mut hidden = egui::RawInput::default();
            hidden
                .viewports
                .get_mut(&hidden.viewport_id)
                .unwrap()
                .minimized = Some(true);
            let _ = ctx.run_logic(&hidden, |ctx| desktop.background(ctx));
            std::thread::sleep(Duration::from_millis(10));
            continue;
        }
        assert!(
            !global || key.is_none(),
            "global shortcut test cannot use local F9"
        );
        let minimized = !audio_trial && (fps / 6..fps * 3 / 5).contains(&desktop.recorder.frames);
        if minimized {
            desktop.delivery.trial.hidden = true;
        }
        // Send F9 on every opening pass, including the pass that consumes
        // the first thumbnail. Only a later key may start this manual take.
        let early = scenario == "lite" && parent.is_some() && desktop.texture.is_none() && !started;
        let key = if early { Some(Key::F9) } else { key };
        let (output, uploaded) = draw(&ctx, &mut desktop, key, minimized);
        if early && uploaded {
            assert!(desktop.recorder.control().unwrap().waiting());
            assert_eq!(desktop.recorder.frames, 0);
            println!("Lite ignored F9 until the first preview was displayed.");
        }
        if paced || cadence {
            let next = if paced {
                output.viewport_output[&egui::ViewportId::ROOT].repaint_delay
            } else {
                LIVE_REPAINT
            };
            if key == Some(Key::F9) && stop.is_none() {
                desktop.delivery.trial.timers[0] = Some(next);
            }
            if hid_preview && !minimized {
                // No timer needed when an upload already occurred on restore.
                desktop.delivery.trial.timers[1].get_or_insert(if uploaded {
                    Duration::ZERO
                } else {
                    next
                });
            }
        }
        if let Some(signal) = &monitored {
            let queue = signal.encoder_backlog().unwrap();
            assert!(queue.waiting <= queue.capacity);
            sampled_peak = sampled_peak.max(queue.waiting);
            sampled_work = sampled_work.max(signal.active_encoder_time());
        }
        if live.is_some() && !minimized && desktop.texture.is_some() {
            let active = usize::from(desktop.recorder.state() == State::Running);
            saw_encoder[active] |= output.shapes.iter().any(|shape| {
                matches!(&shape.shape, egui::Shape::Text(t)
                    if t.galley.text() == "OpenH264 (software) + VisualOn AAC"
                    && shape.clip_rect.contains(t.visual_bounding_rect().center()))
            });
        }
        if let Some(check) = &mut live
            && !minimized
            && stop.is_none()
        {
            check.observe(&ctx, &mut desktop, &output);
        }
        if minimized {
            if let Some(signal) = desktop.recorder.control() {
                assert!(!signal.preview_enabled());
            }
            hid_preview = true;
            assert!(!uploaded);
        } else if hid_preview && uploaded && !resumed {
            resumed = true;
            if slow_reader {
                preview_upload::delay_reader(&ctx, &mut desktop);
            }
        }
        if let Some(check) = &mut activity
            && desktop.recorder.state() == State::Running
            && stop.is_none()
        {
            check.observe(&ctx, &mut desktop, &output);
        }
        if gap_test
            && desktop.recorder.state() == State::Running
            && stop.is_none()
            && let Some(signal) = desktop.recorder.control()
        {
            // At 30 fps, notify the harness around 0.80 s into the mix.
            // The harness verifies the actual cut using the AAC packet counts.
            if signal.frames() >= 24
                && let Some(marker) = cut_marker.take()
            {
                std::fs::File::create_new(marker).unwrap();
            }
            if bursts && signal.current_audio_gaps()[1] == 0 && desktop.rms[1] > 0.0 {
                let visible = output.shapes.iter().any(|shape| {
                    matches!(&shape.shape, egui::Shape::Text(t)
                        if t.galley.text().contains("Mic audio dropped out repeatedly")
                        && shape.clip_rect.contains(t.visual_bounding_rect().center()))
                });
                if visible && signal.recent_audio_loss()[1].runs >= 2 {
                    saw_bursts = true;
                    desktop.muted[1] = true;
                    assert_eq!(desktop.interruption_hint(1), None);
                    desktop.muted[1] = false;
                } else if saw_bursts && !visible && desktop.interruption_hint(1).is_none() {
                    cleared_bursts = true;
                }
            }
            for i in 0..2 {
                // The repeated-loss hint can persist after the current
                // interruption ends. Check that interruption separately.
                if let Some(expected) = interrupted_input(i, signal.current_audio_gaps()[i])
                    && desktop.interruption_hint(i) == Some((expected, CORAL))
                {
                    interrupted[i] = true;
                } else if interrupted[i]
                    && signal.current_audio_gaps()[i] == 0
                    && desktop.rms[i] > 0.0
                {
                    recovered[i] = true;
                }
            }
        }
        if desktop.recorder.state() == State::Running && desktop.recorder.missing[1] >= 4800 {
            saw_both |= desktop.recorder.both_missing >= 4800
                && desktop
                    .shared_gap_notice()
                    .is_some_and(|text| text.starts_with("Recording"));
            saw_warning |= desktop
                .gap_notice(1)
                .is_some_and(|text| text.starts_with("Recording"));
        }
        std::thread::sleep(if paced && desktop.recorder.control().is_some() {
            // Replay egui's own repaint requests, including immediate passes
            // and earlier requests made by other UI components.
            let delay = output.viewport_output[&egui::ViewportId::ROOT].repaint_delay;
            assert!(delay <= Duration::from_millis(110));
            passes += 1;
            adjusted += u32::from(!delay.is_zero() && delay != LIVE_REPAINT);
            longest = longest.max(delay);
            delay
        } else if cadence {
            LIVE_REPAINT
        } else {
            Duration::from_millis(25)
        });
    }
    if draft.is_some() && desktop.recorder.has_saved_take() {
        studio::live::finish(&ctx, &mut desktop);
    }
    if global {
        desktop.shortcut.unbind_private();
    }
    assert!(desktop.texture.is_none());
    if space_change {
        assert!(started && matches!(desktop.recorder.state(), State::Failed(_)));
        let signal = monitored.unwrap();
        assert_eq!(signal.completed_segments(), 0);
        assert!(signal.slowest_finalization().is_none());
        storage::change::verify(&ctx, &mut desktop, allocation.unwrap());
        return;
    }
    if let Some(sandbox) = parent_move {
        assert!(started && desktop.failure_visible);
        assert!(matches!(desktop.recorder.state(), State::Failed(_)));
        assert!(desktop.recorder.published_folder().is_none());
        let signal = monitored.unwrap();
        assert_eq!(signal.completed_segments(), 0);
        assert!(signal.slowest_finalization().is_none());
        let message = desktop.recorder.result.unwrap().unwrap_err();
        assert!(
            message.contains("Save folder changed or became unavailable"),
            "{message}"
        );
        assert!(message.contains("No MP4 published."), "{message}");
        for name in ["selected", "original"] {
            assert!(
                sandbox
                    .path()
                    .join(name)
                    .read_dir()
                    .unwrap()
                    .next()
                    .is_none()
            );
        }
        println!("Lite rejected the substituted folder after preview and F9.");
        return;
    }
    if publication_failure {
        assert!(started && desktop.failure_visible);
        if scenario == "lite-file-limit" {
            let original = desktop.recorder.result.clone();
            let take = std::path::PathBuf::from(desktop.recorder.published_folder().unwrap());
            let files = repeat::snapshot(&take);
            let alternate = std::path::Path::new(&desktop.folder).with_file_name("alternate");
            assert!(!desktop.space_check.has_report());
            retry::click_text(&ctx, &mut desktop, "Choose folder…");
            let deadline = Instant::now() + Duration::from_secs(3);
            while desktop.picker.pending() {
                assert!(Instant::now() < deadline);
                draw(&ctx, &mut desktop, None, false);
                std::thread::sleep(Duration::from_millis(5));
            }
            assert_eq!(std::path::Path::new(&desktop.folder), alternate);
            assert_eq!(desktop.recorder.result, original);
            assert!(desktop.recorder.control().is_none());
            assert_eq!(desktop.recorder.published_folder(), take.to_str());
            assert_eq!(repeat::snapshot(&take), files);
            println!("Lite chose another folder after the file size limit.");
        }
        if matches!(scenario.as_str(), "lite-replaced" | "lite-file-limit") {
            desktop.reveal_private(&ctx, "Show in folder");
        }
        encoder::check_private_copy(&ctx, &mut desktop, false);
        assert!(matches!(desktop.recorder.state(), State::Failed(_)));
        assert_eq!(desktop.recorder.both_missing, 0);
        assert_eq!(desktop.recorder.missing, [0; 2]);
        let message = desktop
            .recorder
            .result
            .as_ref()
            .unwrap()
            .as_ref()
            .unwrap_err();
        assert!(message.contains("Published MP4: 00001.mp4"), "{message}");
        let files = desktop.recorder.interrupted_files().unwrap();
        assert_eq!(files.count.get(), 1);
        let segment = monitored.unwrap().slowest_finalization().unwrap();
        assert_eq!(segment.segment, 1);
        let report = desktop.recorder.encoder_report.as_ref().unwrap();
        assert!(report.contains(&studio_recorder::finalization_report(segment)));
        assert_eq!(files.mode.name(), "720p30");
        assert_eq!(files.video_duration, Duration::from_secs(1), "{message}");
        match scenario.as_str() {
            "lite-file-limit" => {
                assert!(message.contains("shorten the split interval"), "{message}");
                assert!(
                    message.contains("00002.partial.mp4 may be unplayable"),
                    "{message}"
                );
            }
            "lite-moved" => {
                assert!(
                    message.contains("Could not verify the recording directory"),
                    "{message}"
                );
                assert!(desktop.recorder.published_folder().is_none());
            }
            "lite-replaced" => {
                assert!(
                    message.contains("Could not verify 00002.partial.mp4"),
                    "{message}"
                );
                assert!(desktop.recorder.published_folder().is_some());
            }
            _ => {
                assert!(
                    message.contains("00002.partial.mp4 was finalized and synced"),
                    "{message}"
                );
                assert!(
                    message.contains("Check access to the recording folder"),
                    "{message}"
                );
            }
        }
        println!("Lite failure: {message}");
        return;
    }
    if audio_trial && desktop.recorder.has_saved_take() {
        let clicked = retry::click_text(&ctx, &mut desktop, "Copy audio report");
        let report = clicked
            .platform_output
            .commands
            .iter()
            .find_map(|cmd| match cmd {
                egui::OutputCommand::CopyText(text) => Some(text),
                _ => None,
            })
            .expect("the saved audio report must be reachable in a 900x600 window");
        assert!(!report.contains(&desktop.folder));
        let take = &desktop.recorder;
        let combined = report
            .lines()
            .find(|line| line.starts_with("Incomplete mix  ·"))
            .unwrap();
        let total = take.missing.iter().sum::<u64>() - take.both_missing;
        assert!(combined.starts_with(&format!("Incomplete mix  ·  {total} stereo frames ")));
        assert_eq!(take.saved_incomplete_gap.is_some(), total > 0);
        if let Some(gap) = &take.saved_incomplete_gap {
            assert!(combined.ends_with(&format!("(frame range {}..{})", gap.start, gap.end)));
        }
        println!("Lite copied {combined}");
        for (name, count, range) in [
            ("System audio", take.missing[0], take.saved_gaps[0].as_ref()),
            ("Microphone", take.missing[1], take.saved_gaps[1].as_ref()),
            (
                "Both inputs",
                take.both_missing,
                take.saved_shared_gap.as_ref(),
            ),
        ] {
            let line = report.lines().find(|line| line.starts_with(name)).unwrap();
            assert!(line.starts_with(&format!("{name}  ·  {count} missing stereo frame")));
            if let Some(gap) = range {
                assert!(line.ends_with(&format!("(frame range {}..{})", gap.start, gap.end)));
            }
        }
        if bursts {
            let window = take.saved_dropouts[1].as_ref().unwrap();
            assert!(window.loss.frames >= ALERT_FRAMES && window.loss.runs >= 2);
            let line = report
                .lines()
                .find(|line| line.starts_with("Peak repeated loss  ·  Microphone"))
                .unwrap();
            assert!(line.contains(&format!(
                "{} gaps, {} missing frames",
                window.loss.runs, window.loss.frames
            )));
            assert!(line.ends_with(&format!(
                "(frame range {}..{})",
                window.range.start, window.range.end
            )));
            println!("Lite copied {line}");
        }
        assert!(take.saved_inputs.is_some());
        assert_eq!(report.matches("Input activity  ·").count(), 2);
        for line in report.lines().filter(|line| {
            line.starts_with("Input activity  ·")
                || line.starts_with("Published input gap  ·")
                || line.starts_with("Missing frames  ·")
                || line.starts_with("Received after mixing  ·")
                || line.starts_with("Waiting frames by mix position  ·")
                || line.starts_with("Input timestamp gaps  ·")
                || line.starts_with("PipeWire dequeue  ·")
                || line.starts_with("Clock estimate  ·")
        }) {
            println!("Lite copied {line}");
        }
        println!("Lite copied the saved mix counts and offsets without a path.");
        if across_cut {
            desktop.reveal_private(&ctx, "Show gap file");
        }
    }
    if retry_cancel {
        assert!(desktop.recorder.encoder_report.is_none());
        encoder::check_private_copy(&ctx, &mut desktop, true);
    }
    if scenario == "lite-retry-cancel" {
        desktop.reveal_private(&ctx, "Show earlier MP4");
    }
    if scenario == "lite" && desktop.recorder.has_saved_take() {
        desktop.reveal_private(&ctx, "Show in folder");
        encoder::check_private_copy(&ctx, &mut desktop, false);
        println!(
            "Lite encoder clipboard: {}",
            serde_json::to_string(desktop.recorder.encoder_report.as_ref().unwrap()).unwrap()
        );
    }
    if scenario == "lite-retry-loss" {
        assert!(started && desktop.failure_visible && stop.is_none());
        assert!(matches!(desktop.recorder.state(), State::Failed(_)));
        let signal = monitored.unwrap();
        let long_retry = env::var_os("RUSTSTUDIO_PRIVATE_LONG_RETRY").is_some();
        assert_eq!(signal.completed_segments(), if long_retry { 2 } else { 1 });
        let audio = desktop.recorder.interrupted_audio.clone().unwrap();
        audio_report::check_interrupted_tail(&signal, &audio);
        let cpus = signal.audio_cpus_at_stop().expect("interrupted worker mask");
        let start = signal.audio_cpus_at_open().expect("initial worker mask");
        let first = format!("Audio worker at open  ·  Allowed logical CPUs {start}");
        assert_eq!(audio.lines().filter(|s| *s == first).count(), 1);
        let line = format!("Audio worker at stop  ·  Allowed logical CPUs {cpus}");
        assert_eq!(audio.lines().filter(|s| *s == line).count(), 1);
        if retry_visibility {
            assert!(desktop.recorder.failed_microphone_pin);
            assert!(desktop.recorder.fixed_microphone().unwrap().is_bound());
            assert!(desktop.recorder.control().is_none());
            let hint = desktop.recorder.retry_hint.unwrap();
            assert!(hint.contains("audio permissions"));
            // An unverifiable source can stop capture before any mix frame is missing.
            let [system, mic] = signal.missing_audio_frames();
            if let Some(mix) = signal.interrupted_mix() {
                assert_ne!([system, mic], [0, 0]);
                assert!(audio.contains(&mix));
            } else {
                assert_eq!([system, mic], [0, 0]);
                assert!(audio.contains("No missing input frames in the measured mix."));
            }
            assert_eq!(signal.published_mix_range(), Some(0..94_400));
            println!("Lite retry missing frames: {system} {mic}");
        } else {
            assert!(audio.contains(&signal.interrupted_mix().unwrap()));
        }
        let copied = retry::click_text(&ctx, &mut desktop, "Copy interrupted audio report");
        assert!(matches!(copied.platform_output.commands.as_slice(),
            [egui::OutputCommand::CopyText(text)] if text == &audio));
        let copied = retry::click_text(&ctx, &mut desktop, "Copy details");
        let [egui::OutputCommand::CopyText(message)] = copied.platform_output.commands.as_slice()
        else {
            panic!("missing current failure details");
        };
        prior_take.as_ref().unwrap().verify(&ctx, &mut desktop);
        assert_eq!(desktop.recorder.interrupted_audio.as_ref(), Some(&audio));
        assert_eq!(
            desktop.recorder.result.as_ref().unwrap().as_ref(),
            Err(message)
        );
        println!("Lite second failure: {message}");
        return;
    }
    if let Some(take) = &prior_take {
        let check_saved = env::var_os("RUSTSTUDIO_PRIVATE_PAUSE_RETRY").is_some();
        let copy_saved = |app: &mut Desktop| {
            assert!(app.recorder.has_saved_take());
            // Extra gap locations in the previous take can push the new
            // copy button below the 900 × 600 test viewport.
            let label = "Copy audio report";
            let mut pages = 0;
            while !draw(&ctx, app, None, false).0.shapes.iter().any(|item| {
                matches!(&item.shape, egui::Shape::Text(t) if t.galley.text() == label
                    && item.clip_rect.contains_rect(t.visual_bounding_rect()))
            }) {
                assert!(pages < 12, "saved audio report did not scroll into view");
                retry::scroll_report(&ctx, app, -0.1);
                pages += 1;
            }
            let output = retry::click_text(&ctx, app, label);
            if pages > 0 {
                // Return to the archived summary for the next clipboard check.
                retry::scroll_report(&ctx, app, 1.0);
            }
            let [egui::OutputCommand::CopyText(text)] = output.platform_output.commands.as_slice()
            else {
                panic!("missing saved audio report after retry");
            };
            assert!(text.starts_with("Saved take input coverage"));
            assert!(!text.contains(&app.folder));
            assert_eq!(
                text.matches("AAC preroll").count(),
                usize::from(preroll_trial && app.recorder.saved_files().unwrap().count.get() > 1)
            );
            text.clone()
        };
        if check_saved {
            audio_report::print_retry_returns(desktop.recorder.saved_inputs.as_ref().unwrap());
        }
        let saved = check_saved.then(|| copy_saved(&mut desktop));
        take.verify(&ctx, &mut desktop);
        if let Some(saved) = saved {
            assert_eq!(saved, copy_saved(&mut desktop));
            for row in saved.lines() {
                if row.starts_with("Input timestamp gaps  ·")
                    || row.starts_with("Rejected repeated starts  ·")
                    || row.starts_with("First rejected repeat  ·")
                    || row.starts_with("Return to first rejected repeat  ·")
                    || row.starts_with("First repeat dispatch  ·")
                    || row.starts_with("First all-zero return positions  ·")
                    || row.starts_with("First all-zero return clock  ·")
                    || row.starts_with("Pause-marked gaps  ·")
                    || row.starts_with("Pause and EMPTY  ·")
                    || row.starts_with("PipeWire stream pause  ·")
                    || row.starts_with("Short PipeWire packets  ·")
                {
                    println!("Lite copied {row}");
                } else if row.starts_with("Clock estimate  ·") {
                    println!("Lite saved clock {row}");
                }
            }
        }
    }
    if steady
        && env::var_os("RUSTSTUDIO_PRIVATE_FIRST_CUT").is_some()
        && desktop.recorder.has_saved_take()
    {
        assert!(desktop.recorder.saved_files().unwrap().count.get() > 2);
        assert_eq!(desktop.recorder.saved_aac_preroll, preroll_trial);
        let label = "Show 00002.mp4";
        let mut visible = false;
        for _ in 0..12 {
            let (frame, _) = draw(&ctx, &mut desktop, None, false);
            visible = frame.shapes.iter().any(|shape| {
                matches!(&shape.shape, egui::Shape::Text(t)
                    if t.galley.text() == label
                    && shape.clip_rect.contains_rect(t.visual_bounding_rect()))
            });
            if visible {
                break;
            }
            retry::scroll_report(&ctx, &mut desktop, -0.1);
        }
        assert!(visible, "first cut button did not scroll into view");
        desktop.reveal_private(&ctx, label);
        assert_eq!(desktop.recorder.aac_preroll, preroll_trial);
    }
    let result = desktop.recorder.result.as_ref().unwrap().as_ref();
    if let Some(folder) = parent {
        if retry_cancel {
            assert!(!started && !desktop.failure_visible);
            if refused_pin.is_some() {
                assert!(desktop.recorder.fixed_microphone().is_none());
                assert!(!desktop.recorder.failed_microphone_pin);
                assert!(desktop.texture.is_none());
                assert_eq!(desktop.peaks, [0.0; 2]);
                assert_eq!(desktop.rms, [0.0; 2]);
                assert!(desktop.recorder.saved_inputs.is_none());
                assert!(!desktop.recorder.repeat_pending());
            }
            assert_eq!(desktop.recorder.outcome, Some(Outcome::Cancelled));
            if cancel_preview {
                let signal = monitored.unwrap();
                assert!(signal.waiting() && signal.stop_requested());
                assert_eq!(signal.frames(), 0);
                assert_eq!(signal.published_video_report(), None);
                println!("Lite cancelled the active 720p30 preview before F9.");
            } else {
                assert!(monitored.is_none());
            }
            assert_eq!(desktop.recorder.state(), State::Idle);
            assert_eq!(desktop.recorder.frames, 0);
            assert_eq!(desktop.recording_action(), None);
            assert!(
                result
                    .unwrap()
                    .contains("Earlier recording files are unchanged")
            );
            assert_eq!(std::fs::read_dir(folder).unwrap().count(), 1);
            assert!(prior_take.is_some());
            assert_eq!(desktop.recorder.published_folder(), None);
            assert_eq!(desktop.recorder.mode().name(), "720p30");
            println!("Lite retry cancelled with earlier report intact.");
            return;
        }
        if steady && result.is_err() {
            let files = monitored.as_ref().map_or(0, |c| c.completed_segments());
            let failure = steady_failure(desktop.recorder.deadline, desktop.recorder.frames, files);
            panic!("{failure}");
        }
        let saved = result.unwrap();
        let signal = monitored.unwrap();
        if adjust_mix {
            let settled = settled_clips.unwrap();
            assert_eq!(signal.submitted_clipping(), Some(settled));
            assert_eq!(desktop.recorder.saved_clipping, Some(settled));
            assert_eq!(desktop.gains(), [50; 2]);
            println!(
                "Lite reduced mix at frame {}, stable after 5 s, first clip {}, total {}",
                adjusted_at.unwrap(), settled.first, settled.frames
            );
        }
        let report = desktop.recorder.encoder_report.as_deref().unwrap();
        assert!(report.starts_with(&format!("Saved take  ·  {}", signal.mode().name())));
        if preroll_trial {
            let edits = signal.linux_aac_edit_report().unwrap();
            assert_eq!(report.lines().filter(|line| *line == edits).count(), 1);
            println!("{edits}");
        } else {
            assert!(!report.contains("Linux AAC edits"));
        }
        audio_report::check_worker_timing(&desktop.audio_report(), &signal);
        if steady && env::var_os("RUSTSTUDIO_PRIVATE_MIX_RUNS").is_some() {
            for line in desktop.audio_report().lines() {
                if line.starts_with("Incomplete 10 ms blocks  ·") {
                    println!("Lite copied {line}");
                }
            }
        }
        if let Some(n) = signal.audio_cpus_at_open() {
            let first = format!("Audio worker at open  ·  Allowed logical CPUs {n}");
            assert_eq!(desktop.audio_report().lines().filter(|s| *s == first).count(), 1);
            println!("Lite audio worker CPUs at open {n}");
        }
        if let Some(n) = signal.audio_cpus_at_stop() {
            println!("Lite audio worker CPUs at stop {n}");
        }
        let worker = signal.encoder_report().unwrap();
        let pictures = signal.picture_use().unwrap();
        assert_eq!(pictures.submitted, signal.frames());
        assert_eq!(report.matches(&pictures.to_string()).count(), 1);
        println!("{pictures}");
        assert!(worker.starts_with(&format!("Encoder worker: {} frames,", signal.frames())));
        assert!(report.contains(worker));
        let segment = signal.slowest_finalization().unwrap();
        assert!((1..=signal.completed_segments()).contains(&segment.segment));
        let finalization = studio_recorder::finalization_report(segment);
        assert_eq!(
            report.lines().filter(|line| *line == finalization).count(),
            1
        );
        encoder::check_file_sync(&signal, report);
        println!("{finalization}");
        assert!(report.ends_with(&format!(
            "{} for encoder backlog ({} early), {} for deadlines",
            signal.preview_skips(),
            signal.early_encoder_skips(),
            signal.preview_deadline_skips()
        )));
        let queue = signal.encoder_backlog().unwrap();
        assert_eq!(queue.waiting, 0);
        assert_eq!(signal.active_encoder_time(), None);
        assert_eq!(signal.frames(), desktop.recorder.frames);
        let video_duration = signal.published_video_duration();
        assert_eq!(
            video_duration.as_nanos(),
            u128::from(signal.frames() + fps / 30) * 1_000_000_000 / u128::from(fps)
        );
        assert!(saved.contains(&session::video_duration_label(video_duration)));
        assert_eq!(
            signal.peak_encoder_window().is_some(),
            signal.frames() >= 12
        );
        if let Some(peak) = signal.peak_encoder_window() {
            assert!(!peak.is_zero());
            println!(
                "Lite peak encoder window {:.3} ms",
                peak.as_secs_f64() * 1000.0
            );
        }
        let skips = signal.preview_skips();
        let early = signal.early_encoder_skips();
        assert!(early <= skips);
        let work =
            sampled_work.map_or_else(|| "none".to_owned(), |time| time.as_micros().to_string());
        println!("Lite encoder work: sampled peak us {work}, {early} early preview skips");
        let late = signal.preview_deadline_skips();
        assert!(skips + late <= signal.frames().div_ceil(fps / 10));
        println!("Lite preview deadline skips: {late}");
        let reads = &desktop.delivery.reads;
        assert!(reads.recovered <= reads.runs && reads.runs <= reads.busy);
        println!(
            "Lite thumbnail reads: {} busy, {} runs, {} ready within two retries",
            reads.busy, reads.runs, reads.recovered
        );
        for (name, phase) in desktop.delivery.phases() {
            println!(
                "Lite delivery {name}: {} new, {} held, {} over 150 ms, p95 <= {} ms, peak {} ms",
                phase.samples,
                phase.held,
                phase.over_limit(),
                phase.p95_upper_ms().unwrap_or(0),
                phase.peak_ms()
            );
            let [before, convert, wait, update] = phase.peak.map(|span| span.as_nanos());
            let [a, b, c, d] = phase.crossings;
            println!(
                "Lite stages {name}: crossed {a}/{b}/{c}/{d}, peak #{} before {before}, convert {convert}, wait {wait}, update {update} ns",
                phase.peak_index
            );
        }
        if cadence || paced {
            desktop.delivery.trial.report();
        }
        if cadence {
            println!("Lite repaint interval {} ms", LIVE_REPAINT.as_millis());
        } else if paced {
            println!(
                "Lite egui schedule {passes} passes, {adjusted} adjusted timers, longest {} ms",
                longest.as_nanos().div_ceil(1_000_000)
            );
        }
        println!(
            "Lite encoder queue sampled peak {sampled_peak}/{}, drained at {} frames, {skips} preview updates skipped for encoding.",
            queue.capacity,
            signal.frames()
        );
        assert!(saved.contains(&folder));
        assert!(saved.ends_with(&format!(
            "{}  ·  OpenH264 (software) + VisualOn AAC",
            desktop.recorder.mode().name()
        )));
        let mut recordings = std::fs::read_dir(&folder)
            .unwrap()
            .map(|item| item.unwrap().path())
            .filter(|path| prior_folder != Some(path));
        let directory = recordings.next().unwrap();
        assert!(recordings.next().is_none());
        assert!(saved.contains(directory.to_str().unwrap()));
        if prior_folder.is_some() {
            assert_eq!(desktop.recorder.published_folder(), directory.to_str());
            println!("Lite retry saved in {}", directory.display());
        }
        if let Some(check) = live {
            assert_eq!(saw_encoder, [true, true]);
            check.verify(&directory);
        }
        let segments = std::fs::read_dir(directory).unwrap().count();
        assert!(saved.starts_with(&format!("Saved {segments} MP4")));
        assert_eq!(
            desktop.recorder.outcome,
            Some(Outcome::Saved {
                segments: segments as u32
            })
        );
        if audio_trial && !across_cut {
            assert_eq!(segments, 1);
        } else {
            assert!(segments >= 2);
        }
        let observed = stop.unwrap().elapsed();
        let latency = signal
            .stop_to_finalization()
            .expect("explicit stop before publication");
        assert!(started && latency <= observed && observed < Duration::from_secs(5));
        assert!(saved.contains(&session::stop_duration_label(latency)));
        println!(
            "Lite stop to final MP4: {} us",
            latency.as_nanos().div_ceil(1000)
        );
        let upper = max_seconds * fps;
        assert!((target..upper).contains(&desktop.recorder.frames));
        assert_eq!(
            desktop.recorder.elapsed_seconds(),
            desktop.recorder.frames / fps
        );
        if fps == 60 {
            println!(
                "Lite verified {} preview, F9 and saved take.",
                signal.mode().name()
            );
        }
        if gap_test {
            assert!(
                recovered[1],
                "mic interruption {interrupted:?}, recovery {recovered:?}"
            );
            assert!(
                !both_gap || recovered[0],
                "system interruption {interrupted:?}, recovery {recovered:?}"
            );
            println!("Lite interrupted {interrupted:?}, recovered {recovered:?}");
            if bursts {
                assert!(
                    saw_bursts && cleared_bursts,
                    "repeated warning {saw_bursts}, cleared {cleared_bursts}"
                );
                println!("Lite showed and cleared repeated mic loss during recording.");
            }
            if both_gap {
                assert!(saw_both && desktop.recorder.both_missing >= 4800);
                assert!(
                    desktop
                        .shared_gap_notice()
                        .unwrap()
                        .starts_with("Last take")
                );
            }
            assert!(saw_warning && desktop.recorder.missing[1] >= 4800);
        } else if let Some(check) = activity {
            assert!(check.ready());
            let [system, mic] = desktop.recorder.saved_inputs.as_ref().unwrap();
            assert!(system.activity.silent_blocks >= 300 && system.activity.muted_blocks > 0);
            assert!(system.activity.signal_blocks > 0 && mic.activity.signal_blocks > 0);
            assert_eq!(mic.activity.muted_blocks, 0);
        } else {
            assert!(hid_preview && resumed);
        }
        assert_eq!(desktop.recorder.frames % 3, 0);
        for (i, name) in ["system", "microphone"].into_iter().enumerate() {
            let missing = desktop.recorder.missing[i];
            assert_eq!(desktop.interruption_hint(i), None);
            assert_eq!(desktop.gap_notice(i).is_some(), missing > 0);
            assert_eq!(desktop.saved_gap_notice(i).is_some(), missing > 0);
            if let Some(gap) = &desktop.recorder.saved_gaps[i] {
                println!(
                    "Lite {name} longest {} frames from {}",
                    gap.end - gap.start,
                    gap.start
                );
            }
            println!("Lite {name} missing {missing} frames");
        }
        assert_eq!(
            desktop.shared_gap_notice().is_some(),
            desktop.recorder.both_missing > 0
        );
        println!("Lite both missing {} frames", desktop.recorder.both_missing);
        assert_eq!(
            desktop.saved_shared_gap_notice().is_some(),
            desktop.recorder.both_missing > 0
        );
        if let Some(gap) = &desktop.recorder.saved_shared_gap {
            println!(
                "Lite both longest {} frames from {}",
                gap.end - gap.start,
                gap.start
            );
        }
        println!("Lite saved {} frames", desktop.recorder.frames);
        if steady {
            let output = retry::click_text(&ctx, &mut desktop, "Copy audio report");
            let [egui::OutputCommand::CopyText(report)] =
                output.platform_output.commands.as_slice()
            else {
                panic!("expected the saved audio report");
            };
            assert_eq!(report, &desktop.audio_report());
            assert!(!report.contains(&desktop.folder));
            for row in report.lines() {
                if row.starts_with("Clock estimate  ·") {
                    println!("Lite saved clock {row}");
                } else if row.starts_with("Input timestamp gaps  ·")
                    || row.starts_with("Gaps without a discontinuity flag  ·")
                    || row.starts_with("Late packet retrieval  ·")
                    || row.starts_with("Late mixer delivery  ·")
                    || row.starts_with("Buffer gaps by input  ·")
                    || row.starts_with("Simultaneous buffer gaps  ·")
                    || row.starts_with("PipeWire stream pause  ·")
                    || row.starts_with("Short PipeWire packets  ·")
                {
                    println!("Lite copied {row}");
                }
            }
        }
        if refused_pin.is_some() || env::var_os("RUSTSTUDIO_PRIVATE_SWITCH_MIC").is_some() {
            assert!(desktop.recorder.fixed_microphone().is_none());
            assert!(desktop.preview_notice().contains("the default microphone"));
        } else if fixed {
            assert!(desktop.recorder.fixed_microphone().unwrap().is_bound());
            assert!(desktop.preview_notice().contains("the fixed microphone"));
        }
        if matches!(
            scenario.as_str(),
            "lite-repeat"
                | "lite-repeat-fixed-mic"
                | "lite-repeat-cancel"
                | "lite-repeat-key-cancel"
        ) {
            let first = desktop.recorder.published_folder().unwrap().to_owned();
            repeat::check(
                &ctx,
                &mut desktop,
                &first,
                scenario.ends_with("-cancel"),
                scenario == "lite-repeat-key-cancel",
            );
        } else if matches!(
            scenario.as_str(),
            "lite-repeat-reopen" | "lite-repeat-key-reopen" | "lite-repeat-key-edit-reopen"
        ) {
            desktop.volume = [85, 95];
            retry::click_text(&ctx, &mut desktop, "Remember settings");
        }
    } else {
        assert!(result.unwrap_err().contains(&desktop.folder));
        assert!(matches!(desktop.recorder.state(), State::Failed(_)));
        assert_eq!(desktop.recorder.frames, 0);
    }
}

#[test]
fn alternating_loss_warning_requires_both_inputs_and_an_active_timeline() {
    let mut app = Desktop::new(false);
    let hint = |app: &Desktop| app.alternating_loss_hint(2400, false);
    assert_eq!(hint(&app), None);
    let (release, wait) = std::sync::mpsc::channel();
    app.recorder.launch("test".into(), [100; 2], move |_| {
        wait.recv().unwrap();
        Ok(studio_recorder::Outcome::Cancelled)
    });
    assert_eq!(app.alternating_loss_hint(2399, false), None);
    assert!(hint(&app).unwrap().contains("both devices"));
    assert_eq!(app.alternating_loss_hint(2400, true), None);
    for i in 0..2 {
        app.muted[i] = true;
        assert_eq!(hint(&app), None);
        app.muted[i] = false;
        app.volume[i] = 0;
        assert_eq!(hint(&app), None);
        app.volume[i] = 100;
    }
    let signal = app.recorder.control().unwrap().clone();
    signal.start();
    assert_eq!(hint(&app), None);
    app.recorder.frames = 1;
    assert!(hint(&app).is_some());
    assert_eq!(app.alternating_loss_hint(0, false), None);
    signal.stop();
    assert_eq!(hint(&app), None);
    release.send(()).unwrap();
}

#[test]
fn gap_warnings_distinguish_monitoring_from_saved_audio_and_clear_on_cancel() {
    let mut desktop = Desktop::new(false);
    assert_eq!(desktop.gap_notice(0), None);
    assert_eq!(desktop.shared_gap_notice(), None);
    desktop.recorder.both_missing = 1;
    desktop.recorder.saved_shared_gap = Some(48_000..48_002);
    assert_eq!(desktop.saved_shared_gap_notice(), None);
    desktop.recorder.saved_shared_gap = Some(48_000..48_001);
    assert_eq!(
        desktop.saved_shared_gap_notice().unwrap(),
        "Longest gap  ·  1 ms at 00:00:01.000"
    );
    assert_eq!(
        desktop.shared_gap_notice().unwrap(),
        "Last take  ·  1 ms missing from both inputs"
    );
    desktop.recorder.missing = [1, 72000];
    desktop.recorder.saved_gaps = [Some(0..1), Some(178_709_279..178_781_279)];
    assert_eq!(
        desktop.saved_gap_notice(0).unwrap(),
        "Longest gap  ·  1 ms at 00:00:00.000"
    );
    assert_eq!(
        desktop.saved_gap_notice(1).unwrap(),
        "Longest gap  ·  1500 ms at 01:02:03.109"
    );
    assert_eq!(
        desktop.gap_notice(0).unwrap(),
        "Last take  ·  1 ms filled with silence"
    );
    assert_eq!(
        desktop.gap_notice(1).unwrap(),
        "Last take  ·  1.50 s filled with silence"
    );
    let (release, wait) = std::sync::mpsc::channel();
    desktop.recorder.launch("test".into(), [100; 2], move |_| {
        wait.recv().unwrap();
        Ok(studio_recorder::Outcome::Cancelled)
    });
    assert_eq!(desktop.gap_notice(0), None);
    assert_eq!(desktop.shared_gap_notice(), None);
    assert_eq!(desktop.recorder.saved_gaps, [None, None]);
    assert_eq!(desktop.recorder.saved_shared_gap, None);
    assert_eq!(desktop.saved_shared_gap_notice(), None);
    assert_eq!(desktop.saved_gap_notice(1), None);
    desktop.recorder.missing = [96, 480];
    desktop.recorder.both_missing = 48;
    assert!(desktop.shared_gap_notice().unwrap().starts_with("Preview"));
    assert!(desktop.gap_notice(1).unwrap().starts_with("Preview"));
    desktop.recorder.control().unwrap().start();
    assert_eq!(desktop.gap_notice(1), None);
    assert_eq!(desktop.shared_gap_notice(), None);
    desktop.recorder.frames = 3;
    assert!(
        desktop
            .shared_gap_notice()
            .unwrap()
            .starts_with("Recording")
    );
    assert!(desktop.gap_notice(1).unwrap().starts_with("Recording"));
    release.send(()).unwrap();
    let start = std::time::Instant::now();
    while desktop.recorder.control().is_some() {
        desktop.recorder.poll();
        assert!(start.elapsed() < Duration::from_secs(2));
    }
    assert_eq!(desktop.gap_notice(1), None);
    assert_eq!(desktop.shared_gap_notice(), None);
}
