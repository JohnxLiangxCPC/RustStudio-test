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

// The fixture has a small red patch that distinguishes it from the Mint swatch.
fn drop_image(ctx: &egui::Context, app: &mut Desktop, path: std::path::PathBuf) {
    #[derive(Debug)]
    struct Drop(std::path::PathBuf);
    impl egui::DroppedFile for Drop {
        fn path(&self) -> &std::path::Path {
            &self.0
        }
        fn bytes(&self) -> Result<Vec<u8>, String> {
            panic!("unbounded image read")
        }
    }
    let mut input = egui::RawInput::default();
    input.dropped_files.push(std::sync::Arc::new(Drop(path)));
    ctx.run_ui(input, |ui| app.view(ui)).textures_delta.clear();
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(1);
    while app.studio.draft.as_ref().unwrap().loading.is_some() {
        assert!(std::time::Instant::now() < deadline);
        std::thread::sleep(std::time::Duration::from_millis(5));
        draw(ctx, app, None, false).0.textures_delta.clear();
    }
    let draft = app.studio.draft.as_ref().unwrap();
    assert_eq!(draft.error, None);
    let frame = draft.editor.snapshot().render_reference().unwrap();
    assert_eq!(frame.pixels[64 * 320 + 16], [255, 0, 0, 255]);
    assert_eq!(draft.editor.draft().images.pixel_count(), 160 * 90);
}

// Capture a synthetic reference under the first glyph. This rectangle
// lies entirely over Mint and outside the later Coral placement.
fn caption(ctx: &egui::Context, app: &mut Desktop) {
    ctx.all_styles_mut(|s| s.animation_time = 0.0);
    edit(ctx, app, "Text layer");
    edit(ctx, app, "Title or caption");
    let input = egui::RawInput {
        screen_rect: Some(egui::Rect::from_min_size(
            egui::Pos2::ZERO,
            egui::vec2(900., 1250.),
        )),
        events: vec![egui::Event::Text("Start".into())],
        ..Default::default()
    };
    ctx.run_ui(input, |ui| app.view(ui)).textures_delta.clear();
    edit(ctx, app, "Add text");
    let draft = app.studio.draft.as_ref().unwrap();
    let original = draft.editor.snapshot();
    let selection = draft.selected;
    edit(ctx, app, "Edit text");
    edit(ctx, app, "Shadow");
    edit(ctx, app, "Cancel edit");
    assert!(std::sync::Arc::ptr_eq(
        &original,
        &app.studio.draft.as_ref().unwrap().editor.snapshot()
    ));
    edit(ctx, app, "Edit text");
    edit(ctx, app, "Start");
    let modifiers = egui::Modifiers {
        ctrl: true,
        command: true,
        ..Default::default()
    };
    let select = |pressed| egui::Event::Key {
        key: egui::Key::A,
        physical_key: None,
        pressed,
        repeat: false,
        modifiers,
    };
    let input = egui::RawInput {
        screen_rect: Some(egui::Rect::from_min_size(
            egui::Pos2::ZERO,
            egui::vec2(900., 1250.),
        )),
        events: vec![
            select(true),
            select(false),
            egui::Event::Text("繁中".into()),
        ],
        ..Default::default()
    };
    ctx.run_ui(input, |ui| app.view(ui)).textures_delta.clear();
    edit(ctx, app, "Update text");
    let draft = app.studio.draft.as_ref().unwrap();
    assert_eq!(draft.selected, selection);
    let layer = draft.editor.draft().scenes[original.root().scene.0]
        .items
        .last()
        .unwrap();
    assert_eq!(Some(layer.id), selection);
    assert!(draft.caption.updated(layer.source.unwrap(), "繁中"));
    println!("Lite edited caption and kept the placement");
    edit(ctx, app, "Center");
    let draft = app.studio.draft.as_ref().unwrap();
    assert_eq!(draft.error, None);
    let frame = draft.editor.snapshot().render_reference().unwrap();
    let mut luma = Vec::new();
    for y in 78..90 {
        for x in 128..160 {
            let [r, g, b, a] = frame.pixels[y * 320 + x];
            assert_eq!(a, 255);
            let v = 16.0 + 0.1826 * f64::from(r) + 0.6142 * f64::from(g) + 0.0620 * f64::from(b);
            luma.push(v.round() as u8);
        }
    }
    assert!(luma.iter().any(|&v| v > 215));
    assert!(luma.iter().any(|&v| v < 140));
    println!("Lite synthetic caption luma {luma:?}");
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
                if let Some(path) = std::env::var_os("RUSTSTUDIO_PRIVATE_DRAFT_IMAGE") {
                    drop_image(ctx, app, path.into());
                } else {
                    edit(ctx, app, "Mint");
                }
                edit(ctx, app, "Center");
                edit(ctx, app, "Rotate 90°");
                let scene = app.studio.draft.as_ref().unwrap().editor.snapshot();
                let frame = scene.render_reference().unwrap();
                assert_eq!(frame.pixels[0], COLORS[0].1);
                assert_eq!(frame.pixels[90 * 320 + 160], COLORS[1].1);
                edit(ctx, app, "Reset layer");
                edit(ctx, app, "Navy #2");
                edit(ctx, app, "Hide");
                if std::env::var_os("RUSTSTUDIO_PRIVATE_CAPTION").is_some() {
                    caption(ctx, app);
                }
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
                assert_eq!(
                    app.studio
                        .draft
                        .as_ref()
                        .unwrap()
                        .editor
                        .draft()
                        .images
                        .pixel_count(),
                    0
                );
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
