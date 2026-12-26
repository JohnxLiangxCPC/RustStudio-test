//! An OS close can arrive on a logic-only pass. Cancel it before polling
//! the worker so even a concurrent finalization gets a visible result.
use super::{Desktop, State, egui};
use egui::{Context, Event, Key, ViewportCommand};

impl Desktop {
    pub(super) fn poll_recording(&mut self) {
        let active = self.recorder.control().is_some();
        if let Some(reading) = self.recorder.poll()
            && reading.parent == std::path::Path::new(&self.folder)
        {
            self.space_check.preflight(reading.available);
        }
        if active && self.recorder.control().is_none() {
            self.unseen_result = true;
            self.confirm = false;
        }
    }

    pub(super) fn guard_close(&mut self, ctx: &Context) -> bool {
        let active = self.recorder.control().is_some();
        if !active && !self.unseen_result {
            return false;
        }
        self.confirm = active && self.recorder.state() != State::Stopping;
        self.recorder.disarm_repeat();
        ctx.send_viewport_cmd(ViewportCommand::CancelClose);
        if ctx.input(|i| i.viewport().visible() == Some(false)) {
            ctx.send_viewport_cmd(ViewportCommand::Minimized(false));
            ctx.send_viewport_cmd(ViewportCommand::Focus);
        }
        true
    }

    pub(super) fn close_input(&mut self, ctx: &Context) -> bool {
        // Native closes are handled by logic, including when no UI is drawn.
        if ctx.input(|i| i.viewport().close_requested()) {
            return true;
        }
        let escape = ctx.input(|input| {
            input.focused
                && input.viewport().visible() != Some(false)
                && input.events.iter().any(|event| {
                    matches!(
                        event,
                        Event::Key {
                            key: Key::Escape,
                            pressed: true,
                            repeat: false,
                            ..
                        }
                    )
                })
        });
        if escape && super::local_keys::editing(ctx) {
            return false;
        }
        if escape && !self.guard_close(ctx) {
            ctx.send_viewport_cmd(ViewportCommand::Close);
        }
        escape
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use egui::{RawInput, ViewportId};
    use std::sync::mpsc;

    #[test]
    fn holding_escape_through_completion_cannot_close_the_result() {
        let ctx = Context::default();
        let mut app = Desktop::new(false);
        let (finish, wait) = mpsc::channel();
        app.recorder.launch("test".into(), [100; 2], move |_| {
            wait.recv().unwrap();
            Ok(studio_recorder::Outcome::Saved { segments: 1 })
        });
        let press = |app: &mut Desktop, pressed| {
            let mut input = RawInput::default();
            input.events.push(Event::Key {
                key: Key::Escape,
                physical_key: None,
                pressed,
                repeat: false,
                modifiers: Default::default(),
            });
            let mut output = ctx.run_ui(input, |ui| app.view(ui));
            output.textures_delta.clear();
            output.viewport_output[&ViewportId::ROOT].commands.clone()
        };
        assert!(press(&mut app, true).contains(&ViewportCommand::CancelClose));
        assert!(app.confirm);
        app.recorder.stop();
        finish.send(()).unwrap();
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(2);
        while app.recorder.control().is_some() {
            assert!(!press(&mut app, true).contains(&ViewportCommand::Close));
            assert!(std::time::Instant::now() < deadline);
        }
        assert!(app.recorder.has_saved_take() && !app.confirm);
        assert!(!press(&mut app, true).contains(&ViewportCommand::Close));
        press(&mut app, false);
        assert!(press(&mut app, true).contains(&ViewportCommand::Close));
    }

    #[cfg(any(
        windows,
        all(target_os = "macos", feature = "macos-recording"),
        all(target_os = "linux", feature = "linux-recording")
    ))]
    #[test]
    fn logic_only_close_restores_the_window_and_waits_for_the_result_to_be_drawn() {
        let ctx = Context::default();
        let mut app = Desktop::new(false);
        let (finish, wait) = mpsc::channel();
        app.recorder.launch("test".into(), [100; 2], move |_| {
            wait.recv().unwrap();
            Err(std::io::Error::other("Failed while finishing"))
        });
        app.recorder.arm_repeat(None);
        let mut close = RawInput::default();
        let id = ViewportId::ROOT;
        close
            .viewports
            .get_mut(&id)
            .unwrap()
            .events
            .push(egui::ViewportEvent::Close);
        let output = ctx.run_logic(&close, |ctx| app.background(ctx));
        assert!(output.viewport_commands[&id].contains(&ViewportCommand::CancelClose));
        assert!(app.confirm && !app.recorder.repeat_pending());
        assert!(!app.recorder.control().unwrap().stop_requested());

        close.viewports.get_mut(&id).unwrap().minimized = Some(true);
        let output = ctx.run_logic(&close, |ctx| app.background(ctx));
        let commands = &output.viewport_commands[&id];
        assert!(commands.contains(&ViewportCommand::Minimized(false)));
        assert!(commands.contains(&ViewportCommand::Focus));
        app.recorder.stop();
        finish.send(()).unwrap();
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(2);
        while app.recorder.control().is_some() {
            let output = ctx.run_logic(&close, |ctx| app.background(ctx));
            assert!(output.viewport_commands[&id].contains(&ViewportCommand::CancelClose));
            assert!(!app.confirm);
            assert!(std::time::Instant::now() < deadline);
        }
        assert!(app.unseen_result);
        close.viewports.get_mut(&id).unwrap().minimized = Some(false);
        let mut shown = ctx.run_ui(close.clone(), |ui| {
            app.background(ui.ctx());
            app.view(ui);
        });
        shown.textures_delta.clear();
        assert!(
            shown.viewport_output[&id]
                .commands
                .contains(&ViewportCommand::CancelClose)
        );
        assert!(!app.unseen_result && app.failure_visible);
        let next = ctx.run_logic(&close, |ctx| app.background(ctx));
        assert!(
            !next
                .viewport_commands
                .get(&id)
                .is_some_and(|commands| commands.contains(&ViewportCommand::CancelClose))
        );
    }
}

