//! Finalized mixer observations only. A recording may submit or publish less.
use super::Control;
use std::fmt::Write;
use studio_core::audio::{FRAMES, InterruptionStats};

impl Control {
    /// After joining the recording worker, describe all interruptions before
    /// gain or mute, including single-source gaps and any unpublished tail.
    pub fn mix_interruption_report(&self) -> Option<String> {
        if self.frames() == 0 || self.waiting() {
            return None;
        }
        let (stats, longest) = {
            let lock = self.0.diagnostics.lock().ok()?;
            let finished = lock.as_ref()?;
            (finished.interruptions, finished.longest_wait.clone())
        };
        let [a, b] = self.missing_audio_frames();
        let both = self.both_missing_frames();
        if both > a.min(b) {
            return None;
        }
        let lost = (a - both).checked_add(b)?;
        let mixed = self
            .0
            .mixed_frames
            .load(std::sync::atomic::Ordering::Relaxed);
        let mut report = describe(stats, lost, mixed)?;
        if let Some(wait) = longest
            && wait.span.end.checked_add(FRAMES as u64)? <= mixed
        {
            let first = wait.span.end;
            let zeros = wait.leading_zeros;
            write!(report, "\n{}", location(wait)).ok()?;
            if let Some(counts) = zeros {
                let saved = self
                    .published_mix_range()
                    .filter(|range| !range.is_empty() && range.end <= mixed);
                append_return_silence(&mut report, first, counts, saved);
            }
            self.append_stable_return(&mut report, first, mixed);
        }
        Some(report)
    }
}

/// Only the common prefix is silent on both channels. A full window
/// establishes a lower bound, not the time when the signal resumed.
fn append_return_silence(
    report: &mut String,
    first: u64,
    zeros: [[u16; 2]; 2],
    saved: Option<std::ops::Range<u64>>,
) {
    for (name, [left, right]) in ["System audio", "Microphone"].into_iter().zip(zeros) {
        let frames = u64::from(left.min(right));
        if frames == 0 || usize::from(left.max(right)) > FRAMES {
            continue;
        }
        let end = first + frames;
        write!(
            report,
            "\n{name} received silence before gain  ·  Both channels zero at mix frames {first}..{end} (end excluded, first 10 ms of stable return)"
        )
        .unwrap();
        if let Some(range) = &saved {
            let within = end.min(range.end).saturating_sub(first.max(range.start));
            write!(
                report,
                "  ·  {within} frames in published video, {} outside",
                frames - within
            )
            .unwrap();
        }
    }
}

pub(crate) fn location(wait: studio_core::audio::RecoveredWait) -> String {
    let span = wait.span;
    let brief = wait.brief_frames;
    let [system, mic, both] = wait.missing;
    let missing = span.end - span.start - brief;
    let mut report = format!(
        "Longest recovered wait in full mix at 48 kHz: start frame {}, stable from frame {}, {missing} missing, {brief} briefly complete\nRecovered wait loss at 48 kHz: {system} system only, {mic} microphone only, {both} both missing",
        span.start, span.end
    );
    let [system, mic] = wait.input_returns.map(|frame| {
        frame.map_or_else(|| "uninterrupted".to_owned(), |frame| frame.to_string())
    });
    write!(
        report,
        "\nContinuous coverage after last miss in this wait (48 kHz mix frame): system {system}, microphone {mic}"
    )
    .unwrap();
    if let Some([[sl, sr], [ml, mr]]) = wait.leading_zeros {
        write!(
            report,
            "\nStable return leading zeros before gain (first 480 frames): system left {sl}, right {sr}, microphone left {ml}, right {mr}"
        )
        .unwrap();
    }
    report
}

