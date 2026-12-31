//! Linux marks drain after the last worker frame, including an accepted prefix.
use super::{Control, RecordingEncoder};
use studio_core::recording::FileSyncTiming;

impl Control {
    /// Finalized MP4 files only. Segment numbers are local to this attempt.
    pub fn file_sync_report(&self) -> Option<String> {
        if !matches!(
            self.encoder()?,
            RecordingEncoder::OpenH264 { .. } | RecordingEncoder::LinuxHardware { .. }
        ) {
            return None;
        }
        report(self.0.publication.get()?.file_sync_timings())
    }
}

fn report(phases: [Option<FileSyncTiming>; 2]) -> Option<String> {
    let mut lines = String::new();
    for (name, timing) in ["encoding", "drain"].into_iter().zip(phases) {
        let Some(timing) = timing else { continue };
        if !lines.is_empty() {
            lines.push('\n');
        }
        use std::fmt::Write;
        write!(
            lines,
            "MP4 sync during {name}: segments {}, total {:.3} ms, peak {:.3} ms on segment {}",
            timing.count,
            timing.total.as_secs_f64() * 1000.0,
            timing.peak.as_secs_f64() * 1000.0,
            timing.segment
        )
        .unwrap();
    }
    (!lines.is_empty()).then_some(lines)
}

#[test]
fn only_completed_syncs_are_reported_in_their_own_phase() {
    use std::time::Duration;
    let timing = FileSyncTiming {
        count: 1,
        total: Duration::ZERO,
        peak: Duration::ZERO,
        segment: 1,
    };
    assert_eq!(report([None, None]), None);
    assert_eq!(
        report([None, Some(timing)]).unwrap(),
        "MP4 sync during drain: segments 1, total 0.000 ms, peak 0.000 ms on segment 1"
    );
    let last = FileSyncTiming {
        count: 2,
        total: Duration::from_micros(207_420),
        peak: Duration::from_micros(206_608),
        segment: 2,
    };
    assert_eq!(
        report([Some(timing), Some(last)]).unwrap(),
        "MP4 sync during encoding: segments 1, total 0.000 ms, peak 0.000 ms on segment 1\nMP4 sync during drain: segments 2, total 207.420 ms, peak 206.608 ms on segment 2"
    );
}
