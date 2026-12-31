//! Opt-in timing for comparison with the private PipeWire graph. Keep these
//! coordinates out of the normal encoder report, clipboard and failed takes.
use std::{fmt, time::Duration};
use studio_core::recording::{RecordingProgress, SegmentTiming};
use studio_platform::linux_codecs::VideoTime;

const LIMIT: usize = 64;

pub(super) fn now() -> u64 {
    studio_platform::linux::audio::GraphTime::monotonic_ns()
}

struct Interval {
    frame: u32,
    before: u64,
    after: u64,
    work: Duration,
    avc: Option<VideoTime>,
}

// A rotation can finish inside a frame that meets its deadline. Retain
// its enclosing clock reads even when the slow frame trace is full.
struct Rotation {
    frame: u32,
    before: u64,
    after: u64,
    timing: SegmentTiming,
    queued: Duration,
    stages: [Duration; 3],
    next_queue: Option<Duration>,
}

pub(super) struct SlowFrames {
    completed: u32,
    rotation: Option<Rotation>,
    intervals: Vec<Interval>,
    omitted: u32,
}

impl SlowFrames {
    pub fn new() -> Self {
        Self {
            completed: 0,
            rotation: None,
            intervals: Vec::with_capacity(LIMIT),
            omitted: 0,
        }
    }

    // Only this worker writes MP4s. Read the peak once per cut, before
    // finish() can replace it with the last file.
    pub fn check_rotation(
        &mut self,
        progress: &RecordingProgress,
        frame: u32,
        before: u64,
        after: u64,
        queued: Duration,
        encoder: &super::Timing,
    ) {
        if let Some(peak) = &mut self.rotation
            && frame == peak.frame + 1
        {
            peak.next_queue = Some(queued);
        }
        let completed = progress.completed_segments();
        if completed > self.completed {
            self.completed = completed;
            if let Some(peak) = progress.slowest_finalization() {
                self.rotation(Rotation {
                    frame,
                    before,
                    after,
                    timing: peak,
                    queued,
                    stages: encoder.latest_stages(frame),
                    next_queue: None,
                });
            }
        }
    }

    fn rotation(&mut self, row: Rotation) {
        if self
            .rotation
            .as_ref()
            .is_none_or(|peak| row.timing.total() > peak.timing.total())
        {
            self.rotation = Some(row);
        }
    }

    // The two clock reads enclose the measured stages. Preserve both bounds
    // so a descheduled worker cannot inflate the measured work duration.
    pub fn record(
        &mut self,
        frame: u32,
        before: u64,
        after: u64,
        work: Duration,
        avc: Option<VideoTime>,
    ) {
        if self.intervals.len() == LIMIT {
            self.omitted += 1;
        } else {
            self.intervals.push(Interval {
                frame,
                before,
                after,
                work,
                avc,
            });
        }
    }
}

pub(super) fn write_video_time(f: &mut impl fmt::Write, avc: Option<VideoTime>) -> fmt::Result {
    if let Some(time) = avc {
        write!(
            f,
            ", OpenH264 {} ns, thread CPU {} ns, runnable wait ",
            time.elapsed.as_nanos(),
            time.thread_cpu.as_nanos()
        )?;
        if let Some(wait) = time.runqueue_wait {
            write!(f, "{} ns", wait.as_nanos())?;
        } else {
            f.write_str("unavailable")?;
        }
    } else {
        f.write_str(", video probe unavailable")?;
    }
    Ok(())
}

impl fmt::Display for SlowFrames {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(
            f,
            "Encoder slow trace: {} intervals, {} omitted",
            self.intervals.len(),
            self.omitted
        )?;
        for row in &self.intervals {
            write!(
                f,
                "\nEncoder slow frame: {} from {} to {} ns, work {} ns",
                row.frame,
                row.before,
                row.after,
                row.work.as_nanos()
            )?;
            write_video_time(f, row.avc)?;
        }
        if let Some(row) = &self.rotation {
            let timing = row.timing;
            write!(
                f,
                "\nMP4 rotation peak: segment {} on frame {} from {} to {} ns, trailer {} ns, sync {} ns, publication {} ns",
                timing.segment,
                row.frame,
                row.before,
                row.after,
                timing.trailer.as_nanos(),
                timing.sync.as_nanos(),
                timing.publication.as_nanos()
            )?;
            let [video, audio, output] = row.stages.map(|d| d.as_nanos());
            write!(
                f,
                "\nMP4 cut frame {}: queue {} ns, video {video} ns, audio {audio} ns, output {output} ns, next queue ",
                row.frame,
                row.queued.as_nanos()
            )?;
            match row.next_queue {
                Some(wait) => write!(f, "{} ns", wait.as_nanos())?,
                None => f.write_str("unavailable")?,
            }
        }
        Ok(())
    }
}

