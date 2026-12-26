//! Keep transient input method text out of the recording destination.
use super::{Desktop, editor_id};
use eframe::egui::{
    Context, Event, ImeEvent, TextBuffer, TextEdit, Ui, text::CCursorRange,
    text_edit::TextEditState,
};

pub(super) struct Draft {
    text: String,
    before: TextEditState,
}

impl Desktop {
    // The preview and settings buttons are evaluated before the editor. Block
    // them from the first candidate frame until the editor processes a commit.
    pub(crate) fn prepare_folder_input(&mut self, ctx: &Context) {
        let id = editor_id();
        // Window focus and widget focus are distinct. A late preedit may
        // accompany deactivation even while the widget still owns IME events.
        if !ctx.input(|i| i.focused) {
            ctx.memory_mut(|m| m.surrender_focus(id));
        }
        if !ctx.memory(|m| m.has_focus(id)) {
            if let Some(draft) = self.picker.draft.take() {
                draft.before.store(ctx, id);
                ctx.memory_mut(|m| m.interrupt_ime());
            }
            return;
        }
        if self.picker.draft.is_none()
            && ctx.input(|i| {
                i.events.iter().any(
                    |e| matches!(e, Event::Ime(ImeEvent::Preedit { text, .. }) if !text.is_empty()),
                )
            })
        {
            // egui writes preedit text directly into the TextBuffer. Give it
            // separate undo history so undo cannot bring back a candidate.
            let before = TextEdit::load_state(ctx, id).unwrap_or_default();
            let mut state = TextEditState::default();
            state.cursor = before.cursor;
            state.store(ctx, id);
            self.picker.draft = Some(Draft {
                text: self.folder.clone(),
                before,
            });
        }
    }

    pub(super) fn edit_destination(&mut self, ui: &mut Ui, editable: bool, width: f32) -> bool {
        let id = editor_id();
        let buffer = self
            .picker
            .draft
            .as_mut()
            .map_or(&mut self.folder, |d| &mut d.text);
        let edit = ui.add_enabled(
            editable,
            TextEdit::singleline(buffer)
                .id(id)
                .desired_width(width)
                .hint_text("Existing folder"),
        );
        let Some(mut draft) = self.picker.draft.take() else {
            return edit.changed();
        };
        let (committed, composing) = ui.input(|i| {
            let mut committed = false;
            let mut composing = true;
            for event in &i.events {
                match event {
                    Event::Ime(ImeEvent::Commit(text)) => {
                        committed |= !text.is_empty();
                        composing = false;
                    }
                    Event::Ime(ImeEvent::Preedit { text, .. }) => composing = !text.is_empty(),
                    _ => {}
                }
            }
            (committed, composing)
        });

        if committed {
            let mut state = TextEdit::load_state(ui.ctx(), id).unwrap_or_default();
            if !composing {
                self.folder = draft.text;
                state.set_undoer(draft.before.undoer());
                state.store(ui.ctx(), id);
                ui.ctx().request_repaint();
                return true;
            }
            // One input batch can commit a word and start the next. egui
            // selects the entire new candidate, including multibyte text.
            if let Some(range) = state.cursor.char_range() {
                self.folder.clone_from(&draft.text);
                self.folder.delete_char_range(range.as_sorted_char_range());
                draft
                    .before
                    .cursor
                    .set_char_range(Some(CCursorRange::one(range.sorted_cursors()[0])));
            }
        }
        if edit.has_focus() && composing {
            self.picker.draft = Some(draft);
        } else {
            draft.before.store(ui.ctx(), id);
            ui.ctx().request_repaint();
        }
        committed
    }
}

#[cfg(test)]
mod tests {
    use super::super::{Desktop, editor_id};
    use eframe::egui::{self, Context, Event, ImeEvent, Key, TextEdit, text::CCursorRange};

    fn frame(ctx: &Context, app: &mut Desktop, events: Vec<Event>) -> egui::FullOutput {
        let mut out = ctx.run_ui(
            egui::RawInput {
                screen_rect: Some(egui::Rect::from_min_size(
                    egui::Pos2::ZERO,
                    egui::vec2(900., 600.),
                )),
                events,
                ..Default::default()
            },
            |ui| app.view(ui),
        );
        out.textures_delta.clear();
        out
    }

    fn editor() -> (Context, Desktop) {
        let ctx = Context::default();
        crate::fonts::install(&ctx);
        let mut app = Desktop::new(false);
        app.folder = "舊資料夾".into();
        frame(&ctx, &mut app, vec![]);
        let id = editor_id();
        ctx.memory_mut(|m| m.request_focus(id));
        let mut state = TextEdit::load_state(&ctx, id).unwrap();
        state
            .cursor
            .set_char_range(Some(CCursorRange::select_all_str(&app.folder)));
        state.store(&ctx, id);
        assert!(frame(&ctx, &mut app, vec![]).platform_output.ime.is_some());
        (ctx, app)
    }

