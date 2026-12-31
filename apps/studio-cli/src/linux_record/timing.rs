//! Fixed-size per-recording counters. Wall time includes scheduler waits.
use std::{
    fmt,
    time::{Duration, Instant},
};
use studio_media::codec::RecordingMode;
#[cfg(feature = "linux-pipewire")]
use studio_platform::linux::audio::DispatchWatch;
use studio_platform::linux_codecs::VideoTime;

#[derive(Default, Clone, Copy)]
pub(super) struct Stages {
    pub video: Duration,
    pub avc: Option<VideoTime>,
    pub audio: Duration,
    pub output: Duration,
}

impl Stages {
    fn total(self) -> Duration {
        self.video + self.audio + self.output
    }
}

// Cover the same amount of media as a full Linux encoder queue. A slow
// window measures demand, independent of queue occupancy or producer pacing.
const WINDOW: usize = 12;
#[cfg(feature = "linux-pipewire")]
const _: () = assert!(WINDOW == studio_platform::linux::video::ENCODER_QUEUE_CAPACITY);

#[derive(Default, Clone, Copy)]
struct Windows {
    recent: [[Duration; 3]; WINDOW],
    recent_avc: [Option<VideoTime>; WINDOW],
    peak_avc: Option<VideoTime>,
    sum: [Duration; 3],
    peak: [Duration; 3],
    first: u32,
    over_budget: u32,
}

impl Windows {
    fn observe(&mut self, index: u32, stages: Stages, budget: Duration) {
        let position = index as usize % WINDOW;
        let slot = &mut self.recent[position];
        self.recent_avc[position] = stages.avc;
        let current = [stages.video, stages.audio, stages.output];
        for i in 0..3 {
            self.sum[i] = self.sum[i] - slot[i] + current[i];
        }
        *slot = current;
        if index + 1 < WINDOW as u32 {
            return;
        }
        let total = self.sum.iter().sum::<Duration>();
        self.over_budget += u32::from(total > budget);
        if index + 1 == WINDOW as u32 || total > self.peak.iter().sum::<Duration>() {
            self.peak = self.sum;
            self.first = index + 1 - WINDOW as u32;
            // Keep the very same window, even if another one spent more
            // time in the codec. An incomplete probe cannot yield a total.
            self.peak_avc = self.recent_avc.iter().copied().try_fold(
                VideoTime {
                    elapsed: Duration::ZERO,
                    thread_cpu: Duration::ZERO,
                    runqueue_wait: Some(Duration::ZERO),
                },
                |sum, sample| {
                    let sample = sample?;
                    Some(VideoTime {
                        elapsed: sum.elapsed + sample.elapsed,
                        thread_cpu: sum.thread_cpu + sample.thread_cpu,
                        runqueue_wait: sum
                            .runqueue_wait
                            .zip(sample.runqueue_wait)
                            .map(|(a, b)| a + b),
                    })
                },
            );
        }
    }
}

// Quarter-millisecond bins through 100 ms, then 10 ms through one second.
// The caller counts all completed intervals including outliers above one second.
const FINE: usize = 400;
const BINS: usize = FINE + 90 + 1;

struct Latency {
    counts: [u32; BINS],
    peak: Duration,
}

impl Default for Latency {
    fn default() -> Self {
        Self {
            counts: [0; BINS],
            peak: Duration::ZERO,
        }
    }
}

impl Latency {
    fn observe(&mut self, elapsed: Duration) {
        self.peak = self.peak.max(elapsed);
        let ns = elapsed.as_nanos();
        let bin = if ns <= 100_000_000 {
            ns.div_ceil(250_000)
        } else {
            FINE as u128 + (ns - 100_000_000).div_ceil(10_000_000)
        };
        if bin < BINS as u128 {
            self.counts[bin as usize] += 1;
        }
    }

    fn p95_upper(&self, frames: u32) -> Duration {
        let mut rank = frames - frames / 20;
        for (bin, &count) in self.counts.iter().enumerate() {
            if rank <= count {
                let bound = if bin <= FINE {
                    Duration::from_micros(bin as u64 * 250)
                } else {
                    Duration::from_millis(100 + (bin - FINE) as u64 * 10)
                };
                return bound.min(self.peak);
            }
            rank -= count;
        }
        self.peak
    }
}

