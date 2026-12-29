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
        let stats = self.0.diagnostics.lock().ok()?.as_ref()?.interruptions;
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
        describe(stats, lost, mixed)
    }
}

fn describe(stats: InterruptionStats, lost: u64, mixed: u64) -> Option<String> {
    let InterruptionStats {
        episodes,
        confirmed,
        total_wait_frames: total,
        max_wait_frames: peak,
    } = stats;
    let pending = episodes.checked_sub(confirmed)?;
    // Every confirmation requires its own complete window. Waiting includes
    // any shorter returns, so it can be longer than the missing-frame count.
    let windows = confirmed.checked_mul(FRAMES as u64)?;
    if episodes == 0
        || episodes > lost
        || (confirmed == 0) != (peak == 0)
        || peak.checked_add(confirmed.saturating_sub(1))? > total
        || total > peak.saturating_mul(confirmed)
        || total.checked_add(pending)?.max(lost).checked_add(windows)? > mixed
        || (pending == 0 && total < lost)
    {
        return None;
    }
    let mut line = format!(
        "Full mix interruptions (may include unsaved audio)  ·  {episodes} started, {confirmed} recovered for at least 10 ms, {pending} unconfirmed"
    );
    if confirmed > 0 {
        write!(
            line,
            "  ·  Wait to first stable input at 48 kHz: {total} frames total, {peak} longest"
        )
        .ok()?;
        // With a pending episode we cannot partition the total missing
        // positions between confirmed and unconfirmed waits.
        if pending == 0 && total > lost {
            write!(
                line,
                "  ·  {} frames of shorter returns included",
                total - lost
            )
            .ok()?;
        }
    }
    Some(line)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn brief_returns_need_a_complete_partition() {
        let mut stats = InterruptionStats {
            episodes: 2,
            confirmed: 2,
            total_wait_frames: 482,
            max_wait_frames: 481,
        };
        let line = describe(stats, 3, 1442).unwrap();
        assert!(line.contains("2 recovered for at least 10 ms, 0 unconfirmed"));
        assert!(line.contains("482 frames total, 481 longest"));
        assert!(line.ends_with("479 frames of shorter returns included"));
        stats.episodes += 1;
        let line = describe(stats, 4, 1443).unwrap();
        assert!(line.contains("1 unconfirmed"));
        assert!(!line.contains("shorter returns"));
    }

    #[test]
    fn omit_clean_and_inconsistent_snapshots_and_unknown_waits() {
        let mut stats = InterruptionStats::default();
        assert!(describe(stats, 0, 480).is_none());
        stats.episodes = 1;
        let line = describe(stats, 1, 480).unwrap();
        assert!(line.ends_with("1 unconfirmed"));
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
