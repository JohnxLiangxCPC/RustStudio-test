//! Runnable wait around all raw forward gaps, including those beyond the trace limit.
//! Raw positions can repeat after a reset. These counts do not measure mixer loss.
use super::{DispatchTiming, NativePollTiming};
use std::io::{self, Write};

#[derive(Default)]
struct Bucket {
    gaps: u64,
    frames: u128,
}

struct Peak {
    index: u64,
    prior: u64,
    width: u64,
    wait_ns: u64,
}

#[derive(Clone, Copy)]
struct Pause {
    index: u64,
    end: u64,
    width: u64,
    // Only the most recent subsequent gap, in delivery order. A missing
    // scheduler sample must replace an earlier measured interval too.
    latest_after: Option<(u64, Option<DispatchTiming>)>,
}

#[derive(Clone, Copy, Default)]
pub(super) struct FinalEvent {
    wait: u32,
    after: u128,
    // Earlier waits grouped by poll class, other time in those polls,
    // time between polls, and final poll setup. No partial attribution.
    before: Option<[u128; 6]>,
    other: Option<OtherWait>,
}

impl FinalEvent {
    pub(super) fn read(poll: &NativePollTiming) -> Option<Self> {
        let (wait, after) = super::recording_wait::final_event_ns(poll)?;
        let before = Self::before(poll);
        Some(Self {
            wait,
            after,
            before,
            other: before.and_then(|parts| OtherWait::read(poll, parts[2])),
        })
    }

    fn before(poll: &NativePollTiming) -> Option<[u128; 6]> {
        let earlier = poll.intervening_time?.as_nanos();
        let between = poll.before_final_poll.as_nanos().checked_sub(earlier)?;
        let setup = u128::from(poll.phases?.wall_ns[0]);
        if poll.intervening_polls == 0 {
            return (earlier == 0).then_some([0, 0, 0, 0, between, setup]);
        }
        let work = poll.intervening_work?;
        let callback = u128::from(work.callback_poll_ns);
        let timeout = u128::from(work.timeout_ns);
        let other = earlier.checked_sub(callback + timeout)?;
        let phases = work.spa_wall_ns()?;
        for ([before, wait], wall) in phases.into_iter().zip([callback, timeout, other]) {
            if u128::from(before) + u128::from(wait) > wall {
                return None;
            }
        }
        let [a, b, c] = phases.map(|[_, wait]| u128::from(wait));
        Some([a, b, c, earlier - a - b - c, between, setup])
    }
}

#[derive(Clone, Copy, Default)]
struct OtherWait {
    ready: u64,
    interrupted: u64,
    ready_ns: u32,
}

impl OtherWait {
    fn read(poll: &NativePollTiming, total: u128) -> Option<Self> {
        if poll.intervening_polls == 0 {
            return (total == 0).then_some(Self::default());
        }
        let work = poll.intervening_work?;
        let count = poll
            .intervening_polls
            .checked_sub(work.with_callback)?
            .checked_sub(work.timeouts)?;
        if work.ready_polls.checked_add(work.interrupted)? != count {
            return None;
        }
        let ready_ns = if work.ready_polls == 0 {
            0
        } else {
            work.ready_wait_ns()?
        };
        if u128::from(ready_ns) > total || (work.interrupted == 0 && u128::from(ready_ns) != total)
        {
            return None;
        }
        Some(Self {
            ready: work.ready_polls,
            interrupted: work.interrupted,
            ready_ns,
        })
    }
}

#[derive(Default)]
struct OtherTotals {
    measured: u64,
    // Positive only, EINTR only, and both in the same packet interval.
    groups: [u64; 3],
    polls: [u128; 2],
    ns: [u128; 2],
    reached: [u64; 2],
}

impl OtherTotals {
    fn observe(&mut self, prior: u64, total: u128, split: OtherWait) {
        self.measured += 1;
        let group = match (split.ready > 0, split.interrupted > 0) {
            (false, false) => return,
            (true, false) => 0,
            (false, true) => 1,
            (true, true) => 2,
        };
        self.groups[group] += 1;
        self.polls[0] += u128::from(split.ready);
        self.polls[1] += u128::from(split.interrupted);
        let ready = u128::from(split.ready_ns);
        for (i, ns) in [ready, total - ready].into_iter().enumerate() {
            self.ns[i] += ns;
            self.reached[i] += u64::from(
                ns * u128::from(studio_media::SAMPLE_RATE) >= u128::from(prior) * 1_000_000_000,
            );
        }
    }

