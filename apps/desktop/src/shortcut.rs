//! One mailbox per opt-in. Late callbacks cannot affect a new registration.
use super::{AMBER, Desktop, MINT, RecordingAction};
use eframe::egui::{Context, RichText, Ui};
use std::sync::{Arc, Mutex};
use studio_platform::shortcuts::{Event, Listener};

#[derive(Default)]
pub(super) struct GlobalShortcut {
    listener: Option<Listener>,
    inbox: Arc<Mutex<Inbox>>,
}

#[derive(Default)]
struct Inbox {
    status: Option<Event>,
    armed: Option<RecordingAction>,
    pending: Option<RecordingAction>,
}

impl Inbox {
    fn publish(&mut self, event: Event) {
        if event == Event::Pressed {
            if matches!(self.status, Some(Event::Bound(_))) {
                self.pending = self.armed;
            }
        } else {
            self.pending = None;
            self.status = Some(event);
        }
    }

    // A press received during preview must never become a stop and vice versa.
    fn take(&mut self, current: Option<RecordingAction>) -> Option<RecordingAction> {
        self.armed = current;
        self.pending.take().filter(|a| Some(*a) == current)
    }
}

impl GlobalShortcut {
    fn enable(&mut self, ctx: Context) {
        let inbox = self.inbox.clone();
        match Listener::listen(move |event| {
            inbox.lock().unwrap().publish(event);
            ctx.request_repaint();
        }) {
            Ok(listener) => self.listener = Some(listener),
            Err(_) => self.inbox.lock().unwrap().publish(Event::Unavailable),
        }
    }

    pub(super) fn settings(&mut self, ui: &mut Ui) {
        let status = self.inbox.lock().unwrap().status.clone();
        let mut enabled = self.listener.is_some() || status.is_some();
        if ui
            .checkbox(&mut enabled, "Global recording shortcut")
            .on_hover_text(if cfg!(any(windows, target_os = "macos")) {
                "Use Ctrl+Shift+F9 even when minimized. Select a source and wait for a preview first."
            } else {
                "Ask the desktop for Ctrl+Shift+F9. Select a source and wait for a preview first."
            })
            .changed()
        {
            *self = Self::default();
            if enabled {
                self.enable(ui.ctx().clone());
            }
            ui.ctx().request_repaint();
            return;
        }
        if !enabled {
            return;
        }
        let reason = match status {
            Some(Event::Bound(key)) => {
                ui.label(RichText::new(format!("Start / stop anywhere   {key}")).color(MINT));
                return;
            }
            Some(Event::Cancelled) => "Request cancelled",
            Some(Event::Closed) => "Shortcut session closed",
            Some(Event::Unassigned) => "No key assigned",
            Some(Event::InUse) => "Ctrl+Shift+F9 is already in use",
            Some(Event::Unavailable) => "Global shortcut unavailable",
            _ => {
                ui.label("Waiting for the desktop…");
                return;
            }
        };
        ui.label(
            RichText::new(format!(
                "{reason}. Use F9 here or turn this off and on to retry."
            ))
            .color(AMBER),
        );
    }

    pub(super) fn handles_f9(&self) -> bool {
        matches!(&self.inbox.lock().unwrap().status, Some(Event::Bound(key)) if key.eq_ignore_ascii_case("F9"))
    }
}

impl Desktop {
    pub(super) fn process_shortcut(&mut self) {
        let action = self
            .shortcut
            .inbox
            .lock()
            .unwrap()
            .take(self.recording_action());
        if let Some(action) = action {
            self.perform(action);
            self.shortcut.inbox.lock().unwrap().armed = None;
        }
    }

    // Hidden windows get logic calls without UI passes. Poll completion and
    // readiness without consuming the preview frame or updating textures.
    pub(super) fn background(&mut self, ctx: &Context) {
        // eframe runs logic before painting and can also call it alone.
        // A close request must be answered even when visibility is unknown.
        if ctx.input(|i| i.viewport().close_requested()) {
            self.guard_close(ctx);
        }
        if ctx.input(|i| i.viewport().visible() == Some(false)) {
            self.poll = Default::default();
            self.previous_rgb = None;
            self.recorder.disarm_repeat();
            self.poll_recording();
            if let Some(control) = self.recorder.control() {
                control.set_preview_visible(false);
            }
            self.process_shortcut();
            if self.recorder.control().is_some() {
                ctx.request_repaint_after(std::time::Duration::from_millis(80));
            }
        }
    }
}

#[cfg(all(test, target_os = "linux"))]
impl GlobalShortcut {
    pub(super) fn bind_private(&mut self, ctx: &Context) {
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(2);
        self.enable(ctx.clone());
        loop {
            if let Some(status) = self.inbox.lock().unwrap().status.clone() {
                assert_eq!(status, Event::Bound("Ctrl+Alt+R".into()));
                return;
            }
            assert!(
                std::time::Instant::now() < deadline,
                "test shortcut was not assigned"
            );
            std::thread::sleep(std::time::Duration::from_millis(5));
        }
    }