fn describe(stats: InterruptionStats, lost: u64, mixed: u64) -> Option<String> {
    let InterruptionStats {
        episodes,
        confirmed,
        total_wait_frames: total,
        max_wait_frames: peak,
        brief_return_frames: brief,
    } = stats;
    let pending = episodes.checked_sub(confirmed)?;
    // Every confirmation requires its own complete window. Waiting includes
    // any shorter returns, so it can be longer than the missing-frame count.
    let confirmed_loss = total.checked_sub(brief)?;
    let unresolved_loss = lost.checked_sub(confirmed_loss)?;
    let windows = confirmed.checked_mul(FRAMES as u64)?;
    if episodes == 0
        || episodes > lost
        || (confirmed == 0) != (peak == 0)
        || peak.checked_add(confirmed.saturating_sub(1))? > total
        || total > peak.saturating_mul(confirmed)
        || confirmed_loss < confirmed
        // Between consecutive misses there can be at most 479 good frames.
        || brief > (confirmed_loss - confirmed).saturating_mul(FRAMES as u64 - 1)
        || unresolved_loss < pending
        || (pending == 0 && unresolved_loss != 0)
        || lost.checked_add(brief)?.checked_add(windows)? > mixed
    {
        return None;
    }
    let mut line = format!(
        "Full mix interruptions (may include unsaved audio)  ·  {episodes} started, {confirmed} recovered for at least 10 ms, {pending} unconfirmed"
    );
    if pending > 0 {
        write!(
            line,
            "  ·  Missing frames at 48 kHz: {confirmed_loss} in recovered interruptions, {unresolved_loss} in unconfirmed interruptions"
        )
        .ok()?;
    }
    if confirmed > 0 {
        write!(
            line,
            "  ·  Wait to first stable input at 48 kHz: {total} frames total, {peak} longest"
        )
        .ok()?;
        if brief > 0 {
            write!(line, "  ·  {brief} frames of shorter returns included").ok()?;
        }
    }
    Some(line)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn report_the_last_return_of_each_affected_input() {
        for (input_returns, expected) in [
            ([Some(736), Some(480)], "system 736, microphone 480"),
            ([None, Some(736)], "system uninterrupted, microphone 736"),
            ([Some(736), None], "system 736, microphone uninterrupted"),
        ] {
            let wait = studio_core::audio::RecoveredWait {
                span: 352..736,
                brief_frames: 128,
                missing: match input_returns {
                    [None, _] => [0, 256, 0],
                    [_, None] => [256, 0, 0],
                    _ => [128, 0, 128],
                },
                input_returns,
                leading_zeros: None,
            };
            let report = location(wait);
            assert!(report.lines().last().unwrap().ends_with(expected));
        }
    }

    #[test]
    fn received_silence_starts_after_shared_loss_and_crosses_the_read_boundary() {
        use studio_core::audio::{SharedGaps, TimelineBuffer};

        let mut inputs = [TimelineBuffer::default(), TimelineBuffer::default()];
        let mut gaps = SharedGaps::default();
        let origin = 90_000;
        for input in &mut inputs {
            input.push(origin, &[[0.1; 2]; 176]);
        }
        inputs[0].push(origin + 432, &[[0.0, -0.0]; 128]);
        inputs[0].push(origin + 560, &[[0.0, 0.2]; 400]);
        inputs[1].push(origin + 432, &[[0.3; 2]; 528]);
        for first in [origin, origin + 480] {
            let mut pcm = [[[0.; 2]; FRAMES]; 2];
            let a = inputs[0].read_coverage(first, &mut pcm[0]);
            let b = inputs[1].read_coverage(first, &mut pcm[1]);
            gaps.observe_with_pcm(&a, &b, &pcm).unwrap();
        }
        let wait = gaps.longest_confirmed_wait_detail().unwrap();
        assert_eq!(wait.span, 176..432);
        assert_eq!(wait.missing, [0, 0, 256]);
        let zeros = wait.leading_zeros.unwrap();
        assert_eq!(zeros, [[480, 128], [0, 0]]);
        for (range, inside) in [
            (440..540, 100),
            (0..432, 0),
            (560..960, 0),
            (0..960, 128),
            (480..960, 80),
        ] {
            let mut text = String::new();
            append_return_silence(&mut text, wait.span.end, zeros, Some(range));
            assert!(text.contains("System audio received silence before gain"));
            assert!(text.contains("mix frames 432..560"));
            assert!(!text.contains("Microphone"));
            assert!(text.ends_with(&format!(
                "{inside} frames in published video, {} outside",
                128 - inside
            )));
        }
    }

    #[test]
    fn return_silence_skips_one_sided_and_unknown_publication_counts() {
        let mut text = String::new();
        append_return_silence(&mut text, 90, [[480, 0], [480, 480]], None);
        assert!(!text.contains("System audio"));
        assert!(text.contains("Microphone received silence before gain"));
        assert!(text.contains("mix frames 90..570"));
        assert!(!text.contains("published"));
        text.clear();
        append_return_silence(&mut text, 90, [[0, 0], [1, 481]], None);
        assert!(text.is_empty());
    }

    #[test]
    fn brief_returns_survive_an_unconfirmed_tail() {
        let mut stats = InterruptionStats {
            episodes: 2,
            confirmed: 2,
            total_wait_frames: 482,
            max_wait_frames: 481,
            brief_return_frames: 479,
        };
        let line = describe(stats, 3, 1442).unwrap();
        assert!(line.contains("2 recovered for at least 10 ms, 0 unconfirmed"));
        assert!(line.contains("482 frames total, 481 longest"));
        assert!(line.ends_with("479 frames of shorter returns included"));
        stats.episodes += 1;
        let line = describe(stats, 4, 1443).unwrap();
        assert!(line.contains("1 unconfirmed"));
        assert!(line.contains("3 in recovered interruptions, 1 in unconfirmed interruptions"));
        assert!(line.ends_with("479 frames of shorter returns included"));
        assert!(describe(stats, 3, 1443).is_none());
        assert!(describe(stats, 5, 1443).is_none());
        stats.brief_return_frames = 481;
        assert!(describe(stats, 4, 1600).is_none());
    }

    #[test]
    fn partition_missing_positions_across_abandoned_and_open_interruptions() {
        let mut stats = InterruptionStats {
            episodes: 3,
            confirmed: 1,
            total_wait_frames: 481,
            max_wait_frames: 481,
            brief_return_frames: 479,
        };
        let line = describe(stats, 122, 1400).unwrap();
        assert!(line.contains("2 unconfirmed"));
        assert!(line.contains("2 in recovered interruptions, 120 in unconfirmed interruptions"));
        // Two missing frames cannot enclose a complete confirmation window.
        stats.total_wait_frames += 1;
        stats.max_wait_frames += 1;
        stats.brief_return_frames += 1;
        assert!(describe(stats, 122, 1400).is_none());
        stats.episodes = 1;
        stats.brief_return_frames = 479;
        assert!(
            !describe(stats, 3, 1400)
                .unwrap()
                .contains("Missing frames at")
        );
    }

    #[test]
    fn omit_clean_and_inconsistent_snapshots_and_unknown_waits() {
        let mut stats = InterruptionStats::default();
        assert!(describe(stats, 0, 480).is_none());
        stats.episodes = 1;
        let line = describe(stats, 1, 480).unwrap();
        assert!(line.contains("1 unconfirmed"));
        assert!(line.ends_with("0 in recovered interruptions, 1 in unconfirmed interruptions"));
        assert!(!line.contains("longest"));
        stats.confirmed = 1;
        stats.total_wait_frames = 1;
        stats.max_wait_frames = 1;
        assert!(describe(stats, 1, 480).is_none());
        assert!(describe(stats, 2, 960).is_none());
        assert!(describe(stats, 1, 481).is_some());
        stats.confirmed = 2;
        assert!(describe(stats, 1, 960).is_none());
        stats.episodes = 2;
        stats.total_wait_frames = u64::MAX;
        stats.max_wait_frames = u64::MAX;
        assert!(describe(stats, 2, u64::MAX).is_none());
    }
}