    fn write(&self, out: &mut impl Write, name: &str, count: u64) -> io::Result<()> {
        let [a, b, c] = self.groups;
        let [r, i] = self.polls;
        let [rn, intr] = self.ns;
        let [rc, ic] = self.reached;
        writeln!(
            out,
            "{name} late dequeue other waits: measured {} of {count}, ready/interrupted/mixed gaps {a}/{b}/{c}, ready/interrupted polls {r}/{i}, wait {rn}/{intr} ns, at least prior duration {rc}/{ic}",
            self.measured
        )
    }
}

#[derive(Default)]
struct BeforeWait {
    other: OtherTotals,
    measured: u64,
    ns: [u128; 7],
    reached: [u64; 7],
}

impl BeforeWait {
    fn observe(&mut self, prior: u64, before: u128, parts: [u128; 6], other: Option<OtherWait>) {
        // The preceding packet was dequeued before its dispatch. Account
        // for it by subtracting every interval from dispatch to wait entry.
        let Some(previous) = parts.iter().try_fold(before, |n, &v| n.checked_sub(v)) else {
            return;
        };
        self.measured += 1;
        if let Some(split) = other {
            self.other.observe(prior, parts[2], split);
        }
        for (i, ns) in std::iter::once(previous).chain(parts).enumerate() {
            self.ns[i] += ns;
            self.reached[i] += u64::from(
                ns * u128::from(studio_media::SAMPLE_RATE) >= u128::from(prior) * 1_000_000_000,
            );
        }
    }

    fn write(&self, out: &mut impl Write, name: &str, eligible: u64) -> io::Result<()> {
        let [p, c, t, o, r, b, s] = self.ns;
        let [pc, cc, tc, oc, rc, bc, sc] = self.reached;
        writeln!(
            out,
            "{name} late dequeue before final wait: measured {} of {eligible}, prior packet {p} ns, intervening waits callback/timeout/other {c}/{t}/{o} ns, other poll work {r} ns, between polls {b} ns, setup {s} ns, at least prior duration {pc}/{cc}/{tc}/{oc}/{rc}/{bc}/{sc}",
            self.measured
        )?;
        self.other.write(out, name, self.measured)
    }
}

// Split a late dequeue interval at entry to and return from the final
// native wait. The worker's runnable wait can overlap all three phases.
#[derive(Default)]
struct DequeuePhases {
    prefix: BeforeWait,
    measured: u64,
    ns: [u128; 3],
    reached: [u64; 3],
}

impl DequeuePhases {
    fn observe(&mut self, prior: u64, interval: u128, event: Option<FinalEvent>) {
        let Some(event) = event else { return };
        // A u64 bound on one interval keeps sums exact for up to u64::MAX gaps.
        let Ok(elapsed) = u64::try_from(interval) else {
            return;
        };
        let wait = u128::from(event.wait);
        let after = event.after;
        let Some(before) = u128::from(elapsed)
            .checked_sub(wait)
            .and_then(|n| n.checked_sub(after))
        else {
            return;
        };
        self.measured += 1;
        if let Some(parts) = event.before {
            self.prefix.observe(prior, before, parts, event.other);
        }
        for (i, ns) in [before, wait, after].into_iter().enumerate() {
            self.ns[i] += ns;
            self.reached[i] += u64::from(
                ns * u128::from(studio_media::SAMPLE_RATE) >= u128::from(prior) * 1_000_000_000,
            );
        }
    }

    fn write(&self, out: &mut impl Write, name: &str, count: u64) -> io::Result<()> {
        if count > 0 {
            let [before, wait, after] = self.ns;
            let [a, b, c] = self.reached;
            writeln!(
                out,
                "{name} late dequeue at raw gaps with short runnable wait: measured {} of {count}, before/in/after final event wait {before}/{wait}/{after} ns total, at least prior duration {a}/{b}/{c}",
                self.measured
            )?;
            self.prefix.write(out, name, self.measured)?;
        }
        Ok(())
    }
}

