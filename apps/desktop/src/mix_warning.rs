//! Warn about disabled inputs and offer a proportional reduction for clipping.
use super::{CORAL, RichText, Ui, egui};

pub(super) fn silent(ui: &mut Ui, action: super::RecordingAction) {
    let message = match action {
        super::RecordingAction::Start => "Both inputs are off. Recording will start without sound.",
        super::RecordingAction::Stop => "Both inputs are off. Recording without sound.",
    };
    ui.add(egui::Label::new(RichText::new(message).color(super::AMBER).size(12.0)).wrap())
        .on_hover_text("For sound, clear Mute and raise the volume on at least one input. Capture permissions still apply.");
}

fn reduced([system, mic]: [u8; 2]) -> Option<[u8; 2]> {
    let total = u16::from(system) + u16::from(mic);
    if total <= 100 || system > 100 || mic > 100 {
        return None;
    }
    // Round one linear gain and give the remainder to the other input.
    let system = ((u16::from(system) * 100 + total / 2) / total) as u8;
    Some([system, 100 - system])
}

pub(super) fn show(ui: &mut Ui, clipped: bool, stopping: bool, gains: [u8; 2]) -> Option<[u8; 2]> {
    if !clipped || stopping || gains == [0, 0] {
        return None;
    }
    ui.add(egui::Label::new(
        RichText::new("Mix clipped. Lower one or both volumes.").color(CORAL).size(12.0)
    ).wrap())
    .on_hover_text("The combined audio exceeded 0 dBFS in the last second, even if each input stayed below it.");
    let [system, mic] = reduced(gains)?;
    ui.small_button(format!("Use system {system}% and mic {mic}%"))
        .on_hover_text("Scale both volumes to a combined 100%, keeping their balance to the nearest percentage point. Only future audio changes.")
        .clicked()
        .then_some([system, mic])
}

#[test]
fn silent_mix_warns_without_changing_volume_or_blocking_f9() {
    use super::{Desktop, Key, MINT, draw};
    use std::time::{Duration, Instant};

    let ctx = egui::Context::default();
    let mut app = Desktop::new(false);
    let (release, wait) = std::sync::mpsc::channel();
    app.recorder.launch("test".into(), [100; 2], move |_| {
        let _ = wait.recv();
        Ok(studio_recorder::Outcome::Cancelled)
    });
    let signal = app.recorder.control().unwrap().clone();
    let warning = |app: &mut Desktop, key| {
        let output = draw(&ctx, app, key, false).0;
        output.shapes.iter().find_map(|item| match &item.shape {
            egui::Shape::Text(t) if t.galley.text().starts_with("Both inputs are off.") => {
                assert!(item.clip_rect.contains_rect(t.visual_bounding_rect()));
                Some(t.galley.text().to_owned())
            }
            _ => None,
        })
    };
    app.muted = [true; 2];
    assert!(warning(&mut app, None).is_none());
    app.texture = Some(ctx.load_texture(
        "frame",
        egui::ColorImage::filled([1, 1], MINT),
        Default::default(),
    ));
    app.poll.expect(false, Instant::now() + Duration::from_millis(100));
    let preview = "Both inputs are off. Recording will start without sound.";
    for (volume, muted) in [
        ([85, 95], [true, true]),
        ([0, 0], [false, false]),
        ([0, 95], [false, true]),
        ([85, 0], [true, false]),
    ] {
        app.volume = volume;
        app.muted = muted;
        assert_eq!(warning(&mut app, None).as_deref(), Some(preview));
        assert_eq!((app.volume, app.muted), (volume, muted));
    }
    app.volume[1] = 1;
    assert!(warning(&mut app, None).is_none());
    app.volume[1] = 0;
    assert!(signal.waiting());
    warning(&mut app, Some(Key::F9));
    assert!(!signal.waiting());
    assert_eq!(
        warning(&mut app, None).as_deref(),
        Some("Both inputs are off. Recording without sound.")
    );
    app.muted[0] = false;
    assert!(warning(&mut app, None).is_none());
    app.muted[0] = true;
    app.recorder.stop();
    release.send(()).unwrap();
    assert!(warning(&mut app, None).is_none());
    let start = Instant::now();
    while app.recorder.control().is_some() {
        app.update_session(&ctx);
        assert!(start.elapsed() < Duration::from_secs(2));
    }
    assert!(warning(&mut app, None).is_none());
}

#[test]
fn mix_warning_wraps_and_clears_on_recovery_or_stop() {
    let ctx = egui::Context::default();
    for (clipped, stopping) in [(true, false), (false, false), (true, true)] {
        let mut output = ctx.run_ui(Default::default(), |ui| {
            ui.set_width(150.0);
            assert_eq!(show(ui, clipped, stopping, [100, 100]), None);
        });
        output.textures_delta.clear();
        let message = output.shapes.iter().find_map(|shape| match &shape.shape {
            egui::Shape::Text(text) => Some(text),
            _ => None,
        });
        if clipped && !stopping {
            let label = message.unwrap();
            assert!(label.galley.text().contains("Lower one or both volumes"));
            assert!(label.galley.rows.len() > 1);
            assert_eq!(label.galley.job.sections[0].format.color, CORAL);
        } else {
            assert!(message.is_none());
        }
    }
}

#[test]
fn proportional_reduction_keeps_both_inputs_and_limits_full_scale_sums() {
    for a in 0..=100u8 {
        for b in 0..=100u8 {
            let total = a + b;
            let result = reduced([a, b]);
            if total <= 100 {
                assert_eq!(result, None);
                continue;
            }
            let [x, y] = result.unwrap();
            assert!((1..=a).contains(&x) && (1..=b).contains(&y));
            assert_eq!(x + y, 100);
            let error = (u16::from(x) * u16::from(total)).abs_diff(u16::from(a) * 100);
            assert!(2 * error <= u16::from(total));
            let combined = f32::from(x) / 100.0 + f32::from(y) / 100.0;
            assert!(studio_core::audio::limit_interval(&mut [[combined, -combined]]).is_none());
            assert_eq!(reduced([x, y]), None);
        }
    }
}

#[test]
fn apply_only_on_explicit_click_and_never_reenable_a_muted_input() {
    let ctx = egui::Context::default();
    let mut desktop = super::Desktop::new(false);
    desktop.volume = [100, 50];
    let render = |desktop: &mut super::Desktop, input| {
        let mut frame = ctx.run_ui(input, |ui| {
            ui.set_width(195.0);
            if let Some(levels) = show(ui, true, false, desktop.gains()) {
                desktop.volume = levels;
            }
        });
        frame.textures_delta.clear();
        frame.shapes.iter().find_map(|item| match &item.shape {
            egui::Shape::Text(t) if t.galley.text() == "Use system 67% and mic 33%" => {
                assert!(item.clip_rect.contains_rect(t.visual_bounding_rect()));
                Some(t.visual_bounding_rect().center())
            }
            _ => None,
        })
    };
    for muted in [[true, false], [false, true], [true, true]] {
        desktop.muted = muted;
        assert!(render(&mut desktop, Default::default()).is_none());
        assert_eq!(desktop.volume, [100, 50]);
    }
    desktop.muted = [false; 2];
    let pos = render(&mut desktop, Default::default()).unwrap();
    assert_eq!(desktop.volume, [100, 50]);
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
    render(&mut desktop, input);
    assert_eq!(desktop.gains(), [67, 33]);
    assert!(render(&mut desktop, Default::default()).is_none());
}
