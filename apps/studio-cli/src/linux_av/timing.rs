//! Time the final polling pass for each due slot. A late wake can span
//! several stages, so retain their values together for the worst slot.
use std::{
    fmt,
    time::{Duration, Instant},
};

use super::{RecordingMode, SAMPLE_RATE};
use crate::{audio_probe::AcceptedPacket, preview::Conversion};
use studio_platform::linux::ThreadCost;
use studio_platform::linux::audio::{EmptyPolls, FirstBatch, PollTiming, WaitOutcome};

#[derive(Clone, Copy)]
struct Prior {
    late: Duration,
    mix: Duration,
    submit: Duration,
    present: Duration,
    preview: Option<Conversion>,
    finished: Instant,
}

#[derive(Clone, Copy)]
struct Consumer {
    slot: u32,
    due: bool,
    elapsed: Duration,
    poll: PollTiming,
    thread: ThreadCost,
}

impl Consumer {
    fn report(self, label: &str, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let ns = |value: Option<Duration>| {
            value.map_or_else(|| "unavailable".to_owned(), |d| d.as_nanos().to_string())
        };
        let phase = if self.due { "due" } else { "early" };
        write!(
            f,
            "\nAudio consumer: {label} slot {} {phase}, elapsed {} ns, lock {} ns, wait {} ns, budget {} ns, drain {} ns, CPU {} ns, runnable wait {} ns",
            self.slot,
            self.elapsed.as_nanos(),
            self.poll.lock.as_nanos(),
            self.poll.wait.as_nanos(),
            self.poll.budget.as_nanos(),
            self.poll.drain.as_nanos(),
            ns(self.thread.cpu),
            ns(self.thread.runnable_wait)
        )?;
        if self.poll.outcome == WaitOutcome::Untraced {
            return Ok(());
        }
        write!(f, "\nAudio wait: {label} slot {} {phase}, ", self.slot)?;
        match self.poll.outcome {
            WaitOutcome::Untraced => unreachable!(),
            WaitOutcome::Skipped => f.write_str("skipped"),
            WaitOutcome::Empty => f.write_str("empty"),
            WaitOutcome::Published {
                first,
                before,
                transfer,
                resume,
                ..
            } => {
                let input = match first {
                    FirstBatch::System => "system",
                    FirstBatch::Microphone => "microphone",
                    FirstBatch::Both => "both",
                };
                write!(
                    f,
                    "first {input}, before {} ns, transfer {} ns, resume {} ns",
                    before.as_nanos(),
                    transfer.as_nanos(),
                    resume.as_nanos()
                )
            }
        }
    }
}

#[derive(Clone, Copy, Default)]
struct Peak {
    slot: u32,
    late: Duration,
    before: Duration,
    audio: Duration,
    poll: PollTiming,
    video: Duration,
    prior: Option<Prior>,
    early_polls: Duration,
    other: Duration,
}

// Compare changes since alignment. Device PTS values do not share an
// epoch with Instant, so absolute subtraction across clocks is invalid.
#[derive(Clone, Copy)]
struct Observation {
    video: u64,
    audio: u64,
    received: Instant,
    polled: Instant,
}

impl Observation {
    fn offset(self) -> i128 {
        i128::from(self.video) - i128::from(self.audio)
    }

    fn report(self, first: Self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let ticks_ms = |end, start| {
            (i128::from(end) - i128::from(start)) as f64 * 1000.0 / f64::from(SAMPLE_RATE)
        };
        let wall_ms = |end: Instant, start| end.duration_since(start).as_secs_f64() * 1000.0;
        let receipt_lag =
            wall_ms(self.received, first.received) - ticks_ms(self.video, first.video);
        let local_change =
            wall_ms(self.polled, self.received) - wall_ms(first.polled, first.received);
        let audio_advance = ticks_ms(self.audio, first.audio) - wall_ms(self.polled, first.polled);
        // Subtract all three changes from the initial video-minus-audio
        // offset to obtain the offset for this same picture.
        write!(
            f,
            "\nClock comparison: video minus audio {} samples, initial {} samples, receipt lag change {receipt_lag:.3} ms, local delay change {local_change:.3} ms, audio advance {audio_advance:.3} ms",
            self.offset(),
            first.offset()
        )
    }
}