#[derive(Default)]
pub(super) struct Summary {
    // Rows follow the runnable wait groups below, reached and unknown.
    // Columns count dequeue only, mixer delivery only, both and neither.
    late: [[u64; 4]; 3],
    phases: DequeuePhases,
    below: Bucket,
    // Subset of below. A worker may spend most of the interval off the run queue.
    delayed: Bucket,
    // Partition of below. SPA event time can overlap the scheduler's wait.
    event_below: Bucket,
    event_reached: Bucket,
    event_unknown: Bucket,
    reached: Bucket,
    unknown: Bucket,
    // A returning packet can carry a pause marker even without scheduler timing.
    stream_pauses: u64,
    last_pause: Option<Pause>,
    peak: Option<Peak>,
}

impl Summary {
    #[cfg(test)]
    pub(super) fn observe(
        &mut self,
        prior: u64,
        width: u64,
        timing: Option<DispatchTiming>,
        paused_return: Option<u64>,
        final_wait_ns: Option<u32>,
    ) {
        self.record(
            prior,
            width,
            timing,
            paused_return,
            final_wait_ns.map(|wait| FinalEvent {
                wait,
                ..Default::default()
            }),
            [0; 2],
        );
    }

    pub(super) fn record(
        &mut self,
        prior: u64,
        width: u64,
        timing: Option<DispatchTiming>,
        paused_return: Option<u64>,
        final_event: Option<FinalEvent>,
        [dequeue_ns, delivery_ns]: [u128; 2],
    ) {
        if let Some(end) = paused_return {
            self.stream_pauses += 1;
            self.last_pause = Some(Pause {
                index: self.below.gaps + self.reached.gaps + self.unknown.gaps,
                end,
                width,
                latest_after: None,
            });
        } else if let Some(pause) = &mut self.last_pause {
            pause.latest_after = Some((width, timing));
        }
        let duration = u128::from(prior) * 1_000_000_000;
        let rate = u128::from(studio_media::SAMPLE_RATE);
        let (bucket, group) = if let Some(sample) = timing.filter(|_| prior != 0) {
            let ns = sample.runnable_wait_ns;
            // Compare packet periods exactly. Keep the earliest tie, even
            // when the winning gap is beyond the retained trace prefix.
            if self.peak.as_ref().is_none_or(|best| {
                u128::from(ns) * u128::from(best.prior)
                    > u128::from(best.wait_ns) * u128::from(prior)
            }) {
                self.peak = Some(Peak {
                    index: self.below.gaps + self.reached.gaps + self.unknown.gaps,
                    prior,
                    width,
                    wait_ns: ns,
                });
            }
            if u128::from(ns) * rate >= duration {
                (&mut self.reached, 1)
            } else {
                let event = match final_event.map(|event| event.wait) {
                    Some(ns) if u128::from(ns) * rate >= duration => &mut self.event_reached,
                    Some(_) => &mut self.event_below,
                    None => &mut self.event_unknown,
                };
                event.gaps += 1;
                event.frames += u128::from(width);
                if sample.elapsed.as_nanos() * rate >= 2 * duration {
                    self.delayed.gaps += 1;
                    self.delayed.frames += u128::from(width);
                }
                (&mut self.below, 0)
            }
        } else {
            (&mut self.unknown, 2)
        };
        // Match InputStamps on each clock. Count before the optional detail cap.
        let tolerance = u128::from(super::TIMESTAMP_TOLERANCE) * 1_000_000_000;
        let limit = duration.div_ceil(rate) + tolerance.div_ceil(rate);
        let column = match (dequeue_ns > limit, delivery_ns > limit) {
            (true, false) => 0,
            (false, true) => 1,
            (true, true) => 2,
            (false, false) => 3,
        };
        if group == 0 && dequeue_ns > limit {
            self.phases.observe(prior, dequeue_ns, final_event);
        }
        self.late[group][column] += 1;
        bucket.gaps += 1;
        bucket.frames += u128::from(width);
    }

    fn complete(&self, gaps: u64) -> bool {
        gaps > 0 && self.below.gaps + self.reached.gaps + self.unknown.gaps == gaps
    }

    // Keep one raw return in delivery order, even after a timestamp reset.
    // Do not infer mixer ownership or clip a gap to suggest a shorter loss.
    pub(super) fn write_last_pause(
        &self,
        out: &mut impl Write,
        name: &str,
        gaps: u64,
        origin: Option<u64>,
        expected: u64,
    ) -> io::Result<()> {
        if self.complete(gaps)
            && let Some(pause) = self.last_pause
            && let Some(origin) = origin
            && let Some(stop) = pause.end.checked_sub(origin)
            && stop <= expected
            && let Some(start) = stop.checked_sub(pause.width)
        {
            let index = pause.index;
            let width = pause.width;
            let ms = u128::from(start) * 1000 / u128::from(studio_media::SAMPLE_RATE);
            writeln!(
                out,
                "{name} last pause-marked raw gap {index} starts {start} frames ({ms} ms) from mix start, width {width} frames. Verify in playback.",
            )?;
        }
        Ok(())
    }

