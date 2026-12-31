//! Show the duration of input unavailable at its mix deadline. The 200 ms
//! matching window measures positions behind the cursor, not wall time.
use std::fmt::Write;
use studio_recorder::InputDiagnostics;

fn ms(frames: u64) -> String {
    let hundredths = (u128::from(frames) * 100 + 24) / 48;
    format!("{}.{:02} ms", hundredths / 100, hundredths % 100)
}

pub(super) fn summary(missing: [u64; 2], inputs: &[InputDiagnostics; 2]) -> Option<String> {
    let mut text = String::new();
    let mut unmatched = false;
    for (i, name) in ["System audio", "Microphone"].into_iter().enumerate() {
        let waiting = inputs[i].gaps.underrun;
        if waiting == 0 {
            continue;
        }
        let Some(unknown) = super::unmatched_waiting_frames(missing[i], &inputs[i]) else {
            continue;
        };
        if text.is_empty() {
            text.push_str("Waiting for input across the whole mix, including any unsaved audio");
        }
        write!(text, "\n{name}  ·  {} total", ms(waiting)).unwrap();
        if unknown < waiting {
            write!(
                text,
                "  ·  {} arrived too late to use",
                ms(waiting - unknown)
            )
            .unwrap();
        }
        if unknown > 0 {
            unmatched = true;
            write!(text, "  ·  {} unmatched", ms(unknown)).unwrap();
        }
    }
    if unmatched {
        text.push_str("\nTracking covers 200 ms behind the mix cursor. Unmatched audio may have arrived later or never arrived.");
    }
    (!text.is_empty()).then_some(text)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn separates_waiting_from_buffer_gaps_and_expired_audio() {
        let mut inputs = [InputDiagnostics::default(); 2];
        inputs[0].gaps.holes = 10;
        inputs[1].gaps.expired = 40;
        inputs[1].gaps.underrun = 9806;
        inputs[1].late.within_10ms = 480;
        inputs[1].late.through_50ms = 1920;
        inputs[1].late.through_200ms = 7200;
        let text = summary([10, 9846], &inputs).unwrap();
        assert!(text.contains("including any unsaved audio"));
        assert!(text.contains("Microphone  ·  204.29 ms total  ·  200.00 ms arrived too late to use  ·  4.29 ms unmatched"));
        assert!(text.contains("200 ms behind the mix cursor"));
        assert!(!text.contains("System audio"));
    }

    #[test]
    fn keeps_both_inputs_separate_even_when_they_overlap() {
        let mut inputs = [InputDiagnostics::default(); 2];
        inputs[0].gaps.underrun = 1;
        inputs[0].late.within_10ms = 1;
        inputs[1].gaps.underrun = 480;
        let text = summary([1, 480], &inputs).unwrap();
        assert!(
            text.contains("System audio  ·  0.02 ms total  ·  0.02 ms arrived too late to use\n")
        );
        assert!(text.contains("Microphone  ·  10.00 ms total  ·  10.00 ms unmatched\n"));
        assert_eq!(text.matches("Tracking covers").count(), 1);
        inputs[1].late.through_50ms = 480;
        let text = summary([1, 480], &inputs).unwrap();
        assert!(!text.contains("unmatched"));
        assert!(!text.contains("Tracking covers"));
    }

    #[test]
    fn invalid_counts_never_hide_a_valid_peer_or_create_a_clean_report() {
        let mut inputs = [InputDiagnostics::default(); 2];
        assert!(summary([0, 0], &inputs).is_none());
        inputs[0].gaps.underrun = 5;
        inputs[0].late.through_50ms = u64::MAX;
        inputs[1].gaps.underrun = 12;
        assert!(summary([5, 10], &inputs).is_none());
        let text = summary([5, 12], &inputs).unwrap();
        assert!(!text.contains("System audio"));
        assert!(text.contains("0.25 ms unmatched"));
        inputs[1].gaps.expired = u64::MAX;
        assert!(summary([5, 11], &inputs).is_none());
    }
}