#[derive(Clone, Copy, Default)]
pub(super) struct Timing {
    clocks: Option<(Observation, Observation)>,
    packets: [Option<AcceptedPacket>; 2],
    empty: EmptyPolls,
    pub mode: RecordingMode,
    count: u32,
    over: u32,
    total: Duration,
    peak: Peak,
    peak_consumer: Option<Consumer>,
    longest_wait: Option<Consumer>,
    prior: Option<Prior>,
    early_polls: Duration,
    thumbnails: u32,
    thumbnail_total: Duration,
    thumbnail_peak: (u32, Conversion),
    pub startup_advance: Option<Duration>,
    pub lag: super::lag::LagTrace,
    pub replaced_start: Option<super::StartupPicture>,
}

impl Timing {
    pub fn new(mode: RecordingMode) -> Self {
        Self {
            mode,
            ..Default::default()
        }
    }

    pub fn peak_poll(&self) -> Option<Instant> {
        self.clocks.map(|(_, peak)| peak.polled)
    }

    pub fn clock_peak(
        &mut self,
        video: u64,
        audio: u64,
        received: Instant,
        polled: Instant,
        packets: [Option<AcceptedPacket>; 2],
        empty: EmptyPolls,
    ) {
        self.packets = packets;
        self.empty = empty;
        let point = Observation {
            video,
            audio,
            received,
            polled,
        };
        let (_, peak) = self.clocks.get_or_insert((point, point));
        *peak = point;
    }

    pub fn complete(
        &mut self,
        late: Duration,
        ready: Instant,
        mixed: Instant,
        submitted: Instant,
        preview: Option<Conversion>,
        finished: Instant,
    ) {
        if let Some(cost) = preview {
            if self.thumbnails == 0 || cost.elapsed > self.thumbnail_peak.1.elapsed {
                self.thumbnail_peak = (self.count - 1, cost);
            }
            self.thumbnails += 1;
            self.thumbnail_total += cost.elapsed;
        }
        self.prior = Some(Prior {
            late,
            mix: mixed.duration_since(ready),
            submit: submitted.duration_since(mixed),
            present: finished.duration_since(submitted),
            preview,
            finished,
        });
    }

    pub fn observe(
        &mut self,
        due: Instant,
        start: Instant,
        polled: Instant,
        ready: Instant,
        poll: PollTiming,
        thread: Option<ThreadCost>,
    ) -> Option<Duration> {
        let consumer = thread.map(|thread| Consumer {
            slot: self.count,
            due: ready >= due,
            elapsed: polled.duration_since(start),
            poll,
            thread,
        });
        // An early pass can wait longer than the final one for the same slot.
        if let Some(pass) = consumer
            && self
                .longest_wait
                .is_none_or(|old| poll.wait > old.poll.wait)
        {
            self.longest_wait = Some(pass);
        }
        let Some(late) = ready.checked_duration_since(due) else {
            self.early_polls += ready.duration_since(start);
            return None;
        };
        let early_polls = std::mem::take(&mut self.early_polls);
        if self.count == 0 || late > self.peak.late {
            self.peak_consumer = consumer;
            self.peak = Peak {
                slot: self.count,
                late,
                before: start.saturating_duration_since(due),
                audio: polled.duration_since(start),
                poll,
                video: ready.duration_since(polled),
                prior: self.prior,
                early_polls,
                // Includes loop bookkeeping and any scheduling pauses
                // outside measured passes. It is not a CPU-time estimate.
                other: self.prior.map_or(Duration::ZERO, |prior| {
                    start
                        .saturating_duration_since(prior.finished)
                        .saturating_sub(early_polls)
                }),
            };
        }
        self.count += 1;
        self.total += late;
        self.over += u32::from(late.as_nanos() * u128::from(self.mode.fps()) > 1_000_000_000);
        Some(late)
    }
}