    /// Use only whole-input counts when mixer attribution is unavailable.
    pub(super) fn write_fallback(
        &self,
        out: &mut impl Write,
        name: &str,
        gaps: u64,
    ) -> io::Result<()> {
        if !self.complete(gaps) {
            return Ok(());
        }
        writeln!(
            out,
            "{name} had {gaps} raw timestamp gaps across the recording. Runnable wait reached one packet period at {}, was shorter at {}, and was unavailable at {}.",
            self.reached.gaps, self.below.gaps, self.unknown.gaps
        )?;
        if self.stream_pauses > 0 {
            writeln!(
                out,
                "{name} stream paused before the returning packet at {} of {gaps} raw timestamp gaps. Check input routing and source availability.",
                self.stream_pauses
            )?;
        }
        if let Some(pause) = self.last_pause
            && let Some((width, timing)) = pause.latest_after
        {
            let latest = gaps - 1;
            let count = latest - pause.index;
            let noun = if count == 1 { "gap" } else { "gaps" };
            write!(
                out,
                "{name} had {count} more raw timestamp {noun} after the last stream pause marker. Latest gap {latest} spans {width} frames, "
            )?;
            if let Some(sample) = timing {
                writeln!(
                    out,
                    "dispatch {} ns, runnable wait {} ns.",
                    sample.elapsed.as_nanos(),
                    sample.runnable_wait_ns
                )?;
            } else {
                writeln!(out, "dispatch timing unavailable.")?;
            }
        }
        if self.reached.gaps > 0 {
            writeln!(
                out,
                "{name} had extended runnable waits. Check CPU contention and compare with encoding paused."
            )?;
        }
        if self.delayed.gaps > 0 {
            writeln!(
                out,
                "{name} dispatch spanned at least two periods despite short runnable wait at {} of {gaps} raw timestamp gaps. Check for capture pauses and compare PipeWire xrun counters.",
                self.delayed.gaps
            )?;
        }
        Ok(())
    }

    pub(super) fn write(&self, out: &mut impl Write, name: &str, gaps: u64) -> io::Result<()> {
        let (a, b, c) = (&self.below, &self.reached, &self.unknown);
        if self.complete(gaps) {
            writeln!(
                out,
                "{name} raw gap runnable wait: below prior duration {} gaps {} frames, at least prior duration {} gaps {} frames, unavailable {} gaps {} frames",
                a.gaps, a.frames, b.gaps, b.frames, c.gaps, c.frames
            )?;
            for ((kind, count), [dequeue, delivery, both, neither]) in
                [("short", a.gaps), ("long", b.gaps), ("unavailable", c.gaps)]
                    .into_iter()
                    .zip(self.late)
            {
                if count > 0 {
                    writeln!(
                        out,
                        "{name} raw gap late intervals with {kind} runnable wait: dequeue only {dequeue}, delivery only {delivery}, both {both}, neither {neither}"
                    )?;
                }
            }
            self.phases
                .write(out, name, self.late[0][0] + self.late[0][2])?;
            writeln!(
                out,
                "{name} raw gap short wait dispatch: at least two prior durations {} gaps {} frames",
                self.delayed.gaps, self.delayed.frames
            )?;
            if a.gaps > 0 {
                let (low, high, unknown) =
                    (&self.event_below, &self.event_reached, &self.event_unknown);
                writeln!(
                    out,
                    "{name} raw gap final event wait with short runnable wait: below prior duration {} gaps {} frames, at least prior duration {} gaps {} frames, unavailable {} gaps {} frames",
                    low.gaps, low.frames, high.gaps, high.frames, unknown.gaps, unknown.frames
                )?;
            }
            writeln!(
                out,
                "{name} raw gap stream pauses: {} of {gaps} gaps",
                self.stream_pauses
            )?;
            if let Some(peak) = &self.peak {
                writeln!(
                    out,
                    "{name} raw gap peak relative wait: index {}, measured {} gaps, {} ns, prior {} frames, width {} frames",
                    peak.index,
                    a.gaps + b.gaps,
                    peak.wait_ns,
                    peak.prior,
                    peak.width
                )?;
            }
        }
        Ok(())
    }
}

