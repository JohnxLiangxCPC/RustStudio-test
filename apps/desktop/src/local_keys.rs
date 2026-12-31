//! Local F9 commands are scoped to the focused Lite window. Global shortcut
//! activations have a separate opt-in mailbox.
use super::{Desktop, RecordingAction, egui};
use egui::{Context, Event, Key, Modifiers};

pub(super) fn editing(ctx: &Context) -> bool {
    // egui clears focus on Escape before Desktop::view receives the key.
    ctx.text_edit_focused()
        || ctx.memory(|m| {
            m.had_focus_last_frame(super::folder::editor_id())
                || [false, true].into_iter().any(|updating| {
                    m.had_focus_last_frame(super::studio::caption_editor_id(updating))
                })
        })
}

fn pressed(ctx: &Context, chord: Modifiers) -> bool {
    !editing(ctx)
        && ctx.input(|input| {
            input.focused
                && input.viewport().visible() != Some(false)
                && input.events.iter().any(|event| {
                    matches!(
                        event,
                        Event::Key {
                            key: Key::F9,
                            pressed: true,
                            repeat: false,
                            modifiers,
                            ..
                        } if *modifiers == chord
                    )
                })
        })
}

impl Desktop {
    pub(super) fn repeat_requested(&self, ctx: &Context) -> bool {
        self.can_repeat() && pressed(ctx, Modifiers::SHIFT)
    }

    pub(super) fn recording_key(&self, ctx: &Context) -> Option<RecordingAction> {
        let action = self.recording_action()?;
        if !pressed(ctx, Modifiers::NONE) {
            return None;
        }
        #[cfg(any(
            windows,
            all(target_os = "macos", feature = "macos-recording"),
            all(target_os = "linux", feature = "linux-recording")
        ))]
        if self.shortcut.handles_f9() {
            return None;
        }
        Some(action)
    }
}

#[cfg(test)]
pub(super) fn key_input() -> egui::RawInput {
    let mut input = egui::RawInput {
        screen_rect: Some(egui::Rect::from_min_size(
            egui::Pos2::ZERO,
            egui::vec2(900., 600.),
        )),
        ..Default::default()
    };
    for pressed in [true, false] {
        input.events.push(Event::Key {
            key: Key::F9,
            physical_key: None,
            pressed,
            repeat: false,
            modifiers: Modifiers::SHIFT,
        });
    }
    input
}

#[test]
fn only_an_explicit_focused_chord_can_repeat_a_completed_take() {
    use super::{AVAILABLE, draw};
    let ctx = Context::default();
    let mut app = Desktop::new(false);
    let dir = tempfile::tempdir().unwrap();
    // Even if a regression launches a worker, never open real inputs.
    app.folder = dir.path().join("missing").to_str().unwrap().into();
    let press = |app: &mut Desktop, input| {
        ctx.run_ui(input, |ui| app.view(ui)).textures_delta.clear();
    };
    press(&mut app, key_input());
    assert!(app.recorder.control().is_none());
    app.recorder.launch("saved".into(), [100; 2], |_| {
        Ok(studio_recorder::Outcome::Saved { segments: 1 })
    });
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(2);
    while app.recorder.control().is_some() {
        app.recorder.poll();
        assert!(std::time::Instant::now() < deadline);
    }
    let (output, _) = draw(&ctx, &mut app, None, false);
    assert_eq!(
        output
            .shapes
            .iter()
            .any(|s| matches!(&s.shape, egui::Shape::Text(t)
        if t.galley.text() == "Shift+F9" && s.clip_rect.contains_rect(t.visual_bounding_rect()))),
        AVAILABLE
    );
    for case in ["plain", "extra", "repeat", "unfocused", "hidden", "release"] {
        let mut input = key_input();
        let Event::Key {
            modifiers, pressed, ..
        } = &mut input.events[0]
        else {
            unreachable!()
        };
        match case {
            "plain" => *modifiers = Modifiers::NONE,
            "extra" => *modifiers |= Modifiers::CTRL,
            "repeat" => {
                // egui derives repeat from held keys, ignoring the raw flag.
                let mut held = key_input();
                held.events.truncate(1);
                if let Event::Key { modifiers, .. } = &mut held.events[0] {
                    *modifiers = Modifiers::NONE;
                }
                press(&mut app, held);
            }
            "unfocused" => input.focused = false,
            "hidden" => {
                input
                    .viewports
                    .get_mut(&input.viewport_id)
                    .unwrap()
                    .minimized = Some(true)
            }
            "release" => *pressed = false,
            _ => unreachable!(),
        }
        press(&mut app, input);
        assert!(app.recorder.control().is_none(), "{case}");
        assert!(app.recorder.has_saved_take(), "{case}");
    }

    ctx.run_ui(key_input(), |ui| {
        let edit = ui.text_edit_singleline(&mut String::new());
        edit.request_focus();
        assert!(ctx.text_edit_focused());
        assert!(!app.repeat_requested(&ctx));
        edit.surrender_focus();
    })
    .textures_delta
    .clear();

    // Escape can arrive alongside a local repeat request on the same frame.
    let path = app.folder.clone();
    crate::retry::click_text(&ctx, &mut app, &path);
    assert!(ctx.text_edit_focused());
    let mut dismiss = key_input();
    dismiss.events.insert(
        0,
        Event::Key {
            key: Key::Escape,
            physical_key: None,
            pressed: true,
            repeat: false,
            modifiers: Modifiers::NONE,
        },
    );
    press(&mut app, dismiss);
    assert!(!ctx.text_edit_focused());
    assert!(app.recorder.has_saved_take() && app.recorder.control().is_none());

    press(&mut app, key_input());
    assert_eq!(app.recorder.repeat_pending(), AVAILABLE);
    while app.recorder.control().is_some() {
        app.recorder.poll();
        assert!(std::time::Instant::now() < deadline);
    }
    if AVAILABLE {
        assert!(matches!(app.recorder.result, Some(Err(_))));
        press(&mut app, key_input());
        assert!(app.recorder.control().is_none());
    }
    assert_eq!(dir.path().read_dir().unwrap().count(), 0);
}