impl Timing {
    pub(super) fn publish_wake(&self, control: &crate::Control) {
        let submitted = control.frames();
        if control.waiting()
            || submitted == 0
            || self.mode != control.mode()
            || !matches!(self.count.checked_sub(submitted), Some(0 | 1))
        {
            return;
        }
        // Only the final pass for each slot reaches the wake statistics.
        // Clip the measured phases to the portion after the due time.
        let peak = self.peak;
        let video = peak.video.min(peak.late);
        let audio = peak.late - video - peak.before;
        let ms = |d: Duration| d.as_secs_f64() * 1000.0;
        control.finish_playout(format!(
            "Playout after preview  ·  {} slots checked, {} more than 1/{} s late, {submitted} submitted\nPeak playout delay  ·  {:.3} ms at slot {} (before final poll {:.3} ms, audio poll {:.3} ms, video drain {:.3} ms)",
            self.count,
            self.over,
            self.mode.fps(),
            ms(peak.late),
            peak.slot,
            ms(peak.before),
            ms(audio),
            ms(video)
        ));
    }
}

impl fmt::Display for Timing {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let peak = self.peak;
        let ms = |d: Duration| d.as_secs_f64() * 1000.0;
        if let Some(advance) = self.startup_advance {
            writeln!(
                f,
                "Playout start: {:.3} ms of common audio lead applied, first deadline in {:.3} ms",
                ms(advance),
                ms(super::playout_offset(self.mode, 0) - advance)
            )?;
        }
        write!(
            f,
            "Playout wake: {} slots, mean {:.3} ms late, {} over 1/{} s, peak {:.3} ms at slot {} (before poll {:.3} ms late, audio poll {:.3} ms, video drain {:.3} ms, prior submit {:.3} ms)",
            self.count,
            ms(self.total) / f64::from(self.count.max(1)),
            self.over,
            self.mode.fps(),
            ms(peak.late),
            peak.slot,
            ms(peak.before),
            ms(peak.audio),
            ms(peak.video),
            peak.prior.map_or(0.0, |prior| ms(prior.submit))
        )?;
        if self.count != 0 {
            let poll = peak.poll;
            write!(
                f,
                "\nAudio at peak wake: slot {}, lock {:.3} ms, wait {:.3} ms (budget {:.3} ms), drain {:.3} ms",
                peak.slot,
                ms(poll.lock),
                ms(poll.wait),
                ms(poll.budget),
                ms(poll.drain)
            )?;
        }
        if let (Some(peak), Some(longest)) = (self.peak_consumer, self.longest_wait) {
            peak.report("peak", f)?;
            longest.report("longest", f)?;
        }
        if let Some(prior) = peak.prior {
            write!(
                f,
                "\nBefore peak wake: slot {}, previous late {:.3} ms, select and mix {:.3} ms, post-submit {:.3} ms, earlier polls {:.3} ms, other {:.3} ms",
                peak.slot,
                ms(prior.late),
                ms(prior.mix),
                ms(prior.present),
                ms(peak.early_polls),
                ms(peak.other)
            )?;
        }
        if let Some((first, peak)) = self.clocks {
            peak.report(first, f)?;
            write!(f, "{}", self.lag)?;
            if let Some(skipped) = self.replaced_start {
                write!(
                    f,
                    "\nStartup replacement: lag {} samples, step {} samples, conversion {} ns, ready queue {} ns",
                    first.audio - skipped.stamp,
                    first.video - skipped.stamp,
                    skipped.delivery.conversion.as_nanos(),
                    skipped.delivery.queued.as_nanos()
                )?;
            }
            // Compare against the same audio drain as this picture. An input
            // can keep delivering packets even if its timestamps are rejected.
            for (name, packet) in ["system", "microphone"].into_iter().zip(self.packets) {
                if let Some(packet) = packet {
                    write!(
                        f,
                        "\nClock input {name}: {} samples behind latest, {} frames, handoff {:.3} ms, since delivery {:.3} ms",
                        peak.audio - packet.start,
                        packet.frames,
                        ms(packet.delivered.duration_since(packet.dequeued)),
                        ms(peak.polled.duration_since(packet.delivered))
                    )?;
                }
            }
            if self.empty.count != 0 {
                write!(
                    f,
                    "\nClock dispatch: {} consecutive empty polls",
                    self.empty.count
                )?;
                if let Some(delta) = self.empty.scheduler {
                    write!(
                        f,
                        ", elapsed {} ns, CPU {} ns, runnable wait {} ns, {} slices",
                        delta.elapsed.as_nanos(),
                        delta.runtime_ns,
                        delta.runnable_wait_ns,
                        delta.timeslices
                    )?;
                } else {
                    write!(f, ", scheduler unavailable")?;
                }
            }
        }
        if self.thumbnails != 0 {
            // Conversion is a subset of post-submit. Keep the cost from
            // the slot preceding the wake peak separate from the maximum.
            write!(
                f,
                "\nPreview conversion: {} attempts, total {:.3} ms, max {:.3} ms, before peak wake ",
                self.thumbnails,
                ms(self.thumbnail_total),
                ms(self.thumbnail_peak.1.elapsed)
            )?;
            let previous = peak.prior.and_then(|prior| prior.preview);
            match previous {
                Some(cost) => write!(f, "slot {} took {:.3} ms", peak.slot - 1, ms(cost.elapsed))?,
                None => write!(f, "none")?,
            }
            let mut report = |label: &str, slot, cost: Conversion| -> fmt::Result {
                if let Some(thread) = cost.thread {
                    let ns = |value: Option<Duration>| {
                        value.map_or_else(|| "unavailable".to_owned(), |d| d.as_nanos().to_string())
                    };
                    write!(
                        f,
                        "\nPreview thread: {label} slot {slot}, elapsed {} ns, CPU {} ns, runnable wait {} ns",
                        cost.elapsed.as_nanos(),
                        ns(thread.cpu),
                        ns(thread.runnable_wait)
                    )?;
                }
                Ok(())
            };
            report("max", self.thumbnail_peak.0, self.thumbnail_peak.1)?;
            if let Some(cost) = previous {
                report("prior", peak.slot - 1, cost)?;
            }
        }
        Ok(())
    }
}

