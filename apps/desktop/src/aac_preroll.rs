//! Linux-only AAC decoder history, chosen before the recording control is shared.
use super::{Recorder, Ui, egui};
use studio_recorder::Control;

pub(super) fn configure(fresh: Control, enabled: bool) -> Control {
    if enabled {
        fresh
            .with_linux_aac_edits()
            .expect("new preview control has not been shared")
    } else {
        fresh
    }
}

pub(super) fn append_notice(report: &mut String, enabled: bool, files: u32) {
    if enabled && files > 1 {
        report.push_str(
            "\nAAC preroll  ·  Each later MP4 repeats three AAC packets (64 ms). Check the previous audio before sharing. The cut can fall inside a packet. Follow MP4 edit lists instead of removing a fixed duration.",
        );
    }
}

pub(super) fn choose(ui: &mut Ui, recorder: &mut Recorder, editable: bool) {
    let unlocked = editable && recorder.control().is_none();
    let help = "Help standalone playback at MP4 cuts. Later files repeat three AAC packets (64 ms). MP4 edit lists specify how much to skip in each file.";
    ui.add_enabled(
        unlocked,
        egui::Checkbox::new(&mut recorder.aac_preroll, "Include AAC preroll"),
    )
    .on_hover_text(help)
    .on_disabled_hover_text(help);
    if recorder.aac_preroll {
        ui.add(egui::Label::new(super::RichText::new(
            "Each later MP4 includes audio from the previous segment. Use a player that supports edit lists."
        ).size(12.0).color(super::AMBER)).wrap());
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn warning_and_choice_require_an_explicit_unlocked_click() {
        let ctx = egui::Context::default();
        let mut recorder = Recorder::default();
        let mut frame = |unlocked, click: Option<egui::Pos2>| {
            let mut input = egui::RawInput::default();
            if let Some(pos) = click {
                input.events.push(egui::Event::PointerMoved(pos));
                for pressed in [true, false] {
                    input.events.push(egui::Event::PointerButton {
                        pos,
                        pressed,
                        button: egui::PointerButton::Primary,
                        modifiers: Default::default(),
                    });
                }
            }
            let mut output = ctx.run_ui(input, |ui| {
                ui.set_width(212.0);
                choose(ui, &mut recorder, unlocked);
            });
            output.textures_delta.clear();
            let mut button = None;
            let mut warning = false;
            for shape in output.shapes {
                if let egui::Shape::Text(t) = shape.shape {
                    if t.galley.text() == "Include AAC preroll" {
                        button = Some(t.visual_bounding_rect().center());
                    }
                    warning |= t.galley.text().contains("previous segment");
                }
            }
            (button.unwrap(), warning, recorder.aac_preroll)
        };
        let (pos, warning, checked) = frame(true, None);
        assert!(!warning && !checked);
        assert_eq!(frame(true, Some(pos)), (pos, true, true));
        frame(false, None);
        assert_eq!(frame(false, Some(pos)), (pos, true, true));
        frame(true, None);
        assert_eq!(frame(true, Some(pos)), (pos, false, false));
    }
}