#[test]
fn rotation_keeps_the_first_peak_even_without_a_slow_frame() {
    let mut trace = SlowFrames::new();
    for (segment, sync) in [(1, 500), (2, 700), (3, 700)] {
        let before = u64::from(segment) * 1_000_000_000;
        trace.rotation(Rotation {
            frame: segment * 30,
            before,
            after: before + 2000,
            queued: Duration::from_nanos(u64::from(segment)),
            stages: [300, 400, 1100].map(Duration::from_nanos),
            next_queue: None,
            timing: SegmentTiming {
                segment,
                trailer: Duration::from_nanos(100),
                sync: Duration::from_nanos(sync),
                publication: Duration::from_nanos(200),
            },
        });
    }
    assert_eq!(
        trace.to_string(),
        "Encoder slow trace: 0 intervals, 0 omitted\nMP4 rotation peak: segment 2 on frame 60 from 2000000000 to 2000002000 ns, trailer 100 ns, sync 700 ns, publication 200 ns\nMP4 cut frame 60: queue 2 ns, video 300 ns, audio 400 ns, output 1100 ns, next queue unavailable"
    );
}

#[test]
fn rotation_stages_follow_the_current_frame_after_window_wrap() {
    use super::timing::{Stages, Timing};
    use studio_media::codec::RecordingMode;
    let mut timing = Timing::new(None, RecordingMode::ALL[0]);
    for frame in 0..61 {
        let index = u64::from(frame);
        let parts = [index + 1, index + 2, index + 3].map(Duration::from_micros);
        let [video, audio, output] = parts;
        timing.observe(
            Duration::from_millis(8),
            Stages {
                video,
                audio,
                output,
                ..Default::default()
            },
        );
        assert_eq!(timing.latest_stages(frame), parts);
    }
}

#[test]
fn trace_retains_the_first_slow_frames_without_queue_or_preview_time() {
    use super::timing::{Stages, Timing};
    use studio_media::codec::RecordingMode;
    for mode in RecordingMode::ALL {
        let mut timing = Timing::new(None, mode);
        let mut trace = SlowFrames::new();
        let budget = Duration::from_nanos(1_000_000_000 / u64::from(mode.fps()));
        let start = now();
        assert!(now() >= start);
        let mut measure = |video| {
            timing.observe(
                Duration::from_secs(1),
                Stages {
                    video,
                    ..Default::default()
                },
            )
        };
        assert_eq!(measure(budget), None);
        assert_eq!(
            trace.to_string(),
            "Encoder slow trace: 0 intervals, 0 omitted"
        );
        for frame in 1..=67 {
            let elapsed = budget + Duration::from_nanos(1);
            let work = measure(elapsed).unwrap();
            assert_eq!(work, elapsed);
            let before = start + u64::from(frame) * 100_000_000;
            trace.record(frame, before, before + 40_000_000, work, None);
        }
        let rows = trace.to_string();
        assert_eq!(rows.lines().count(), 65);
        assert!(rows.starts_with(
            "Encoder slow trace: 64 intervals, 3 omitted\nEncoder slow frame: 1 from "
        ));
        assert!(
            rows.lines()
                .last()
                .unwrap()
                .starts_with("Encoder slow frame: 64 from ")
        );
        assert!(!timing.to_string().contains("Encoder slow"));
    }
}

#[test]
fn slow_frames_distinguish_zero_wait_from_missing_counters_and_missing_probes() {
    let mut trace = SlowFrames::new();
    let probe = VideoTime {
        elapsed: Duration::from_millis(39),
        thread_cpu: Duration::from_millis(31),
        runqueue_wait: None,
    };
    for (frame, avc) in [
        (
            3,
            Some(VideoTime {
                runqueue_wait: Some(Duration::ZERO),
                ..probe
            }),
        ),
        (5, Some(probe)),
        (8, None),
    ] {
        let start = u64::from(frame) * 100_000_000;
        trace.record(
            frame,
            start,
            start + 41_000_000,
            Duration::from_millis(40),
            avc,
        );
    }
    let report = trace.to_string();
    let rows = report.lines().skip(1).collect::<Vec<_>>();
    assert!(rows[0].ends_with("OpenH264 39000000 ns, thread CPU 31000000 ns, runnable wait 0 ns"));
    assert!(
        rows[1]
            .ends_with("OpenH264 39000000 ns, thread CPU 31000000 ns, runnable wait unavailable")
    );
    assert!(rows[2].ends_with("work 40000000 ns, video probe unavailable"));
}