#[cfg(feature = "linux-pipewire")]
struct VideoPeak {
    index: u32,
    start: Instant,
    stages: Stages,
}

// Keep the actual service intervals of the first busiest window. Adjacent
// frames can be separated by waits for input, even in an over-budget window.
#[cfg(feature = "linux-pipewire")]
struct WindowTrace {
    watch: DispatchWatch,
    starts: [Option<Instant>; WINDOW],
    peak: Option<[(Instant, [Duration; 3]); WINDOW]>,
}

#[cfg(feature = "linux-pipewire")]
impl WindowTrace {
    fn bounds(&self) -> Option<(Instant, Instant)> {
        let rows = self.peak.as_ref()?;
        let (last, parts) = rows[WINDOW - 1];
        Some((rows[0].0, last + parts.iter().sum::<Duration>()))
    }

    fn record(&mut self, index: u32, start: Instant, windows: &Windows) {
        self.starts[index as usize % WINDOW] = Some(start);
        if index + 1 == windows.first + WINDOW as u32 {
            self.peak = Some(std::array::from_fn(|offset| {
                let slot = (windows.first as usize + offset) % WINDOW;
                // Tracing starts before the first frame and stays on for this take.
                (
                    self.starts[slot].expect("completed window"),
                    windows.recent[slot],
                )
            }));
        }
    }
}

#[derive(Default)]
pub(super) struct Timing {
    #[cfg(feature = "linux-pipewire")]
    window_trace: Option<Box<WindowTrace>>,
    pub(super) report_scheduler: bool,
    latency: Box<[Latency; 4]>,
    mode: RecordingMode,
    hardware: Option<studio_platform::linux_codecs::hardware::Backend>,
    frames: u32,
    total: Duration,
    queue: Duration,
    over_budget: u32,
    peak: Stages,
    peak_index: u32,
    #[cfg(feature = "linux-pipewire")]
    peak_start: Option<Instant>,
    #[cfg(feature = "linux-pipewire")]
    video_peak: Option<VideoPeak>,
    longest: Duration,
    longest_queue: Duration,
    longest_stages: [Duration; 3],
    longest_index: u32,
    over_100_ms: u32,
    windows: Windows,
}

impl Timing {
    pub const EMPTY: &'static str = "Encoder worker: no completed media intervals";

    pub fn new(
        hardware: Option<studio_platform::linux_codecs::hardware::Backend>,
        mode: RecordingMode,
    ) -> Self {
        Self {
            mode,
            hardware,
            ..Self::default()
        }
    }

    fn window_budget(&self) -> Duration {
        Duration::from_millis(WINDOW as u64 * 1000 / u64::from(self.mode.fps()))
    }

    /// Only the worker can read this slot, immediately after a successful frame.
    #[cfg(feature = "linux-pipewire")]
    pub(super) fn latest_stages(&self, frame: u32) -> [Duration; 3] {
        debug_assert_eq!(self.frames, frame + 1);
        self.windows.recent[frame as usize % WINDOW]
    }

    pub fn peak_window(&self) -> Option<Duration> {
        (self.frames >= WINDOW as u32).then(|| self.windows.peak.iter().sum())
    }

    /// The caller must have completed a full window, even on interruption.
    fn scheduler_report(&self) -> String {
        let wait = |time: Option<VideoTime>| {
            time.and_then(|sample| sample.runqueue_wait).map_or_else(
                || "unavailable".to_owned(),
                |d| format!("{} ns", d.as_nanos()),
            )
        };
        let first = self.windows.first;
        format!(
            "OpenH264 runnable wait: frame {} {}, window {first}-{} {}",
            self.peak_index,
            wait(self.peak.avc),
            first + WINDOW as u32 - 1,
            wait(self.windows.peak_avc)
        )
    }