#[cfg(test)]
fn sample(wait: u64, elapsed: u64) -> Option<DispatchTiming> {
    Some(DispatchTiming {
        elapsed: std::time::Duration::from_nanos(elapsed),
        runtime_ns: 0,
        runnable_wait_ns: wait,
        timeslices: 1,
    })
}

#[cfg(test)]
fn event(wait: u32, after: u128) -> Option<FinalEvent> {
    Some(FinalEvent {
        wait,
        after,
        ..Default::default()
    })
}

#[test]
fn before_wait_preserves_class_totals_after_the_detail_limit() {
    let mut summary = Summary::default();
    let short = sample(0, 10_000_000);
    for _ in 0..64 {
        summary.record(128, 256, short, None, event(0, 0), [5_000_000, 0]);
    }
    let complete = FinalEvent {
        wait: 500_000,
        after: 100_000,
        before: Some([2_666_666, 2_666_667, 17, 31, 18, 1]),
        other: None,
    };
    summary.record(128, 256, short, None, Some(complete), [9_000_000, 0]);
    // Impossible prefix must not invalidate the independently timed final wait.
    summary.record(128, 256, short, None, Some(complete), [5_000_000, 0]);
    let mut out = Vec::new();
    summary.write(&mut out, "system", 66).unwrap();
    let text = String::from_utf8(out).unwrap();
    assert!(text.contains("short runnable wait: measured 66 of 66,"));
    assert!(text.contains(
        "system late dequeue before final wait: measured 1 of 66, prior packet 3066600 ns, intervening waits callback/timeout/other 2666666/2666667/17 ns, other poll work 31 ns, between polls 18 ns, setup 1 ns, at least prior duration 1/0/1/0/0/0/0\n"
    ));
}

#[test]
fn other_waits_preserve_mixed_intervals_and_partial_coverage_beyond_64() {
    let mut summary = Summary::default();
    let short = sample(0, 10_000_000);
    for _ in 0..64 {
        summary.record(128, 128, short, None, event(0, 0), [0, 0]);
    }
    for (total, other) in [
        (
            5_303_151,
            Some(OtherWait {
                ready: 1,
                interrupted: 0,
                ready_ns: 5_303_151,
            }),
        ),
        (
            2_666_666,
            Some(OtherWait {
                ready: 0,
                interrupted: 1,
                ready_ns: 0,
            }),
        ),
        (
            5_333_333,
            Some(OtherWait {
                ready: 2,
                interrupted: 1,
                ready_ns: 2_666_666,
            }),
        ),
        (91, None),
        (0, Some(OtherWait::default())),
        (
            0,
            Some(OtherWait {
                ready: 1,
                ..Default::default()
            }),
        ),
    ] {
        let e = FinalEvent {
            before: Some([0, 0, total, 0, 0, 0]),
            other,
            ..Default::default()
        };
        summary.record(128, 128, short, None, Some(e), [9_000_000, 0]);
    }
    let mut out = Vec::new();
    summary.write(&mut out, "system", 70).unwrap();
    assert!(String::from_utf8(out).unwrap().contains(
        "system late dequeue other waits: measured 5 of 6, ready/interrupted/mixed gaps 2/1/1, ready/interrupted polls 4/2, wait 7969817/5333333 ns, at least prior duration 1/1\n"
    ));
}

