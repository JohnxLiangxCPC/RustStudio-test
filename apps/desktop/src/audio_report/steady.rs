//! A steady-period request can preserve an already short shared period.
use super::{short_packets, unmatched_waiting_frames};

/// Only describe affected inputs. A later return to a short size does
/// not establish that it was in use when the mix lost samples.
pub(crate) fn preview_history(
    lengths: [Option<studio_recorder::InputPacketLength>; 2],
    missing: [u64; 2],
    through: u64,
) -> String {
    use std::fmt::Write;
    let mut text = String::new();
    let mut changed = false;
    for (i, name) in ["System audio", "Microphone"].into_iter().enumerate() {
        let Some(size) = lengths[i].filter(|v| v.latest > 0) else {
            continue;
        };
        if !(1..=through).contains(&missing[i]) {
            continue;
        }
        let status = if size.fixed {
            "Fixed packet size so far"
        } else {
            changed = true;
            "Packet size changed, latest"
        };
        writeln!(text, "{name}  ·  {status} {} frames", size.latest).unwrap();
    }
    text.pop();
    if changed {
        text.push_str("\nThe latest packet size may differ from the size at the gap.");
    }
    text
}

pub(crate) fn preview_tip(
    ui: &mut crate::Ui,
    action: Option<crate::RecordingAction>,
    through: u64,
    missing: [u64; 2],
    fixed: [Option<u64>; 2],
    request: studio_platform::linux::audio::AudioLatency,
) {
    if action != Some(crate::RecordingAction::Start) || through < 48_000 {
        return;
    }
    let affected = |i: usize| {
        fixed[i].filter(|n| (1..=through).contains(&missing[i]) && (1..request as u64).contains(n))
    };
    let observed = match (affected(0), affected(1)) {
        (Some(a), Some(b)) if a == b => format!("Both inputs received {a} frames per packet"),
        (Some(a), Some(b)) => {
            format!("Both inputs had short packets ({a} frames for system audio, {b} for mic)")
        }
        (Some(a), None) => format!("System audio received {a} frames per packet"),
        (None, Some(b)) => format!("The microphone received {b} frames per packet"),
        _ => return,
    };
    let text = format!(
        "{observed}, with {} frames requested. Preview had gaps. Try a larger player buffer and preview again.",
        request as u32
    );
    let label = crate::RichText::new(text).size(12.0).color(crate::AMBER);
    ui.add(eframe::egui::Label::new(label).wrap());
}