#[test]
fn final_publication_is_visible_at_minimum_size_and_clears_on_reselection() {
    use super::{Desktop, Outcome, segment_label};
    use std::time::{Duration, Instant};
    let ctx = Context::default();
    let mut app = Desktop::new(false);
    let render = |app: &mut Desktop| {
        let mut output = ctx.run_ui(
            egui::RawInput {
                screen_rect: Some(egui::Rect::from_min_size(
                    egui::Pos2::ZERO,
                    egui::vec2(730., 500.),
                )),
                ..Default::default()
            },
            |ui| app.view(ui),
        );
        output.textures_delta.clear();
        output
            .shapes
            .into_iter()
            .filter_map(|s| {
                if let egui::Shape::Text(label) = s.shape {
                    let rect = label.visual_bounding_rect();
                    if rect.max.y < 60. && s.clip_rect.contains_rect(rect) {
                        return Some(label.galley.text().to_owned());
                    }
                }
                None
            })
            .collect::<Vec<_>>()
    };
    let finish = |app: &mut Desktop| {
        let start = Instant::now();
        while app.recorder.control().is_some() {
            app.poll_recording();
            assert!(start.elapsed() < Duration::from_secs(2));
        }
        render(app)
    };
    app.recorder.launch("first".into(), [100; 2], |_| {
        Ok(Outcome::Saved { segments: 28800 })
    });
    let header = finish(&mut app);
    assert!(header.contains(&"Finished".into()), "{header:?}");
    let files = segment_label(28800);
    assert!(header.contains(&files), "{header:?}");
    app.recorder
        .launch("next".into(), [100; 2], |_| Ok(Outcome::Cancelled));
    assert!(app.recorder.outcome.is_none());
    let cancelled = finish(&mut app);
    assert!(!cancelled.contains(&files));
    assert!(cancelled.contains(&"Cancelled".into()), "{cancelled:?}");
    app.recorder.launch("last".into(), [100; 2], |_| {
        Err(std::io::Error::other("no space"))
    });
    let failed = finish(&mut app);
    assert!(!failed.contains(&files));
    assert!(failed.contains(&"Failed".into()), "{failed:?}");
}