#[test]
fn count_only_due_slots_and_keep_the_peak_pass_together() {
    let mut timing = Timing::default();
    let due = Instant::now() + Duration::from_secs(1);
    let ms = Duration::from_millis;
    let empty = PollTiming::default();
    assert_eq!(
        timing.observe(due, due - ms(5), due - ms(2), due - ms(1), empty, None),
        None
    );
    assert_eq!(
        timing.observe(due, due - ms(4), due + ms(2), due + ms(3), empty, None),
        Some(ms(3))
    );
    let ready = due + ms(3);
    timing.complete(
        ms(3),
        ready,
        ready + ms(1),
        ready + ms(59),
        None,
        ready + ms(60),
    );
    let due = due + Duration::from_nanos(33_333_333);
    timing.observe(
        due,
        due + ms(30),
        due + ms(38),
        due + ms(40),
        PollTiming {
            lock: ms(2),
            drain: ms(5),
            ..empty
        },
        None,
    );
    timing.complete(
        ms(40),
        due + ms(40),
        due + ms(41),
        due + ms(43),
        None,
        due + ms(44),
    );
    let due = due + ms(34);
    timing.observe(due, due, due + ms(30), due + ms(32), empty, None);
    assert_eq!(
        timing.to_string(),
        "Playout wake: 3 slots, mean 25.000 ms late, 1 over 1/30 s, peak 40.000 ms at slot 1 (before poll 30.000 ms late, audio poll 8.000 ms, video drain 2.000 ms, prior submit 58.000 ms)\nAudio at peak wake: slot 1, lock 2.000 ms, wait 0.000 ms (budget 0.000 ms), drain 5.000 ms\nBefore peak wake: slot 1, previous late 3.000 ms, select and mix 1.000 ms, post-submit 1.000 ms, earlier polls 0.000 ms, other 0.333 ms"
    );
}