#[test]
fn before_wait_distinguishes_no_intervening_poll_from_missing_work() {
    use std::time::Duration;
    let ns = Duration::from_nanos;
    let mut poll = NativePollTiming {
        poll_request_ms: 10,
        intervening_polls: 0,
        intervening_time: Some(Duration::ZERO),
        intervening_work: None,
        previous_publication: None,
        before_final_poll: ns(15),
        until_dequeue: ns(24),
        until_first_process: Some(ns(20)),
        first_process_cpu: None,
        input_after_first: None,
        phases: Some(studio_platform::linux::audio::NativePollPhases {
            wall_ns: [3, 10, 7],
            cpu_ns: None,
            wait_cpu_ns: None,
        }),
    };
    let observed = FinalEvent::read(&poll).unwrap();
    assert_eq!((observed.wait, observed.after), (10, 11));
    assert_eq!(observed.before, Some([0, 0, 0, 0, 15, 3]));
    assert!(observed.other.is_some());
    poll.intervening_polls = 1;
    let mut work = studio_platform::linux::audio::EarlierPolls::default();
    work.interrupted = 1;
    poll.intervening_work = Some(work);
    assert_eq!(OtherWait::read(&poll, 18).unwrap().interrupted, 1);
    work.ready_polls = 1;
    poll.intervening_work = Some(work);
    assert!(OtherWait::read(&poll, 18).is_none());
    poll.intervening_polls = 2;
    assert!(OtherWait::read(&poll, 18).is_none());
    work.max_ready = 1;
    poll.intervening_work = Some(work);
    assert_eq!(OtherWait::read(&poll, 18).unwrap().ready_ns, 0);
    poll.intervening_work = None;
    poll.intervening_polls = 0;
    poll.intervening_time = Some(ns(1));
    assert!(FinalEvent::read(&poll).unwrap().before.is_none());
    poll.intervening_polls = 1;
    assert!(FinalEvent::read(&poll).unwrap().before.is_none());
    poll.intervening_time = None;
    assert!(FinalEvent::read(&poll).unwrap().before.is_none());
    poll.phases = None;
    assert!(FinalEvent::read(&poll).is_none());
}

#[test]
fn late_dequeue_phases_include_only_short_waits_with_late_retrieval() {
    let mut s = Summary::default();
    let short = sample(2_666_666, 6_000_000);
    for _ in 0..64 {
        s.record(128, 128, short, None, event(0, 0), [4_666_667, 5_000_000]);
    }
    let mut out = Vec::new();
    s.write(&mut out, "mic", 64).unwrap();
    assert!(
        !String::from_utf8(out)
            .unwrap()
            .contains("late dequeue at raw gaps")
    );
    let late = [6_000_000, 0];
    for observation in [event(2_666_667, 2_666_666), event(0, 3_000_000), None] {
        s.record(128, 128, short, None, observation, late);
    }
    s.record(
        128,
        128,
        sample(2_666_667, 6_000_000),
        None,
        event(0, 0),
        late,
    );
    s.record(128, 128, None, None, event(0, 0), late);
    let mut out = Vec::new();
    s.write(&mut out, "mic", 69).unwrap();
    assert!(String::from_utf8(out).unwrap().contains(
        "mic late dequeue at raw gaps with short runnable wait: measured 2 of 3, before/in/after final event wait 3666667/2666667/5666666 ns total, at least prior duration 1/1/1\n"
    ));
}

#[test]
fn late_dequeue_phases_reject_invalid_spans_and_sum_wide_totals() {
    let mut phases = DequeuePhases::default();
    phases.observe(128, 10, event(7, 4));
    phases.observe(128, 10, event(11, 0));
    phases.observe(128, 10, event(1, u128::MAX));
    phases.observe(128, u128::MAX, event(0, 0));
    assert_eq!(phases.measured, 0);
    for _ in 0..2 {
        phases.observe(128, u128::from(u64::MAX), event(0, 0));
    }
    assert_eq!(phases.ns, [2 * u128::from(u64::MAX), 0, 0]);
    assert_eq!(phases.reached, [2, 0, 0]);
}

#[test]
fn late_intervals_separate_worker_wait_from_the_two_packet_clocks() {
    let mut summary = Summary::default();
    let limit = 4_666_667;
    for (wait, intervals) in [
        (Some(2_666_666), [limit + 1, limit]),
        (Some(0), [limit, limit + 1]),
        (Some(2_666_667), [limit + 1, limit + 1]),
        (None, [limit, limit]),
    ] {
        summary.record(
            128,
            256,
            wait.and_then(|n| sample(n, 6_000_000)),
            None,
            None,
            intervals,
        );
    }
    assert_eq!(summary.late, [[1, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]]);
    let mut out = Vec::new();
    summary.write(&mut out, "mic", 4).unwrap();
    let report = String::from_utf8(out).unwrap();
    assert!(report.contains("mic raw gap late intervals with short runnable wait: dequeue only 1, delivery only 1, both 0, neither 0\n"));
    assert!(report.contains("mic raw gap late intervals with long runnable wait: dequeue only 0, delivery only 0, both 1, neither 0\n"));
    assert!(report.contains("mic raw gap late intervals with unavailable runnable wait: dequeue only 0, delivery only 0, both 0, neither 1\n"));
}

