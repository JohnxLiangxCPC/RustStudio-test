//! A steady-period request can preserve an already short shared period.
use super::{short_packets, unmatched_waiting_frames};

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
        (Some(a), Some(b)) => format!("System audio stayed at {a} frames and the microphone at {b}"),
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