#[test]
fn report_expired_slots_before_rejecting_and_clear_preview_history() {
    let mut timing = Timing::default();
    let due = Instant::now();
    let late = super::MAX_LATENESS + Duration::from_millis(1);
    let poll = PollTiming {
        wait: late,
        budget: Duration::from_millis(10),
        ..Default::default()
    };
    let start = due - poll.budget;
    let ready = due + late;
    assert_eq!(
        timing.observe(due, start, ready, ready, poll, None),
        Some(late)
    );
    assert!(
        timing
            .to_string()
            .contains("wait 101.000 ms (budget 10.000 ms)")
    );
    assert!(timing.to_string().contains("peak 101.000 ms at slot 0"));
    timing = Timing::default();
    assert!(!timing.to_string().contains("Audio at peak wake"));
    timing.observe(due, due, due, due, PollTiming::default(), None);
    assert!(!timing.to_string().contains("101.000"));
    assert!(
        timing
            .to_string()
            .contains("1 slots, mean 0.000 ms late, 0 over")
    );
}

#[test]
fn report_startup_separately_from_wake_latency_and_clear_it_after_preview() {
    let timing = Timing {
        startup_advance: Some(Duration::from_millis(20)),
        ..Default::default()
    };
    assert!(timing.to_string().starts_with(
        "Playout start: 20.000 ms of common audio lead applied, first deadline in 63.333 ms\nPlayout wake: 0 slots"
    ));
    assert!(!Timing::default().to_string().contains("Playout start:"));
}

#[test]
fn charge_early_polls_only_to_the_following_slot_and_reset_after_preview() {
    let mut timing = Timing::default();
    let t = Instant::now();
    let at = |n| t + Duration::from_millis(n);
    let empty = PollTiming::default();
    timing.observe(t, t, t, t, empty, None);
    timing.complete(Duration::ZERO, t, at(2), at(3), None, at(4));
    let due = t + Duration::from_nanos(33_333_333);
    assert_eq!(
        timing.observe(due, at(5), at(10), at(12), empty, None),
        None
    );
    assert_eq!(
        timing.observe(due, at(14), at(20), at(21), empty, None),
        None
    );
    timing.observe(due, at(38), at(39), at(40), empty, None);
    assert!(
        timing
            .to_string()
            .contains("earlier polls 14.000 ms, other 20.000 ms")
    );
    timing = Timing::default();
    timing.observe(t, t, t, at(1), empty, None);
    assert!(!timing.to_string().contains("Before peak wake"));
}

#[test]
fn thumbnail_timing_keeps_the_prior_cost_separate_from_the_maximum() {
    let mut timing = Timing::default();
    let t = Instant::now();
    let ms = Duration::from_millis;
    let empty = PollTiming::default();
    for (slot, delay, cost) in [(0, 0, 2), (1, 6, 0), (2, 1, 0), (3, 1, 5)] {
        let due = t + Duration::from_nanos(slot * 1_000_000_000 / 30);
        let ready = due + ms(delay);
        let late = timing.observe(due, due, ready, ready, empty, None).unwrap();
        timing.complete(
            late,
            ready,
            ready,
            ready,
            (cost > 0).then_some(Conversion {
                elapsed: ms(cost),
                thread: Some(studio_platform::linux::ThreadCost {
                    cpu: Some(ms(1)),
                    runnable_wait: None,
                }),
            }),
            ready + ms(cost),
        );
    }
    assert!(timing.to_string().ends_with(
        "Preview conversion: 2 attempts, total 7.000 ms, max 5.000 ms, before peak wake slot 0 took 2.000 ms\nPreview thread: max slot 3, elapsed 5000000 ns, CPU 1000000 ns, runnable wait unavailable ns\nPreview thread: prior slot 0, elapsed 2000000 ns, CPU 1000000 ns, runnable wait unavailable ns"
    ));
    let due = t + ms(134);
    timing.observe(due, due, due, due + ms(8), empty, None);
    timing.complete(
        ms(8),
        due + ms(8),
        due + ms(8),
        due + ms(8),
        None,
        due + ms(8),
    );
    let due = t + ms(167);
    timing.observe(due, due, due, due + ms(10), empty, None);
    assert!(
        timing
            .to_string()
            .contains("before peak wake none\nPreview thread: max slot 3")
    );
    assert!(!timing.to_string().contains("Preview thread: prior"));
    assert!(!Timing::default().to_string().contains("Preview conversion"));
}