    #[cfg(feature = "linux-pipewire")]
    pub fn trace_interruption(&mut self, watch: DispatchWatch) {
        self.report_scheduler = true;
        self.window_trace = Some(Box::new(WindowTrace {
            watch,
            starts: [None; WINDOW],
            peak: None,
        }));
    }

    pub fn observe_frame(
        &mut self,
        start: Instant,
        queued: Duration,
        stages: Stages,
    ) -> Option<Duration> {
        let slow = self.observe(queued, stages);
        #[cfg(feature = "linux-pipewire")]
        if self.report_scheduler {
            let index = self.frames - 1;
            if self.peak_index == index {
                self.peak_start = Some(start);
            }
            // AAC and mux work can dominate the total. Keep the first
            // longest video call even when it occurs on a different frame.
            if self
                .video_peak
                .as_ref()
                .is_none_or(|p| stages.video > p.stages.video)
            {
                self.video_peak = Some(VideoPeak {
                    index,
                    start,
                    stages,
                });
            }
            if let Some(trace) = &mut self.window_trace {
                trace.record(index, start, &self.windows);
                // Retry the latest bounds on each frame even after contention.
                trace.watch.publish([
                    self.peak_start.map(|at| (at, at + self.peak.video)),
                    self.video_peak
                        .as_ref()
                        .map(|v| (v.start, v.start + v.stages.video)),
                    trace.bounds(),
                ]);
            }
        }
        #[cfg(not(feature = "linux-pipewire"))]
        let _ = start;
        slow
    }

    // The same Instant clock is used for capture dispatch and frame work.
    // This is the worker video call, not the inner GStreamer pad interval.
    #[cfg(feature = "linux-pipewire")]
    pub fn interrupted_peak(
        &self,
        earlier_dispatch: Instant,
        history: Option<&studio_platform::linux::audio::DispatchHistory>,
    ) -> Option<String> {
        use fmt::Write;
        let start = self.peak_start?;
        let offset = |at: Instant, origin: Instant| {
            if at >= origin {
                at.duration_since(origin).as_nanos() as i128
            } else {
                -(origin.duration_since(at).as_nanos() as i128)
            }
        };
        let write_windows =
            |report: &mut String, label: &str, subject: &str, at: Instant, end: Instant| {
                let Some(history) = history else { return };
                let windows = history.windows(at, end);
                for (side, pair) in ["inside", "around"].into_iter().zip(windows) {
                    write!(report, "\n{label} scheduler {side} {subject}: ").unwrap();
                    if let Some((sample, delta)) = pair {
                        write!(
                        report,
                        "start {} ns, elapsed {} ns, CPU {} ns, runnable wait {} ns, timeslices {}",
                        offset(sample, at),
                        delta.elapsed.as_nanos(),
                        delta.runtime_ns,
                        delta.runnable_wait_ns,
                        delta.timeslices
                    )
                    .unwrap();
                    } else {
                        report.push_str("unavailable");
                    }
                }
            };
        let video = self.video_peak.as_ref()?;
        let mut report = String::new();
        for (video_only, index, at, stages) in [
            (false, self.peak_index, start, self.peak),
            (true, video.index, video.start, video.stages),
        ] {
            let (title, label) = if video_only {
                report.push('\n');
                ("video maximum", "Video maximum")
            } else {
                ("encoder peak", "Capture")
            };
            write!(
                report,
                "Interrupted {title}: frame {index} starts {} ns from first final dispatch, video {} ns, work {} ns",
                offset(at, earlier_dispatch),
                stages.video.as_nanos(),
                stages.total().as_nanos()
            ).unwrap();
            if video_only {
                super::trace::write_video_time(&mut report, stages.avc).unwrap();
                if index == self.peak_index {
                    // The same two scheduler readings already appear above.
                    continue;
                }
            }
            write_windows(
                &mut report,
                label,
                &format!("video frame {index}"),
                at,
                at + stages.video,
            );
        }
        if let Some(trace) = &self.window_trace
            && let Some(rows) = &trace.peak
            && let Some((left, right)) = trace.bounds()
        {
            let first = self.windows.first;
            for (i, (at, [video, audio, output])) in rows.iter().enumerate() {
                write!(report,
                    "\nInterrupted window frame {}: start {} ns, video {} ns, audio {} ns, output {} ns",
                    first + i as u32, offset(*at, earlier_dispatch), video.as_nanos(),
                    audio.as_nanos(), output.as_nanos()).unwrap();
            }
            write_windows(
                &mut report,
                "Window",
                &format!("frames {first}-{}", first + WINDOW as u32 - 1),
                left,
                right,
            );
        }
        Some(report)
    }