#[test]
fn final_event_wait_partitions_short_waits_beyond_the_trace_limit() {
    let mut summary = Summary::default();
    for _ in 0..64 {
        summary.observe(128, 128, sample(0, 6_000_000), None, Some(0));
    }
    summary.observe(128, 128, sample(0, 6_000_000), None, Some(2_666_666));
    summary.observe(
        128,
        256,
        sample(2_666_666, 6_000_000),
        None,
        Some(2_666_667),
    );
    summary.observe(128, 512, sample(0, 6_000_000), None, None);
    summary.observe(128, 128, sample(2_666_667, 6_000_000), None, Some(0));
    summary.observe(128, 128, None, None, Some(0));
    let mut out = Vec::new();
    summary.write(&mut out, "system", 69).unwrap();
    assert!(String::from_utf8(out).unwrap().contains(
        "system raw gap final event wait with short runnable wait: below prior duration 65 gaps 8320 frames, at least prior duration 1 gaps 256 frames, unavailable 1 gaps 512 frames\n"
    ));
}

#[test]
fn delayed_dispatch_counts_only_short_measured_waits_after_the_trace_fills() {
    let mut summary = Summary::default();
    for _ in 0..64 {
        summary.observe(128, 128, sample(0, 5_333_333), None, None);
    }
    summary.observe(128, 256, sample(2_666_666, 5_333_334), None, None);
    summary.observe(128, 128, sample(2_666_667, 5_333_334), None, None);
    summary.observe(480, 960, sample(0, 20_000_000), None, None);
    summary.observe(480, 960, None, None, None);
    summary.observe(0, 512, sample(0, u64::MAX), None, None);
    let mut out = Vec::new();
    summary.write(&mut out, "system", 69).unwrap();
    assert!(String::from_utf8(out).unwrap().contains(
        "system raw gap short wait dispatch: at least two prior durations 2 gaps 1216 frames\n"
    ));
}

#[test]
fn raw_wait_keeps_fractional_thresholds_and_missing_samples_distinct() {
    let mut summary = Summary::default();
    summary.observe(128, 256, sample(2_666_666, 2_666_666), None, None);
    summary.observe(128, 128, sample(2_666_667, 2_666_667), None, None);
    summary.observe(480, 960, sample(10_000_000, 10_000_000), None, None);
    summary.observe(128, 512, sample(0, 0), None, None);
    summary.observe(480, 128, None, None, None);
    summary.observe(0, 256, sample(u64::MAX, u64::MAX), None, None);
    let mut out = Vec::new();
    summary.write(&mut out, "system", 7).unwrap();
    assert!(out.is_empty());
    summary.write(&mut out, "system", 6).unwrap();
    assert_eq!(
        String::from_utf8(out).unwrap(),
        concat!(
            "system raw gap runnable wait: below prior duration 2 gaps 768 frames, at least prior duration 2 gaps 1088 frames, unavailable 2 gaps 384 frames\n",
            "system raw gap late intervals with short runnable wait: dequeue only 0, delivery only 0, both 0, neither 2\n",
            "system raw gap late intervals with long runnable wait: dequeue only 0, delivery only 0, both 0, neither 2\n",
            "system raw gap late intervals with unavailable runnable wait: dequeue only 0, delivery only 0, both 0, neither 2\n",
            "system raw gap short wait dispatch: at least two prior durations 0 gaps 0 frames\n",
            "system raw gap final event wait with short runnable wait: below prior duration 0 gaps 0 frames, at least prior duration 0 gaps 0 frames, unavailable 2 gaps 768 frames\n",
            "system raw gap stream pauses: 0 of 6 gaps\n",
            "system raw gap peak relative wait: index 1, measured 4 gaps, 2666667 ns, prior 128 frames, width 128 frames\n"
        )
    );
}

#[test]
fn relative_peak_preserves_the_raw_index_across_omissions_and_equal_ratios() {
    let mut summary = Summary::default();
    for _ in 0..64 {
        summary.observe(512, 512, sample(10_000_000, 10_000_000), None, None);
    }
    summary.observe(128, 128, None, None, None);
    summary.observe(128, 256, sample(3_000_000, 3_000_000), None, None);
    summary.observe(256, 512, sample(6_000_000, 6_000_000), None, None);
    let mut out = Vec::new();
    summary.write(&mut out, "microphone", 67).unwrap();
    assert!(String::from_utf8(out).unwrap().ends_with(
        "microphone raw gap peak relative wait: index 65, measured 66 gaps, 3000000 ns, prior 128 frames, width 256 frames\n"
    ));
}

