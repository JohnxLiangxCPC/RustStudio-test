//! Keep IME candidates in a separate buffer until the user commits them.
use eframe::egui::{
    Context, Event, Id, ImeEvent, Response, TextBuffer, TextEdit, Ui, text::CCursorRange,
    text_edit::TextEditState,
};

pub(crate) struct Preedit {
    text: String,
    before: TextEditState,
}

pub(crate) fn prepare(ctx: &Context, id: Id, text: &str, pending: &mut Option<Preedit>) {
    // Window focus and widget focus are distinct. A late preedit may
    // accompany deactivation even while the widget still owns IME events.
    if !ctx.input(|i| i.focused) {
        ctx.memory_mut(|m| m.surrender_focus(id));
    }
    if !ctx.memory(|m| m.has_focus(id)) {
        if let Some(draft) = pending.take() {
            draft.before.store(ctx, id);
            ctx.memory_mut(|m| m.interrupt_ime());
        }
        return;
    }
    if pending.is_none()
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
        *pending = Some(Preedit {
            text: text.to_owned(),
            before,
        });
    }
}

pub(crate) fn edit(
    ui: &mut Ui,
    id: Id,
    text: &mut String,
    pending: &mut Option<Preedit>,
    draw: impl FnOnce(&mut Ui, &mut String) -> Response,
) -> bool {
    let buffer = pending.as_mut().map_or(&mut *text, |draft| &mut draft.text);
    let edit = draw(ui, buffer);
    let Some(mut draft) = pending.take() else {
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
            *text = draft.text;
            state.set_undoer(draft.before.undoer());
            state.store(ui.ctx(), id);
            ui.ctx().request_repaint();
            return true;
        }
        // One input batch can commit a word and start the next. egui
        // selects the entire new candidate, including multibyte text.
        if let Some(range) = state.cursor.char_range() {
            text.clone_from(&draft.text);
            text.delete_char_range(range.as_sorted_char_range());
            draft
                .before
                .cursor
                .set_char_range(Some(CCursorRange::one(range.sorted_cursors()[0])));
        }
    }
    if edit.has_focus() && composing {
        *pending = Some(draft);
    } else {
        draft.before.store(ui.ctx(), id);
        ui.ctx().request_repaint();
    }
    committed
}