/// Exercise real close requests during private PipeWire capture. Only the
/// headless test drives the two buttons and waits for the worker here.
#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
pub(super) fn private_trial(ctx: &Context, app: &mut Desktop) {
    use super::{Outcome, draw, retry, segment_label};
    use std::time::{Duration, Instant};
    let id = egui::ViewportId::ROOT;
    let mut hidden = egui::RawInput::default();
    let viewport = hidden.viewports.get_mut(&id).unwrap();
    viewport.minimized = Some(true);
    viewport.events.push(egui::ViewportEvent::Close);
    let signal = app.recorder.control().unwrap().clone();
    for button in ["Keep open", "Stop and finish"] {
        let output = ctx.run_logic(&hidden, |ctx| app.background(ctx));
        let commands = &output.viewport_commands[&id];
        assert!(commands.contains(&ViewportCommand::CancelClose));
        assert!(commands.contains(&ViewportCommand::Minimized(false)));
        assert!(app.confirm && !signal.stop_requested());
        // Let egui measure and center the modal after the restore.
        draw(ctx, app, None, false);
        retry::click_text(ctx, app, button);
        assert!(!app.confirm, "{button} did not dismiss the confirmation");
        if button == "Keep open" {
            assert_eq!(app.recorder.state(), State::Running);
            assert!(!signal.stop_requested());
        }
    }
    assert!(signal.stop_requested());
    assert_eq!(app.recorder.state(), State::Stopping);
    let start = Instant::now();
    while app.recorder.control().is_some() {
        let output = ctx.run_logic(&hidden, |ctx| app.background(ctx));
        assert!(output.viewport_commands[&id].contains(&ViewportCommand::CancelClose));
        assert!(!app.confirm);
        assert!(start.elapsed() < Duration::from_secs(5));
        std::thread::sleep(Duration::from_millis(10));
    }
    assert!(app.unseen_result);
    let Some(Outcome::Saved { segments }) = app.recorder.outcome else {
        panic!("expected a completed recording: {:?}", app.recorder.result)
    };
    assert_eq!(segments, signal.completed_segments());
    let (shown, _) = draw(ctx, app, None, false);
    for text in ["Finished".to_string(), segment_label(segments)] {
        assert!(shown.shapes.iter().any(|s| matches!(&s.shape,
            egui::Shape::Text(t) if t.galley.text() == text && s.clip_rect.contains_rect(t.visual_bounding_rect()))),
            "missing {text}");
    }
    assert!(!app.unseen_result);
    println!("Lite confirmed close after Keep open and showed {segments} finished MP4s.");
}

#[test]
fn destination_and_record_controls_remain_visible_below_long_reports() {
    use super::Desktop;
    for size in [egui::vec2(730., 500.), egui::vec2(900., 600.)] {
        let ctx = Context::default();
        let mut app = Desktop::new(false);
        app.folder = "Recordings".into();
        let screen = egui::Rect::from_min_size(egui::Pos2::ZERO, size);
        for result in [
            None,
            Some(Err("Long recording error\n".repeat(48))),
            Some(Ok("Saved video\n".repeat(48))),
        ] {
            app.recorder.result = result;
            let mut output = ctx.run_ui(
                egui::RawInput {
                    screen_rect: Some(screen),
                    ..Default::default()
                },
                |ui| app.view(ui),
            );
            output.textures_delta.clear();
            let visible = |text: &str| {
                output.shapes.iter().any(|s| {
                    matches!(&s.shape,
                egui::Shape::Text(t) if t.galley.text() == text &&
                    s.clip_rect.intersect(screen).contains_rect(t.visual_bounding_rect()))
                })
            };
            for label in ["Save in", "Recordings", "Record    F9"] {
                assert!(visible(label), "missing {label} at {size:?}");
            }
            if studio_recorder::AVAILABLE {
                assert!(visible("Browse…") && visible("Check space"));
            }
            if app.recorder.result.is_none() {
                assert!(visible("Select source"));
            }
        }
    }
}
