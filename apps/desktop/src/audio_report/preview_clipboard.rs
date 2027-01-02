//! Drive the actual preview buttons without a display or a host clipboard.
use super::Desktop;
use eframe::egui;

pub(crate) fn copy(app: &Desktop, live: bool) -> (String, String) {
    let ctx = egui::Context::default();
    let draw = |time, events| {
        let input = egui::RawInput {
            screen_rect: Some(egui::Rect::from_min_size(
                egui::Pos2::ZERO,
                egui::vec2(900.0, 600.0),
            )),
            events,
            time: Some(time),
            ..Default::default()
        };
        let mut frame = ctx.run_ui(input, |ui| app.offer_preview_gaps(ui));
        frame.textures_delta.clear();
        frame
    };
    let label = if live {
        "Copy preview gaps"
    } else {
        "Copy last preview gaps"
    };
    let pos = draw(0.0, vec![])
        .shapes
        .iter()
        .find_map(|item| match &item.shape {
            egui::Shape::Text(t) if t.galley.text() == label => {
                Some(t.visual_bounding_rect().center())
            }
            _ => None,
        })
        .unwrap();
    let enter = draw(0.1, vec![egui::Event::PointerMoved(pos)]);
    assert!(enter.platform_output.commands.is_empty());
    // Hold the pointer still through the tooltip delay and sizing pass.
    for time in [1.0, 1.05, 1.1, 2.0] {
        let frame = draw(time, vec![]);
        assert!(frame.platform_output.commands.is_empty());
    }
    let hover = draw(2.1, vec![]);
    assert!(hover.platform_output.commands.is_empty());
    let text = hover
        .shapes
        .iter()
        .filter_map(|item| match &item.shape {
            egui::Shape::Text(t) => Some(t.galley.text()),
            _ => None,
        })
        .collect::<Vec<_>>()
        .join("\n");
    let click = |pressed| egui::Event::PointerButton {
        pos,
        button: egui::PointerButton::Primary,
        pressed,
        modifiers: egui::Modifiers::NONE,
    };
    let press = draw(2.2, vec![click(true)]);
    assert!(press.platform_output.commands.is_empty());
    let output = draw(2.3, vec![click(false)]).platform_output;
    let [egui::OutputCommand::CopyText(report)] = output.commands.as_slice() else {
        panic!("expected exactly one preview report");
    };
    (text, report.clone())
}

#[test]
fn preview_buttons_copy_only_the_selected_snapshot() {
    let mut app = Desktop::new(false);
    let (release, wait) = std::sync::mpsc::channel();
    app.recorder.launch("private".into(), [100; 2], move |_| {
        let _ = wait.recv_timeout(std::time::Duration::from_secs(5));
        Ok(studio_recorder::Outcome::Cancelled)
    });
    let snapshot = studio_recorder::PreviewLoss {
        through: 72_000,
        missing: [128, 0],
        longest_input: [Some((48_000, 48_128)), None],
        ..Default::default()
    };
    app.recorder.preview_loss = snapshot;
    let (hover, report) = copy(&app, true);
    assert!(hover.contains("System audio  ·  Longest gap"), "{hover:?}");
    assert!(!hover.contains("Microphone  ·  Longest gap"));
    assert!(report.contains("Live snapshot"));
    assert!(report.contains("Frames [48000..48128)"));
    assert!(!report.contains("private"));
    let cancelled = Desktop::last_preview_report(
        snapshot,
        app.recorder.control().unwrap(),
        &Ok(studio_recorder::Outcome::Cancelled),
    )
    .unwrap();
    release.send(()).unwrap();
    let start = std::time::Instant::now();
    while app.recorder.control().is_some() {
        assert!(start.elapsed().as_secs() < 5);
        app.recorder.poll();
        std::thread::yield_now();
    }
    app.recorder.last_preview_report = Some(cancelled.clone());
    let (_, report) = copy(&app, false);
    assert_eq!(report, cancelled);
    assert!(report.contains("Cancelled preview"));
    assert!(!report.contains("Live snapshot"));
}