    /// Return the work duration for precisely the frames counted as slow.
    pub fn observe(&mut self, queued: Duration, stages: Stages) -> Option<Duration> {
        self.windows
            .observe(self.frames, stages, self.window_budget());
        let elapsed = stages.total();
        if elapsed > self.peak.total() {
            self.peak = stages;
            self.peak_index = self.frames;
        }
        // The longest wait and the slowest encode can belong to different frames.
        let residence = queued + elapsed;
        // Queueing and work can peak on different frames. Sample their sum
        // directly rather than combining two independent percentiles.
        for (series, value) in
            self.latency
                .iter_mut()
                .zip([queued, stages.video, elapsed, residence])
        {
            series.observe(value);
        }
        if residence > self.longest {
            self.longest = residence;
            self.longest_queue = queued;
            self.longest_stages = [stages.video, stages.audio, stages.output];
            self.longest_index = self.frames;
        }
        self.over_100_ms += u32::from(residence > Duration::from_millis(100));
        self.frames += 1;
        self.total += elapsed;
        self.queue = self.queue.max(queued);
        let slow = elapsed > Duration::from_nanos(1_000_000_000 / u64::from(self.mode.fps()));
        self.over_budget += u32::from(slow);
        slow.then_some(elapsed)
    }
}

fn ms(duration: Duration) -> f64 {
    duration.as_secs_f64() * 1_000.0
}

impl fmt::Display for Timing {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        if self.frames == 0 {
            return f.write_str(Self::EMPTY);
        }
        write!(
            f,
            "Encoder worker: {} frames, mean {:.3} ms, {} over 1/{} s, max queue wait {:.3} ms, slowest frame {} took {:.3} ms (H.264 {:.3}, AAC {:.3}, output {:.3} ms)",
            self.frames,
            ms(self.total) / f64::from(self.frames),
            self.over_budget,
            self.mode.fps(),
            ms(self.queue),
            self.peak_index,
            ms(self.peak.total()),
            ms(self.peak.video),
            ms(self.peak.audio),
            ms(self.peak.output)
        )?;
        write!(
            f,
            "\nEncoder residence: {} over 100 ms, peak {:.3} ms on frame {} (queue {:.3}, work {:.3} ms)",
            self.over_100_ms,
            ms(self.longest),
            self.longest_index,
            ms(self.longest_queue),
            ms(self.longest - self.longest_queue),
        )?;
        let [queue, video, work, residence] = self.latency.each_ref().map(|series| {
            // Round upward to preserve the upper bound in the text report.
            series.p95_upper(self.frames).as_nanos().div_ceil(1000) as f64 / 1000.0
        });
        write!(
            f,
            "\nEncoder p95 upper bounds: queue {queue:.3} ms, H.264 {video:.3} ms, work {work:.3} ms, residence {residence:.3} ms"
        )?;
        if let Some(peak) = self.peak_window() {
            let windows = &self.windows;
            let [video, audio, output] = windows.peak;
            write!(
                f,
                "\nEncoder windows: {} of {} over {} ms, frames {}-{} took {:.3} ms (H.264 {:.3}, AAC {:.3}, output {:.3} ms)",
                windows.over_budget,
                self.frames - WINDOW as u32 + 1,
                self.window_budget().as_millis(),
                windows.first,
                windows.first + WINDOW as u32 - 1,
                ms(peak),
                ms(video),
                ms(audio),
                ms(output)
            )?;
            if self.hardware.is_none() {
                write!(
                    f,
                    "\nOpenH264 window {}-{}: ",
                    windows.first,
                    windows.first + WINDOW as u32 - 1
                )?;
                if let Some(avc) = windows.peak_avc {
                    write!(
                        f,
                        "{:.3} ms elapsed, {:.3} ms streaming thread CPU",
                        ms(avc.elapsed),
                        ms(avc.thread_cpu)
                    )?;
                } else {
                    f.write_str("timing unavailable")?;
                }
            }
        }
        if let Some(backend) = self.hardware {
            write!(
                f,
                "\n{} on frame {}: appsrc to appsink, including driver waits",
                backend.factory(),
                self.peak_index
            )
        } else if let Some(time) = self.peak.avc {
            write!(
                f,
                "\nOpenH264 on frame {}: {:.3} ms elapsed, {:.3} ms streaming thread CPU",
                self.peak_index,
                ms(time.elapsed),
                ms(time.thread_cpu)
            )
        } else {
            write!(
                f,
                "\nOpenH264 on frame {}: timing unavailable",
                self.peak_index
            )
        }?;
        if self.report_scheduler && self.hardware.is_none() && self.peak_window().is_some() {
            let [video, audio, output] = self.longest_stages.map(ms);
            write!(
                f,
                "\nResidence stages: frame {} (H.264 {video:.3}, AAC {audio:.3}, output {output:.3} ms)",
                self.longest_index
            )?;
            write!(f, "\n{}", self.scheduler_report())?;
        }
        Ok(())
    }
}