#[test]
fn plain_f9_needs_a_focused_window_and_a_ready_operation() {
    use super::{MINT, draw};
    let ctx = Context::default();
    let mut app = Desktop::new(false);
    let (done, wait) = std::sync::mpsc::channel();
    app.recorder.launch("test".into(), [100; 2], move |_| {
        wait.recv().unwrap();
        Ok(studio_recorder::Outcome::Cancelled)
    });
    let control = app.recorder.control().unwrap().clone();
    let plain = || {
        let mut input = key_input();
        for event in &mut input.events {
            if let Event::Key { modifiers, .. } = event {
                *modifiers = Modifiers::NONE;
            }
        }
        input
    };
    // Model the texture becoming available between input and dispatch.
    ctx.run_ui(plain(), |ui| {
        let pending = app.recording_key(&ctx);
        app.texture = Some(ctx.load_texture(
            "new preview",
            egui::ColorImage::filled([1, 1], MINT),
            Default::default(),
        ));
        app.controls(ui, pending);
    })
    .textures_delta
    .clear();
    assert!(control.waiting());

    draw(&ctx, &mut app, Some(Key::F9), true);
    let mut input = plain();
    input.focused = false;
    ctx.run_ui(input, |ui| app.view(ui)).textures_delta.clear();
    ctx.run_ui(plain(), |ui| {
        let edit = ui.text_edit_singleline(&mut String::new());
        edit.request_focus();
        assert_eq!(app.recording_key(&ctx), None);
        edit.surrender_focus();
        app.controls(ui, Some(RecordingAction::Stop));
    })
    .textures_delta
    .clear();
    assert!(control.waiting() && !control.stop_requested());
    draw(&ctx, &mut app, Some(Key::F9), false);
    assert!(!control.waiting());
    done.send(()).unwrap();
}

#[test]
fn escape_leaves_the_folder_editor_before_it_can_close_lite() {
    use crate::{draw, retry::click_text};
    use egui::{ViewportCommand, ViewportId};
    let ctx = Context::default();
    let mut app = Desktop::new(false);
    app.folder = "Recordings".into();
    click_text(&ctx, &mut app, "Recordings");
    assert!(ctx.text_edit_focused());
    let escape = |app: &mut Desktop| {
        let (frame, _) = draw(&ctx, app, Some(Key::Escape), false);
        frame.viewport_output[&ViewportId::ROOT]
            .commands
            .contains(&ViewportCommand::Close)
    };
    assert!(!escape(&mut app));
    assert!(!ctx.text_edit_focused());
    assert!(escape(&mut app));
}