    fn candidate(text: &str) -> Event {
        Event::Ime(ImeEvent::Preedit {
            text: text.into(),
            active_range_chars: Some(0..text.chars().count()),
        })
    }

    fn commit(text: &str) -> Event {
        Event::Ime(ImeEvent::Commit(text.into()))
    }

    #[test]
    fn only_committed_text_changes_the_destination() {
        let (ctx, mut app) = editor();
        app.recorder.launch("saved".into(), [100; 2], |_| {
            Ok(studio_recorder::Outcome::Saved { segments: 1 })
        });
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(2);
        while app.recorder.control().is_some() {
            app.recorder.poll();
            assert!(std::time::Instant::now() < deadline);
            std::thread::yield_now();
        }
        assert_eq!(app.can_repeat(), studio_recorder::AVAILABLE);
        app.picker.notice = Some("Existing notice");
        for text in ["ㄌㄨ", "錄影"] {
            let mut events = vec![candidate(text)];
            events.extend(crate::local_keys::key_input().events);
            let out = frame(&ctx, &mut app, events);
            assert!(
                out.shapes
                    .iter()
                    .any(|s| matches!(&s.shape, egui::Shape::Text(t) if t.galley.text() == text))
            );
            assert!(
                out.shapes
                    .iter()
                    .any(|s| matches!(&s.shape, egui::Shape::Text(t)
                if t.galley.text() == "Finish typing to use this folder."))
            );
            assert!(!app.can_repeat());
            assert_eq!(app.folder, "舊資料夾");
            assert_eq!(app.picker.notice, Some("Existing notice"));
            assert!(app.recorder.control().is_none());
        }
        frame(&ctx, &mut app, vec![candidate(""), commit("錄影 教學")]);
        assert_eq!(app.folder, "錄影 教學");
        assert_eq!(app.can_repeat(), studio_recorder::AVAILABLE);
        assert!(app.recorder.has_saved_take());
        assert!(app.picker.notice.is_none());
        frame(&ctx, &mut app, vec![Event::Text(" 1".into())]);
        assert_eq!(app.folder, "錄影 教學 1");
    }

    #[test]
    fn cancelling_a_candidate_restores_the_original_selection() {
        for cancel in [candidate(""), commit("")] {
            let (ctx, mut app) = editor();
            frame(&ctx, &mut app, vec![candidate("暫存")]);
            frame(&ctx, &mut app, vec![cancel]);
            assert_eq!(app.folder, "舊資料夾");
            frame(&ctx, &mut app, vec![commit("新錄影")]);
            assert_eq!(app.folder, "新錄影");
        }
    }

    #[test]
    fn escape_during_composition_discards_only_the_candidate() {
        let (ctx, mut app) = editor();
        frame(&ctx, &mut app, vec![candidate("測試")]);
        let (out, _) = crate::draw(&ctx, &mut app, Some(Key::Escape), false);
        assert!(
            !out.viewport_output[&egui::ViewportId::ROOT]
                .commands
                .contains(&egui::ViewportCommand::Close)
        );
        assert_eq!(app.folder, "舊資料夾");
        assert!(!ctx.text_edit_focused());
    }

    #[test]
    fn a_commit_and_the_next_candidate_can_share_a_frame() {
        let (ctx, mut app) = editor();
        frame(&ctx, &mut app, vec![candidate("ㄌㄨ")]);
        frame(&ctx, &mut app, vec![commit("錄影"), candidate("ㄐ")]);
        assert_eq!(app.folder, "錄影");
        assert!(app.picker.busy());
        frame(&ctx, &mut app, vec![candidate("")]);
        assert_eq!(app.folder, "錄影");
        assert!(!app.picker.busy());
        frame(&ctx, &mut app, vec![commit("教學"), candidate("")]);
        assert_eq!(app.folder, "錄影教學");
    }

    #[test]
    fn losing_window_focus_cannot_publish_a_candidate() {
        let (ctx, mut app) = editor();
        frame(&ctx, &mut app, vec![candidate("暫存")]);
        ctx.run_ui(
            egui::RawInput {
                focused: false,
                events: vec![candidate("未完成")],
                ..Default::default()
            },
            |ui| app.view(ui),
        )
        .textures_delta
        .clear();
        assert_eq!(app.folder, "舊資料夾");
        assert!(!app.picker.busy());
        frame(&ctx, &mut app, vec![]);
        assert_eq!(app.folder, "舊資料夾");
    }

    #[test]
    fn a_pending_candidate_blocks_folder_selection_and_preview() {
        let (ctx, mut app) = editor();
        frame(&ctx, &mut app, vec![candidate("暫存")]);
        app.begin_folder(|_| panic!("unexpected picker"));
        assert!(!app.picker.pending());
        app.select_source();
        assert!(app.recorder.control().is_none());
        crate::retry::click_text(&ctx, &mut app, "Select source");
        assert!(app.recorder.control().is_none());
        assert_eq!(app.folder, "舊資料夾");
    }
}