#[test]
fn separate_queue_wait_from_slowest_interval_and_keep_its_breakdown() {
    let mut timing = Timing::default();
    assert!(timing.to_string().contains("no completed"));
    timing.observe(
        Duration::from_millis(95),
        Stages {
            video: Duration::from_nanos(33_333_333),
            ..Default::default()
        },
    );
    timing.observe(
        Duration::ZERO,
        Stages {
            video: Duration::from_millis(5),
            avc: Some(VideoTime {
                elapsed: Duration::from_millis(4),
                thread_cpu: Duration::from_millis(2),
                runqueue_wait: None,
            }),
            audio: Duration::from_millis(7),
            output: Duration::from_millis(28),
        },
    );
    timing.observe(
        Duration::ZERO,
        Stages {
            video: Duration::from_nanos(33_333_334),
            ..Default::default()
        },
    );
    let report = timing.to_string();
    assert!(
        report.contains("OpenH264 on frame 1: 4.000 ms elapsed, 2.000 ms streaming thread CPU")
    );
    assert!(report.contains("3 frames, mean 35.556 ms, 2 over 1/30 s"));
    assert!(report.contains("max queue wait 95.000 ms, slowest frame 1 took 40.000 ms"));
    assert!(report.contains("H.264 5.000, AAC 7.000, output 28.000 ms"));
    assert!(report.contains("Encoder residence: 1 over 100 ms, peak 128.333 ms on frame 0 (queue 95.000, work 33.333 ms)"));
}

#[test]
fn keep_first_peak_and_count_only_strictly_longer_than_100_ms() {
    let mut timing = Timing::default();
    for (wait, work) in [(99, 1), (0, 100), (92, 15), (10, 97)] {
        timing.observe(
            Duration::from_millis(wait),
            Stages {
                video: Duration::from_millis(work),
                ..Default::default()
            },
        );
    }
    assert!(timing.to_string().contains("Encoder residence: 2 over 100 ms, peak 107.000 ms on frame 2 (queue 92.000, work 15.000 ms)"));
}

#[test]
fn hardware_timing_never_claims_an_openh264_measurement() {
    for backend in studio_platform::linux_codecs::hardware::Backend::ALL {
        let mut timing = Timing::new(Some(backend), RecordingMode::Hd30);
        timing.observe(
            Duration::ZERO,
            Stages {
                video: Duration::from_millis(5),
                ..Default::default()
            },
        );
        for _ in 1..WINDOW {
            timing.observe(Duration::ZERO, Stages::default());
        }
        let text = timing.to_string();
        assert!(text.contains(backend.factory()));
        assert!(text.contains("appsrc to appsink"));
        assert!(!text.contains("OpenH264"));
    }
}