#[test]
fn report_due_phases_after_preview_even_when_the_last_slot_is_rejected() {
    let control = crate::Control::timed_preview(RecordingMode::Hd60, false);
    let mut timing = Timing::new(control.mode());
    let due = Instant::now() + Duration::from_secs(1);
    let ms = Duration::from_millis;
    let poll = PollTiming::default();
    timing.observe(due, due, due, due + ms(50), poll, None);
    timing.publish_wake(&control);
    assert_eq!(control.playout_report(), None);
    control.start();
    timing = Timing::new(control.mode());
    timing.observe(due, due - ms(4), due - ms(2), due - ms(1), poll, None);
    timing.observe(due, due - ms(2), due - ms(1), due + ms(4), poll, None);
    timing.publish_wake(&control);
    assert_eq!(control.playout_report(), None);
    control.submitted(1);
    timing.observe(due, due - ms(3), due + ms(15), due + ms(17), poll, None);
    timing.publish_wake(&control);
    let report = control.playout_report().unwrap();
    assert!(report.contains("2 slots checked, 1 more than 1/60 s late, 1 submitted"));
    assert!(report.ends_with(
        "17.000 ms at slot 1 (before final poll 0.000 ms, audio poll 15.000 ms, video drain 2.000 ms)"
    ));
    assert_eq!(control.next_attempt().playout_report(), None);
}

#[test]
fn sixty_fps_counts_exact_late_slots_after_startup() {
    let mut timing = Timing::new(RecordingMode::Hd60);
    timing.startup_advance = Some(Duration::from_millis(10));
    let due = Instant::now();
    for ns in [16_666_666, 16_666_667] {
        timing.observe(
            due,
            due,
            due,
            due + Duration::from_nanos(ns),
            PollTiming::default(),
            None,
        );
    }
    let report = timing.to_string();
    assert!(report.contains("first deadline in 56.667 ms"));
    assert!(report.contains("1 over 1/60 s"));
}

#[test]
fn clock_changes_use_elapsed_time_and_preserve_signed_offsets() {
    let mut timing = Timing::default();
    let start = Instant::now();
    let ms = Duration::from_millis;
    let origin = u64::MAX - 1_000_000;
    timing.clock_peak(
        origin + 480,
        origin,
        start,
        start + ms(8),
        [None; 2],
        EmptyPolls::default(),
    );
    timing.clock_peak(
        origin + 48_480,
        origin + 52_800,
        start + ms(1060),
        start + ms(1098),
        [None; 2],
        EmptyPolls::default(),
    );
    assert!(timing.to_string().contains(
        "Clock comparison: video minus audio -4320 samples, initial 480 samples, receipt lag change 60.000 ms, local delay change 30.000 ms, audio advance 10.000 ms"));
    timing.clock_peak(
        origin + 96_480,
        origin + 90_240,
        start + ms(1950),
        start + ms(1953),
        [None; 2],
        EmptyPolls::default(),
    );
    assert!(timing.to_string().contains(
        "Clock comparison: video minus audio 6240 samples, initial 480 samples, receipt lag change -50.000 ms, local delay change -5.000 ms, audio advance -65.000 ms"));
    assert!(
        !Timing::new(RecordingMode::Hd60)
            .to_string()
            .contains("Clock comparison")
    );
}