pub(crate) fn short_period(take: &crate::Recorder) -> Option<String> {
    if !take.saved_period_request {
        return None;
    }
    let published = take.published_input_holes?;
    let inputs = take.saved_inputs.as_ref()?;
    let affected = |i: usize| {
        let input = &inputs[i];
        if published[i] == 0 || published[i] > input.gaps.holes {
            return None;
        }
        unmatched_waiting_frames(take.missing[i], input)?;
        let packets = short_packets(input, take.take_latency)?;
        let graph = input.timing?.graph?;
        let size = packets.maximum;
        (packets.minimum == size
            && graph.packet_endpoints == Some([size; 2])
            && graph.pause_marked == 0
            && graph.empty_marked == 0
            && graph.unmarked == input.timing?.gaps)
            .then_some(size)
    };
    let description = match (affected(0), affected(1)) {
        (Some(a), Some(b)) if a == b => format!("Both inputs stayed at {a} frames"),
        (Some(a), Some(b)) => {
            format!("System audio stayed at {a} frames and the microphone at {b}")
        }
        (Some(a), None) => format!("System audio stayed at {a} frames"),
        (None, Some(b)) => format!("The microphone stayed at {b} frames"),
        _ => return None,
    };
    Some(format!(
        "Last save had gaps. {description} per packet with {} requested. A steady period can stay short. Try a larger player buffer before preview.",
        take.take_latency as u32
    ))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Desktop, draw, egui};
    use studio_platform::linux::audio::AudioLatency::Frames960;
    use studio_recorder::{GraphGaps, InputDiagnostics, InputPacketSizes, InputTiming};

    fn input(size: u64) -> InputDiagnostics {
        let mut input = InputDiagnostics::default();
        input.gaps.holes = 128;
        input.timing = Some(InputTiming {
            gaps: 1,
            widest_frames: 128,
            graph: Some(GraphGaps {
                unmarked: 1,
                packet_endpoints: Some([size; 2]),
                ..Default::default()
            }),
            packet_sizes: Some(InputPacketSizes {
                packets: 4,
                minimum: size,
                maximum: size,
                raw_frames: size * 4,
                rejected_frames: 0,
                changes: 0,
            }),
            ..Default::default()
        });
        input
    }

    #[test]
    fn preview_history_distinguishes_a_return_to_the_same_length() {
        let size = |latest, fixed| Some(studio_recorder::InputPacketLength { latest, fixed });
        let lengths = [size(128, false), size(128, true)];
        let system = "System audio  ·  Packet size changed, latest 128 frames";
        let mic = "Microphone  ·  Fixed packet size so far 128 frames";
        let note = "The latest packet size may differ from the size at the gap.";
        assert_eq!(
            preview_history(lengths, [1, 0], 480),
            format!("{system}\n{note}")
        );
        assert_eq!(preview_history(lengths, [481, 1], 480), mic);
        assert_eq!(
            preview_history(lengths, [1, 480], 480),
            format!("{system}\n{mic}\n{note}")
        );
        assert!(preview_history(lengths, [1, 1], 0).is_empty());
        assert!(preview_history([None, size(0, true)], [1, 1], 480).is_empty());
    }

    #[test]
    fn preview_tip_needs_gaps_and_a_fixed_short_size_on_the_same_input() {
        use crate::RecordingAction::{Start, Stop};
        let ctx = egui::Context::default();
        let tip = |action, through, missing, fixed| {
            let mut frame = ctx.run_ui(Default::default(), |ui| {
                ui.set_width(190.0);
                preview_tip(ui, action, through, missing, fixed, Frames960);
            });
            frame.textures_delta.clear();
            frame.shapes.into_iter().find_map(|item| match item.shape {
                egui::Shape::Text(label) => {
                    assert!(label.galley.rows.len() > 1);
                    assert!(label.galley.size().x <= 191.0);
                    Some(label.galley.text().to_owned())
                }
                _ => None,
            })
        };
        let packets = [Some(128), Some(256)];
        for action in [None, Some(Stop)] {
            assert!(tip(action, 48_000, [0, 128], packets).is_none());
        }
        let start = Some(Start);
        for mic in [None, Some(0), Some(960), Some(1024)] {
            assert!(tip(start, 48_000, [0, 128], [Some(128), mic]).is_none());
        }
        let message = tip(start, 48_000, [0, 128], packets).unwrap();
        assert!(message.starts_with("The microphone received 256 frames per packet"));
        assert!(!message.contains("128"));
        assert!(message.contains("960 frames requested"));
        let both = tip(start, 48_000, [256, 128], packets).unwrap();
        assert!(both.starts_with("Both inputs"));
        assert!(both.contains("128 frames for system audio, 256 for mic"));
        let same = tip(start, 48_000, [1, 128], [Some(128); 2]).unwrap();
        assert!(same.starts_with("Both inputs received 128 frames per packet"));
        assert_eq!(same.matches("128").count(), 1);
        let system = tip(start, 48_000, [256, 0], packets).unwrap();
        assert!(system.starts_with("System audio received 128 frames per packet"));
        assert!(!system.contains("256"));
        assert_eq!(
            tip(start, 48_000, [256, 128], [Some(128), None]),
            Some(system)
        );
        assert!(tip(start, 47_999, [256, 0], packets).is_none());
        assert!(tip(start, 48_000, [0, 0], packets).is_none());
        assert!(tip(start, 48_000, [48_001, 0], packets).is_none());
    }

    #[test]
    fn saved_lock_and_packet_evidence_stay_with_the_affected_input() {
        let mut app = Desktop::new(false);
        let take = &mut app.recorder;
        take.take_latency = Frames960;
        take.saved_inputs = Some([input(128), input(256)]);
        take.missing = [128; 2];
        take.published_input_holes = Some([128; 2]);
        assert!(short_period(take).is_none());
        take.saved_period_request = true;
        let tip = short_period(take).unwrap();
        assert!(tip.contains("128 frames and the microphone at 256"));
        take.saved_inputs = Some([input(128); 2]);
        assert!(short_period(take).unwrap().contains("Both inputs"));
        take.published_input_holes = Some([0, 128]);
        let tip = short_period(take).unwrap();
        assert!(tip.contains("microphone stayed at 128 frames per packet with 960 requested"));
        take.hold_period = true;
        let saved = app.audio_report();
        assert_eq!(saved.matches(&tip).count(), 1);
        let ctx = egui::Context::default();
        let visible = |app: &mut Desktop| {
            let (frame, _) = draw(&ctx, app, None, false);
            frame.shapes.iter().any(|item| {
                matches!(&item.shape, egui::Shape::Text(label) if label.galley.text() == tip)
            })
        };
        assert!(visible(&mut app));
        crate::retry::click_text(&ctx, &mut app, "Keep audio period steady");
        assert!(!app.recorder.hold_period);
        assert!(!visible(&mut app));
        assert_eq!(app.audio_report(), saved);
        app.recorder.hold_period = true;
        assert!(visible(&mut app));
        app.recorder.keep_microphone(true);
        assert!(!visible(&mut app));
        app.recorder.keep_microphone(false);
        assert!(!visible(&mut app));
        assert_eq!(app.audio_report(), saved);
    }

    #[test]
    fn exclude_unverified_variable_or_interrupted_packets() {
        let mut app = Desktop::new(false);
        let take = &mut app.recorder;
        take.take_latency = Frames960;
        take.saved_period_request = true;
        take.missing = [128; 2];
        take.published_input_holes = Some([128, 0]);
        let mut system = input(128);
        take.saved_inputs = Some([system, input(128)]);
        assert!(short_period(take).unwrap().contains("System audio"));
        for mutation in 0..7 {
            system = input(128);
            let timing = system.timing.as_mut().unwrap();
            let sizes = timing.packet_sizes.as_mut().unwrap();
            let graph = timing.graph.as_mut().unwrap();
            match mutation {
                0 => sizes.raw_frames -= 1,
                1 => graph.pause_marked = 1,
                2 => graph.empty_marked = 1,
                3 => graph.packet_endpoints = Some([128, 256]),
                4 => {
                    sizes.maximum = 256;
                    sizes.raw_frames += 128;
                    sizes.changes = 2;
                }
                5 => system.gaps.holes -= 1,
                _ => system = input(960),
            }
            take.saved_inputs = Some([system, input(128)]);
            assert!(short_period(take).is_none());
        }
    }
}
