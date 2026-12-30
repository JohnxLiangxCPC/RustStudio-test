//! Drive the full Lite window on a private recording. Only the test harness
//! opens this panel. Compare the applied snapshot against the decoded MP4.
use super::{COLORS, egui};
use crate::{Desktop, RecordingAction, draw, retry};

#[derive(Default)]
pub(crate) struct Trial {
    step: usize,
    segments: u32,
}

fn visible(output: &egui::FullOutput, label: &str) -> egui::Pos2 {
    output
        .shapes
        .iter()
        .find_map(|s| match &s.shape {
            egui::Shape::Text(t)
                if t.galley.text() == label
                    && s.clip_rect.contains_rect(t.visual_bounding_rect()) =>
            {
                Some(t.visual_bounding_rect().center())
            }
            _ => None,
        })
        .unwrap_or_else(|| panic!("missing visible {label}"))
}

// Edit on a tall viewport, then check Stop at Lite's minimum size.
fn edit(ctx: &egui::Context, app: &mut Desktop, label: &str) {
    let mut paint = |events| {
        let input = egui::RawInput {
            screen_rect: Some(egui::Rect::from_min_size(
                egui::Pos2::ZERO,
                egui::vec2(900., 1250.),
            )),
            events,
            ..Default::default()
        };
        let mut out = ctx.run_ui(input, |ui| app.view(ui));
        out.textures_delta.clear();
        out
    };
    let pos = visible(&paint(vec![]), label);
    let press = |pressed| egui::Event::PointerButton {
        pos,
        button: egui::PointerButton::Primary,
        pressed,
        modifiers: Default::default(),
    };
    paint(vec![
        egui::Event::PointerMoved(pos),
        press(true),
        press(false),
    ]);
}

impl Trial {
    pub(crate) fn observe(&mut self, ctx: &egui::Context, app: &mut Desktop) {
        let Some(&second) = [2, 6, 10, 14].get(self.step) else {
            return;
        };
        if app.recorder.elapsed_seconds() < second {
            return;
        }
        let signal = app.recorder.control().unwrap().clone();
        assert!(signal.completed_segments() > self.segments);
        self.segments = signal.completed_segments();
        let mode = app.recorder.mode();
        match self.step {
            0 => {
                retry::click_text(ctx, app, "Studio draft");
                edit(ctx, app, "Navy");
            }
            1 => {
                edit(ctx, app, "Duplicate scene");
                edit(ctx, app, "Mint");
                edit(ctx, app, "Center");
                edit(ctx, app, "Rotate 90°");
                let scene = app.studio.draft.as_ref().unwrap().editor.snapshot();
                let frame = scene.render_reference().unwrap();
                assert_eq!(frame.pixels[0], COLORS[0].1);
                assert_eq!(frame.pixels[90 * 320 + 160], COLORS[1].1);
                edit(ctx, app, "Reset layer");
                edit(ctx, app, "Navy #2");
                edit(ctx, app, "Hide");
                edit(ctx, app, "Apply overlay");
                assert!(signal.overlay_active());
            }
            2 => {
                edit(ctx, app, "Coral");
                edit(ctx, app, "Fade to draft");
                edit(ctx, app, "Scene 1");
                retry::click_text(ctx, app, "Studio draft");
            }
            _ => {
                retry::click_text(ctx, app, "Studio draft");
                edit(ctx, app, "Scene 2");
                edit(ctx, app, "Delete scene");
                edit(ctx, app, "Confirm delete");
                assert!(signal.overlay_active());
                assert!(!signal.overlay_fading());
                edit(ctx, app, "Fade out");
                assert_eq!(
                    app.studio
                        .draft
                        .as_ref()
                        .unwrap()
                        .editor
                        .draft()
                        .order
                        .len(),
                    1
                );
            }
        }
        if self.step < 3 {
            assert_eq!(signal.overlay_active(), matches!(self.step, 1 | 2));
        }
        assert_eq!(app.studio.open, self.step != 2);
        let draft = app.studio.draft.as_ref().unwrap();
        let image = draft.editor.snapshot().render_reference().unwrap();
        assert_eq!(image.pixels[0], COLORS[usize::from(self.step == 1)].1);
        visible(&draw(ctx, app, None, false).0, "Stop    F9");
        assert!(!signal.stop_requested() && !signal.waiting());
        assert_eq!(app.recorder.mode(), mode);
        assert_eq!(app.recording_action(), Some(RecordingAction::Stop));
        self.step += 1;
    }

    pub(crate) fn stop(&self, ctx: &egui::Context, app: &mut Desktop) {
        let signal = app.recorder.control().unwrap().clone();
        assert_eq!(self.step, 4);
        assert!(!signal.overlay_active());
        assert!(app.studio.open && signal.completed_segments() > self.segments);
        retry::click_text(ctx, app, "Stop    F9");
        assert!(signal.stop_requested());
    }
}

pub(crate) fn finish(ctx: &egui::Context, app: &mut Desktop) {
    assert!(app.studio.open && app.recorder.has_saved_take());
    retry::click_text(ctx, app, "Studio draft");
    assert!(!app.studio.open);
    println!("Lite stopped from an open Studio draft");
}