#[test]
fn clock_input_age_and_empty_poll_window_follow_the_rejected_picture() {
    use studio_platform::linux::audio::DispatchTiming;
    let start = Instant::now();
    let ms = Duration::from_millis;
    let mut timing = Timing::default();
    let packet = |stamp, at| {
        Some(AcceptedPacket {
            start: stamp,
            frames: 512,
            dequeued: start + ms(at),
            delivered: start + ms(at + 2),
        })
    };
    let packets = [packet(1000, 0), packet(1512, 10)];
    timing.clock_peak(
        1512,
        1512,
        start + ms(10),
        start + ms(14),
        packets,
        EmptyPolls::default(),
    );
    assert!(!timing.to_string().contains("Clock dispatch"));
    let mut empty = EmptyPolls {
        outcomes: Default::default(),
        count: 20,
        scheduler: Some(DispatchTiming {
            elapsed: ms(210),
            runtime_ns: 202,
            runnable_wait_ns: 1024,
            timeslices: 20,
        }),
    };
    timing.clock_peak(
        12100,
        1512,
        start + ms(227),
        start + ms(230),
        packets,
        empty,
    );
    let report = timing.to_string();
    assert!(report.contains("Clock input system: 512 samples behind latest, 512 frames, handoff 2.000 ms, since delivery 228.000 ms"));
    assert!(report.contains("Clock input microphone: 0 samples behind latest, 512 frames, handoff 2.000 ms, since delivery 218.000 ms"));
    assert!(report.contains("Clock dispatch: 20 consecutive empty polls, elapsed 210000000 ns, CPU 202 ns, runnable wait 1024 ns, 20 slices"));
    empty.scheduler = None;
    timing.clock_peak(
        12100,
        1512,
        start + ms(227),
        start + ms(230),
        packets,
        empty,
    );
    assert!(
        timing
            .to_string()
            .contains("20 consecutive empty polls, scheduler unavailable")
    );
    assert_eq!(timing.peak_poll(), Some(start + ms(230)));
    assert_eq!(Timing::default().peak_poll(), None);
    assert!(!Timing::default().to_string().contains("Clock input"));
}

#[test]
fn consumer_wait_includes_early_passes_and_keeps_first_tie_across_slots() {
    let mut timing = Timing::default();
    let t = Instant::now();
    let at = |n| t + Duration::from_millis(n);
    let receive = |n| PollTiming {
        wait: Duration::from_millis(n),
        budget: Duration::from_millis(10),
        ..Default::default()
    };
    let cost = Some(ThreadCost {
        cpu: Some(Duration::ZERO),
        runnable_wait: None,
    });
    timing.observe(at(30), t, at(21), at(22), receive(20), cost);
    timing.observe(at(30), at(23), at(31), at(33), receive(7), cost);
    timing.observe(
        at(60),
        at(55),
        at(76),
        at(77),
        receive(20),
        Some(ThreadCost::default()),
    );
    let report = timing.to_string();
    assert!(report.contains("Audio consumer: longest slot 0 early, elapsed 21000000 ns, lock 0 ns, wait 20000000 ns, budget 10000000 ns, drain 0 ns, CPU 0 ns, runnable wait unavailable ns"));
    assert!(report.contains("Audio consumer: peak slot 1 due, elapsed 21000000 ns, lock 0 ns, wait 20000000 ns, budget 10000000 ns, drain 0 ns, CPU unavailable ns, runnable wait unavailable ns"));
    assert!(!Timing::default().to_string().contains("Audio consumer"));
}

#[test]
fn first_delivery_stays_with_its_poll_and_only_paired_samples_are_reported() {
    let t = Instant::now();
    let at = |n| t + Duration::from_millis(n);
    let mut timing = Timing::default();
    let cost = Some(ThreadCost::default());
    let delivered = PollTiming {
        wait: Duration::from_millis(12),
        budget: Duration::from_millis(10),
        outcome: WaitOutcome::Published {
            first: FirstBatch::Microphone,
            first_packets: [0, 1],
            before: Duration::from_millis(5),
            transfer: Duration::from_micros(10),
            resume: Duration::from_micros(6990),
        },
        ..Default::default()
    };
    timing.observe(at(20), t, at(12), at(13), delivered, cost);
    assert!(!timing.to_string().contains("Audio consumer"));
    let empty = PollTiming {
        wait: Duration::from_millis(8),
        budget: Duration::from_millis(7),
        outcome: WaitOutcome::Empty,
        ..Default::default()
    };
    timing.observe(at(20), at(13), at(21), at(22), empty, cost);
    let report = timing.to_string();
    assert!(report.contains("Audio wait: peak slot 0 due, empty"));
    assert!(report.contains("Audio wait: longest slot 0 early, first microphone, before 5000000 ns, transfer 10000 ns, resume 6990000 ns"));
    let mut fresh = Timing::default();
    let skipped = PollTiming {
        outcome: WaitOutcome::Skipped,
        ..Default::default()
    };
    fresh.observe(t, t, t, t, skipped, cost);
    assert_eq!(fresh.to_string().matches("slot 0 due, skipped").count(), 2);
    assert!(!fresh.to_string().contains("microphone"));
}