    pub(super) fn unbind_private(&mut self) {
        let inbox = Arc::downgrade(&self.inbox);
        *self = Self::default();
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(2);
        while inbox.upgrade().is_some() {
            assert!(
                std::time::Instant::now() < deadline,
                "test shortcut session stayed open"
            );
            std::thread::sleep(std::time::Duration::from_millis(5));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{MINT, draw};
    use eframe::egui::{self, Key, RawInput};
    use std::sync::mpsc;

    #[test]
    fn presses_cannot_cross_recording_phases_or_outlive_a_binding() {
        use RecordingAction::{Start, Stop};
        let mut inbox = Inbox::default();
        inbox.take(Some(Start));
        inbox.publish(Event::Pressed);
        assert_eq!(inbox.take(Some(Start)), None);
        inbox.publish(Event::Bound("Alt+R".into()));
        inbox.publish(Event::Pressed);
        assert_eq!(inbox.take(Some(Stop)), None);
        inbox.publish(Event::Pressed);
        inbox.publish(Event::Pressed);
        assert_eq!(inbox.take(Some(Stop)), Some(Stop));
        assert_eq!(inbox.take(Some(Stop)), None);
        inbox.publish(Event::Pressed);
        inbox.publish(Event::Closed);
        assert_eq!(inbox.take(Some(Stop)), None);
        let mut shortcut = GlobalShortcut::default();
        let stale = shortcut.inbox.clone();
        shortcut = GlobalShortcut::default();
        stale.lock().unwrap().publish(Event::Bound("F9".into()));
        assert!(!shortcut.handles_f9());
    }

    #[test]
    fn occupied_chord_shows_fallback_and_discards_a_queued_press() {
        let ctx = Context::default();
        let mut app = Desktop::new(false);
        let inbox = app.shortcut.inbox.clone();
        {
            let mut state = inbox.lock().unwrap();
            state.publish(Event::Bound("Ctrl+Shift+F9".into()));
            state.take(Some(RecordingAction::Start));
            state.publish(Event::Pressed);
            state.publish(Event::InUse);
            state.publish(Event::Pressed);
            assert_eq!(state.take(Some(RecordingAction::Start)), None);
        }
        let (output, _) = draw(&ctx, &mut app, None, false);
        assert!(output.shapes.iter().any(|shape| matches!(
            &shape.shape, egui::Shape::Text(label)
                if label.galley.text().contains("Ctrl+Shift+F9 is already in use. Use F9 here")
        )));
        assert!(!app.shortcut.handles_f9());
        assert!(app.recorder.control().is_none());
    }

    #[test]
    fn hidden_shortcut_needs_preview_and_respects_confirmation() {
        let ctx = Context::default();
        let mut app = Desktop::new(false);
        assert!(app.shortcut.listener.is_none());
        let inbox = app.shortcut.inbox.clone();
        let send = |event| inbox.lock().unwrap().publish(event);
        send(Event::Bound("F9".into()));
        send(Event::Pressed);
        let (done, rx) = mpsc::channel();
        app.recorder.launch("test".into(), [100; 2], move |_| {
            rx.recv().unwrap();
            Ok(studio_recorder::Outcome::Cancelled)
        });
        let signal = app.recorder.control().unwrap().clone();
        let _ = draw(&ctx, &mut app, None, false);
        send(Event::Pressed);
        app.texture = Some(ctx.load_texture(
            "frame",
            egui::ColorImage::filled([1, 1], MINT),
            Default::default(),
        ));
        let _ = draw(&ctx, &mut app, Some(Key::F9), false);
        assert!(signal.waiting());
        send(Event::Pressed);
        let _ = draw(&ctx, &mut app, Some(Key::Escape), false);
        assert!(app.confirm && signal.waiting());
        send(Event::Pressed);
        app.confirm = false;
        let mut hidden = RawInput::default();
        hidden
            .viewports
            .get_mut(&hidden.viewport_id)
            .unwrap()
            .minimized = Some(true);
        app.previous_rgb = Some(vec![0; 3]);
        app.recorder.arm_repeat(None);
        assert!(app.recorder.repeat_pending());
        let _ = ctx.run_logic(&hidden, |ctx| app.background(ctx));
        assert!(app.previous_rgb.is_none());
        assert!(!app.recorder.repeat_pending());
        assert!(signal.waiting());
        send(Event::Pressed);
        let _ = ctx.run_logic(&hidden, |ctx| app.background(ctx));
        assert!(!signal.waiting());
        assert!(!signal.stop_requested());
        assert!(!signal.preview_enabled());
        let _ = draw(&ctx, &mut app, None, false);
        assert!(signal.preview_enabled());
        app.recorder.stop();
        done.send(()).unwrap();
    }

    #[test]
    fn modified_f9_is_reserved_for_the_desktop_and_plain_f9_survives_denial() {
        let ctx = Context::default();
        let mut app = Desktop::new(false);
        app.shortcut.inbox.lock().unwrap().publish(Event::Cancelled);
        let (done, rx) = mpsc::channel();
        app.recorder.launch("test".into(), [100; 2], move |_| {
            rx.recv().unwrap();
            Ok(studio_recorder::Outcome::Cancelled)
        });
        app.texture = Some(ctx.load_texture(
            "frame",
            egui::ColorImage::filled([1, 1], MINT),
            Default::default(),
        ));
        let signal = app.recorder.control().unwrap().clone();
        let mut input = RawInput::default();
        for pressed in [true, false] {
            input.events.push(egui::Event::Key {
                key: Key::F9,
                physical_key: None,
                pressed,
                repeat: false,
                modifiers: egui::Modifiers::CTRL | egui::Modifiers::SHIFT,
            });
        }
        ctx.run_ui(input, |ui| app.view(ui)).textures_delta.clear();
        assert!(signal.waiting());
        let _ = draw(&ctx, &mut app, Some(Key::F9), false);
        assert!(!signal.waiting());
        app.recorder.stop();
        done.send(()).unwrap();
    }
}