#[test]
fn full_windows_exclude_queue_time_and_keep_the_first_tie() {
    let mut timing = Timing::default();
    let observe = |timing: &mut Timing, video| {
        timing.observe(
            Duration::from_secs(1),
            Stages {
                video: Duration::from_millis(video),
                audio: Duration::from_millis(2),
                output: Duration::from_millis(3),
                ..Default::default()
            },
        )
    };
    for _ in 0..11 {
        observe(&mut timing, 25);
    }
    assert!(!timing.to_string().contains("Encoder windows:"));
    observe(&mut timing, 65);
    assert!(
        timing
            .to_string()
            .contains("Encoder windows: 0 of 1 over 400 ms, frames 0-11 took 400.000 ms")
    );
    observe(&mut timing, 26);
    for _ in 0..23 {
        observe(&mut timing, 25);
    }
    assert!(timing.to_string().contains("Encoder windows: 11 of 25 over 400 ms, frames 1-12 took 401.000 ms (H.264 341.000, AAC 24.000, output 36.000 ms)"));
}

#[test]
fn sixty_fps_measures_a_two_hundred_millisecond_window() {
    let mut timing = Timing::new(None, RecordingMode::Hd60);
    for _ in 0..WINDOW {
        timing.observe(
            Duration::ZERO,
            Stages {
                video: Duration::from_millis(17),
                ..Default::default()
            },
        );
    }
    let report = timing.to_string();
    assert!(report.contains("12 over 1/60 s"));
    assert!(report.contains("1 of 1 over 200 ms"));
}

#[test]
fn percentile_includes_overflow_and_rounds_up_at_each_resolution() {
    let mut series = Latency::default();
    for _ in 0..18 {
        series.observe(Duration::ZERO);
    }
    let mut count = 18;
    for (ns, upper_us) in [
        (0, 0),
        (1, 250),
        (250_000, 250),
        (250_001, 500),
        (100_000_000, 100_000),
        (100_000_001, 110_000),
        (110_000_001, 120_000),
        (1_000_000_000, 1_000_000),
        (1_000_000_001, 3_000_000),
    ] {
        let mut trial = Latency::default();
        trial.observe(Duration::from_nanos(ns));
        assert_eq!(trial.p95_upper(1), Duration::from_nanos(ns));
        trial.observe(Duration::from_secs(3));
        for _ in 0..18 {
            trial.observe(Duration::ZERO);
        }
        assert_eq!(trial.p95_upper(20), Duration::from_micros(upper_us));
    }
    for _ in 0..2 {
        series.observe(Duration::from_secs(2));
        count += 1;
        assert_eq!(series.p95_upper(count), Duration::from_secs(2));
    }
}

#[test]
fn percentile_uses_same_frame_residence_even_when_slow_frames_differ() {
    let mut timing = Timing::new(None, RecordingMode::Hd60);
    for i in 0..20 {
        timing.observe(
            Duration::from_millis(if i == 0 { 100 } else { 3 }),
            Stages {
                video: Duration::from_millis(if i == 1 { 100 } else { 5 }),
                audio: Duration::from_millis(2),
                ..Default::default()
            },
        );
    }
    assert!(timing.to_string().contains("Encoder p95 upper bounds: queue 3.000 ms, H.264 5.000 ms, work 7.000 ms, residence 107.000 ms"));
    let mut tiny = Timing::default();
    tiny.observe(Duration::from_nanos(1001), Stages::default());
    assert!(
        tiny.to_string()
            .contains("queue 0.002 ms, H.264 0.000 ms, work 0.000 ms, residence 0.002 ms")
    );
}

