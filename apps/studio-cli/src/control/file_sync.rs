//! Linux marks drain after the last worker frame, including an accepted prefix.
use super::{Control, RecordingEncoder};
use studio_core::recording::{FileSyncTiming, RecordingProgress, SyncAtTimeout};

impl Control {
    fn sync_progress(&self) -> Option<&RecordingProgress> {
        if !matches!(
            self.encoder()?,
            RecordingEncoder::OpenH264 { .. } | RecordingEncoder::LinuxHardware { .. }
        ) {
            return None;
        }
        self.0.publication.get()
    }

    /// Read after joining the encoder. Overlap alone does not establish causality.
    pub fn sync_at_queue_timeout(&self) -> Option<SyncAtTimeout> {
        self.sync_progress()?.sync_at_queue_timeout()
    }

    /// Finalized MP4 files only. Segment numbers are local to this attempt.
    pub fn file_sync_report(&self) -> Option<String> {
        let progress = self.sync_progress()?;
        let mut text = report(progress.file_sync_timings())?;
        if let Some(sync) = progress.sync_at_queue_timeout() {
            use std::fmt::Write;
            write!(
                text,
                "\nMP4 sync at queue timeout: segment {}, {:.3} ms elapsed of {:.3} ms, {:.3} ms of retry overlapped",
                sync.segment, sync.elapsed.as_secs_f64() * 1000.0, sync.total.as_secs_f64() * 1000.0,
                sync.retry_overlap.as_secs_f64() * 1000.0,
            ).unwrap();
        }
        Some(text)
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
        if let Some(probe) = timing.probe {
            let ns = |value: Option<std::time::Duration>| {
                value.map_or_else(|| "unavailable".into(), |d| format!("{} ns", d.as_nanos()))
            };
            write!(
                lines,
                "\nMP4 sync thread {name}: segment {}, sync {} ns, window {} ns, CPU {}, runnable wait {}",
                timing.segment, timing.peak.as_nanos(), probe.window.as_nanos(),
                ns(probe.delta.cpu), ns(probe.delta.runnable_wait),
            ).unwrap();
        }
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
        probe: None,
    };
    let sampled = FileSyncTiming {
        probe: Some(studio_core::recording::FileSyncProbe {
            window: Duration::from_nanos(73),
            delta: studio_core::recording::ThreadCounters {
                cpu: Some(Duration::ZERO),
                runnable_wait: None,
            },
        }),
        ..timing
    };
    assert!(report([Some(sampled), None]).unwrap().ends_with(
        "\nMP4 sync thread encoding: segment 1, sync 0 ns, window 73 ns, CPU 0 ns, runnable wait unavailable"
    ));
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
        probe: None,
    };
    assert_eq!(
        report([Some(timing), Some(last)]).unwrap(),
        "MP4 sync during encoding: segments 1, total 0.000 ms, peak 0.000 ms on segment 1\nMP4 sync during drain: segments 2, total 207.420 ms, peak 206.608 ms on segment 2"
    );
}