#[test]
fn relative_peak_distinguishes_a_measured_zero_from_unavailable() {
    let mut summary = Summary::default();
    summary.observe(128, 128, None, None, None);
    summary.observe(0, 128, sample(1, 1), None, None);
    assert!(summary.peak.is_none());
    summary.observe(128, 128, sample(0, 0), None, None);
    let peak = summary.peak.unwrap();
    assert_eq!((peak.index, peak.wait_ns), (2, 0));
}

#[test]
fn raw_wait_preserves_wide_totals_and_compares_without_overflow() {
    let mut summary = Summary::default();
    summary.observe(u64::MAX, u64::MAX, sample(u64::MAX, u64::MAX), None, None);
    summary.observe(1, u64::MAX, sample(1, 1), None, None);
    assert_eq!(summary.below.frames, 2 * u128::from(u64::MAX));
    assert_eq!(summary.below.gaps, 2);
}

#[test]
fn stream_markers_survive_the_trace_limit_without_wait_samples() {
    let mut summary = Summary::default();
    for index in 0..67 {
        let end = matches!(index, 0 | 64 | 66).then_some(960);
        summary.observe(128, 480, None, end, None);
    }
    let mut out = Vec::new();
    summary.write(&mut out, "system", 64).unwrap();
    summary.write_fallback(&mut out, "system", 64).unwrap();
    assert!(out.is_empty());
    summary.write(&mut out, "system", 67).unwrap();
    summary.write_fallback(&mut out, "system", 67).unwrap();
    let text = String::from_utf8(out).unwrap();
    assert!(text.contains("system raw gap stream pauses: 3 of 67 gaps"));
    assert!(text.contains("returning packet at 3 of 67 raw timestamp gaps"));
    assert!(!text.contains("missing frames"));
}

#[test]
fn last_paused_return_uses_delivery_order_and_requires_full_mix_bounds() {
    let mut summary = Summary::default();
    for _ in 0..64 {
        summary.observe(128, 128, None, None, None);
    }
    summary.observe(128, 480, None, Some(9000), None);
    summary.observe(128, 640, None, Some(1600), None);
    summary.observe(128, 512, None, None, None);
    let hint = |gaps, origin, expected| {
        let mut out = Vec::new();
        summary
            .write_last_pause(&mut out, "Microphone", gaps, origin, expected)
            .unwrap();
        String::from_utf8(out).unwrap()
    };
    assert_eq!(
        hint(67, Some(480), 1120),
        "Microphone last pause-marked raw gap 65 starts 480 frames (10 ms) from mix start, width 640 frames. Verify in playback.\n"
    );
    assert!(hint(67, Some(960), 640).contains("starts 0 frames"));
    assert!(hint(67, Some(961), 640).is_empty());
    assert!(hint(67, Some(480), 1119).is_empty());
    assert!(hint(67, Some(u64::MAX), u64::MAX).is_empty());
    assert!(hint(67, None, 1120).is_empty());
    assert!(hint(66, Some(480), 1120).is_empty());
}

#[test]
fn later_raw_gaps_keep_only_the_latest_timing_until_another_pause() {
    let mut summary = Summary::default();
    let hint = |s: &Summary, gaps| {
        let mut out = Vec::new();
        s.write_fallback(&mut out, "System audio", gaps).unwrap();
        String::from_utf8(out).unwrap()
    };
    for _ in 0..64 {
        summary.observe(512, 512, None, None, None);
    }
    assert!(!hint(&summary, 64).contains("Latest gap"));
    summary.observe(512, 1024, None, Some(48000), None);
    assert!(!hint(&summary, 65).contains("Latest gap"));
    summary.observe(512, 2048, sample(9000, 50_000), None, None);
    summary.observe(512, 4096, sample(0, 95_000_000), None, None);
    let text = hint(&summary, 67);
    assert!(text.contains("2 more raw timestamp gaps after the last stream pause marker."));
    assert!(text.contains("Latest gap 66 spans 4096 frames, dispatch 95000000 ns"));
    assert!(text.contains("runnable wait 0 ns."));
    assert!(hint(&summary, 66).is_empty());
    summary.observe(512, 512, None, None, None);
    let text = hint(&summary, 68);
    assert!(text.contains("Latest gap 67 spans 512 frames, dispatch timing unavailable."));
    assert!(!text.contains("95000000 ns"));
    summary.observe(512, 1024, None, Some(8000), None);
    assert!(!hint(&summary, 69).contains("Latest gap"));
}