#[test]
fn peak_work_window_keeps_all_twelve_probe_pairs_or_reports_unavailable() {
    let mut timing = Timing::default();
    let stage = |work, elapsed, cpu| Stages {
        video: Duration::from_millis(work),
        avc: Some(VideoTime {
            elapsed: Duration::from_millis(elapsed),
            thread_cpu: Duration::from_millis(cpu),
            runqueue_wait: None,
        }),
        ..Default::default()
    };
    timing.observe(Duration::ZERO, Stages::default());
    for _ in 1..WINDOW {
        timing.observe(Duration::from_secs(2), stage(10, 8, 6));
    }
    assert!(
        timing
            .to_string()
            .contains("OpenH264 window 0-11: timing unavailable")
    );
    timing.observe(Duration::ZERO, stage(20, 15, 5));
    // Tied work with a different codec reading must not replace the first peak.
    timing.observe(Duration::ZERO, stage(10, 10, 9));
    assert!(
        timing
            .to_string()
            .contains("OpenH264 window 1-12: 103.000 ms elapsed, 71.000 ms streaming thread CPU")
    );
    timing.observe(
        Duration::ZERO,
        Stages {
            output: Duration::from_millis(30),
            ..Default::default()
        },
    );
    assert!(
        timing
            .to_string()
            .contains("OpenH264 window 3-14: timing unavailable")
    );
}

#[test]
fn residence_stages_follow_the_first_longest_queued_frame() {
    let mut timing = Timing::default();
    let stage = |video, audio, output| Stages {
        video: Duration::from_millis(video),
        audio: Duration::from_millis(audio),
        output: Duration::from_millis(output),
        ..Default::default()
    };
    timing.observe(Duration::ZERO, stage(50, 1, 2));
    timing.observe(Duration::from_millis(90), stage(8, 3, 4));
    timing.observe(Duration::from_millis(100), stage(1, 2, 2));
    for _ in 3..WINDOW {
        timing.observe(Duration::ZERO, stage(1, 0, 0));
    }
    assert!(!timing.to_string().contains("Residence stages"));
    timing.report_scheduler = true;
    let report = timing.to_string();
    assert!(report.contains("slowest frame 0 took 53.000 ms"));
    assert!(report.contains("peak 105.000 ms on frame 1 (queue 90.000, work 15.000 ms)"));
    assert!(report.contains("Residence stages: frame 1 (H.264 8.000, AAC 3.000, output 4.000 ms)"));
}

#[test]
fn scheduler_wait_uses_the_exact_window_even_when_the_slowest_frame_is_elsewhere() {
    let mut timing = Timing::default();
    let stage = |video, wait: Option<u64>| Stages {
        video: Duration::from_millis(video),
        avc: Some(VideoTime {
            elapsed: Duration::from_millis(video),
            thread_cpu: Duration::from_millis(1),
            runqueue_wait: wait.map(Duration::from_nanos),
        }),
        ..Default::default()
    };
    timing.observe(Duration::ZERO, stage(20, Some(0)));
    timing.report_scheduler = true;
    assert!(!timing.to_string().contains("runnable wait"));
    for _ in 1..WINDOW {
        timing.observe(Duration::ZERO, stage(1, None));
    }
    assert_eq!(
        timing.scheduler_report(),
        "OpenH264 runnable wait: frame 0 0 ns, window 0-11 unavailable"
    );
    for _ in 0..WINDOW {
        timing.observe(Duration::ZERO, stage(10, Some(101)));
    }
    assert_eq!(
        timing.scheduler_report(),
        "OpenH264 runnable wait: frame 0 0 ns, window 12-23 1212 ns"
    );
    let report = timing.to_string();
    assert!(report.ends_with(&timing.scheduler_report()));
    assert_eq!(report.matches("runnable wait").count(), 1);
    timing.report_scheduler = false;
    assert!(!timing.to_string().contains("runnable wait"));
}

#[cfg(all(test, feature = "linux-pipewire"))]
#[test]
fn interrupted_peak_uses_the_first_maximum_and_excludes_queueing() {
    let start = Instant::now();
    let mut timing = Timing::default();
    let stages = Stages {
        video: Duration::from_millis(17),
        output: Duration::from_millis(3),
        ..Default::default()
    };
    timing.observe_frame(start, Duration::from_secs(1), stages);
    assert!(timing.interrupted_peak(start, None).is_none());
    timing.report_scheduler = true;
    let peak = Stages {
        audio: Duration::from_millis(4),
        ..stages
    };
    timing.observe_frame(start + Duration::from_millis(50), Duration::ZERO, peak);
    timing.observe_frame(
        start + Duration::from_millis(90),
        Duration::from_secs(2),
        peak,
    );
    for (offset, delta) in [(0, 50000000), (50, 0), (60, -10000000)] {
        assert_eq!(
            timing
                .interrupted_peak(start + Duration::from_millis(offset), None)
                .unwrap(),
            format!(
                "Interrupted encoder peak: frame 1 starts {delta} ns from first final dispatch, video 17000000 ns, work 24000000 ns\nInterrupted video maximum: frame 1 starts {delta} ns from first final dispatch, video 17000000 ns, work 24000000 ns, video probe unavailable"
            )
        );
    }
    assert!(!timing.to_string().contains("dispatch"));
}

#[cfg(all(test, feature = "linux-pipewire"))]
#[test]
fn audio_dominated_frame_keeps_a_different_video_maximum_and_probe() {
    let mut timing = Timing {
        report_scheduler: true,
        ..Default::default()
    };
    let start = Instant::now();
    let ms = Duration::from_millis;
    let video = Stages {
        video: ms(40),
        avc: Some(VideoTime {
            elapsed: ms(30),
            thread_cpu: ms(27),
            runqueue_wait: Some(Duration::ZERO),
        }),
        ..Default::default()
    };
    timing.observe_frame(start, ms(200), video);
    timing.observe_frame(
        start + ms(45),
        Duration::ZERO,
        Stages {
            video: ms(10),
            audio: ms(100),
            ..Default::default()
        },
    );
    timing.observe_frame(
        start + ms(160),
        Duration::ZERO,
        Stages { avc: None, ..video },
    );
    let report = timing.interrupted_peak(start + ms(40), None).unwrap();
    assert!(report.starts_with("Interrupted encoder peak: frame 1 starts 5000000 ns"));
    assert!(report.ends_with(concat!(
        "Interrupted video maximum: frame 0 starts -40000000 ns from first final dispatch, ",
        "video 40000000 ns, work 40000000 ns, OpenH264 30000000 ns, thread CPU 27000000 ns, runnable wait 0 ns"
    )));
    assert!(!timing.to_string().contains("video maximum"));
}

#[cfg(all(test, feature = "linux-pipewire"))]
#[test]
fn interrupted_window_keeps_order_across_wrap_and_first_tie() {
    let mut timing = Timing::default();
    assert!(timing.window_trace.is_none());
    timing.trace_interruption(DispatchWatch::default());
    let epoch = Instant::now();
    let ms = Duration::from_millis;
    let anchor = epoch + ms(71);
    for index in 0..29 {
        timing.observe_frame(
            epoch + ms(index * 10),
            ms(150),
            Stages {
                video: ms(if index == 12 { 5 } else { 2 }),
                audio: ms(1),
                output: ms(2),
                ..Default::default()
            },
        );
        let report = timing.interrupted_peak(anchor, None).unwrap();
        let rows: Vec<_> = report
            .lines()
            .filter(|s| s.starts_with("Interrupted window"))
            .collect();
        if index < 11 {
            assert!(rows.is_empty());
            continue;
        }
        assert_eq!(rows.len(), WINDOW);
        let limits = if index == 11 { (0, 115) } else { (10, 128) };
        assert_eq!(
            timing.window_trace.as_ref().unwrap().bounds(),
            Some((epoch + ms(limits.0), epoch + ms(limits.1)))
        );
        let first = u64::from(index > 11);
        for (i, row) in rows.into_iter().enumerate() {
            let frame = first + i as u64;
            let offset = (frame as i64 * 10 - 71) * 1_000_000;
            let video = if frame == 12 { 5_000_000 } else { 2_000_000 };
            assert_eq!(
                row,
                format!(
                    "Interrupted window frame {frame}: start {offset} ns, video {video} ns, audio 1000000 ns, output 2000000 ns"
                )
            );
        }
    }
    assert!(!timing.to_string().contains("Interrupted window"));
}
