//! Compare the driver, monotonic cycle and delay-adjusted timestamps
//! only in terms of elapsed 48 kHz frames. Their origins may differ.
mod handoff;
mod raw_wait;
mod ready_pairs;
mod recording_wait;
mod rejections;
pub(super) use recording_wait::recording_waits;
mod sizes;
#[cfg(feature = "linux-wait-trace")]
mod steady_wait;
mod tail;
use std::collections::VecDeque;
use std::time::{Duration, Instant};
use studio_core::audio::{ClockedInput, LateFrames, TIMESTAMP_TOLERANCE};
use studio_platform::linux::audio::{
    DispatchKey, DispatchSample, DispatchTiming, EmptySpan, GapReasons, GraphTime, NativePollTiming,
    Packet, QueueDepth,
};

const MAX_GAPS: usize = 64;

#[derive(Clone, Copy, Default)]
struct QueueSnapshot {
    available: u32,
    depth: QueueDepth,
}

impl std::fmt::Display for QueueSnapshot {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(
            f,
            "{}/{}/{}/{}",
            self.available,
            self.depth.queued_buffers,
            self.depth.queued_size,
            self.depth.buffered_frames
        )
    }
}

#[derive(Clone, Copy, Default)]
struct Native {
    queue: QueueSnapshot,
    reasons: GapReasons,
    empty_span: EmptySpan,
}

#[derive(Clone, Copy)]
pub(super) struct DeliveryClock {
    pub(super) graph: GraphTime,
    dispatch: Instant,
    queued: i128,
}

impl DeliveryClock {
    pub(super) fn relative_to(self, prior: Self) -> crate::RepeatDispatch {
        crate::RepeatDispatch {
            same_dispatch: self.dispatch == prior.dispatch,
            queue_change: self.queued - prior.queued,
        }
    }
}

#[derive(Clone, Copy)]
struct Boundary {
    native: Native,
    graph: GraphTime,
    first: u64,
    frames: u64,
    dequeued: Instant,
    requeued: Instant,
    dispatch: Instant,
    scheduler: Option<DispatchSample>,
    delivered: Instant,
}

// Only the following packet's skipped buffers belong to this gap. Offset
// zero is the first expected sample after the preceding packet.
fn write_empty_span(
    out: &mut impl std::io::Write,
    span: EmptySpan,
    first_missing: u64,
) -> std::io::Result<()> {
    let state = match span {
        EmptySpan::None => "none",
        EmptySpan::Untraced => "untraced",
        EmptySpan::Corrupt => "corrupt",
        EmptySpan::Layout => "layout",
        EmptySpan::Clock => "clock",
        EmptySpan::Disjoint => "disjoint",
        EmptySpan::Positioned {
            first,
            frames,
            chunks,
        } => {
            let offset = i128::from(first) - i128::from(first_missing);
            return writeln!(out, "{chunks} chunks {frames} frames at {offset}");
        }
    };
    writeln!(out, "{state}")
}

struct Handoff {
    hold: Duration,
    producer: Duration,
    consumer: Duration,
}

impl Boundary {
    fn scheduler_since(&self, prior: &Boundary) -> Option<DispatchTiming> {
        if self.dispatch <= prior.dispatch {
            return None;
        }
        self.scheduler?.since(prior.scheduler?)
    }

    fn poll_since(&self, prior: &Boundary) -> Option<NativePollTiming> {
        if self.dispatch <= prior.dispatch {
            return None;
        }
        self.scheduler?
            .poll_since(prior.scheduler?, prior.dispatch, self.dequeued)
    }

    fn handoff(&self) -> Handoff {
        Handoff {
            hold: self.requeued.duration_since(self.dequeued),
            producer: self.dispatch.duration_since(self.requeued),
            consumer: self.delivered.duration_since(self.dispatch),
        }
    }
}

/// Poll activity between consecutive raw deliveries on one input. The
/// audio clock used for alignment can advance on the other input.
#[derive(Default)]
struct VideoWindow {
    polls: u64,
    pictures: u64,
    last: Option<Picture>,
}

struct Picture {
    poll: Instant,
    video: u64,
    audio: u64,
}

// Only corrected positions that arrived in this push. These may precede
// or follow the raw gap and are never added to its missing-frame count.
#[derive(Clone, Copy)]
struct LatePacket {
    accepted: bool,
    counts: LateFrames,
}

impl std::fmt::Display for LatePacket {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(
            f,
            "{} [{}, {}, {}]",
            if self.accepted {
                "accepted"
            } else {
                "rejected"
            },
            self.counts.within_10ms,
            self.counts.through_50ms,
            self.counts.through_200ms
        )
    }
}

#[derive(Clone, Copy)]
struct RecoveryRead {
    first: u64,
    due: Instant,
    read: Instant,
}

struct Predecessor {
    frames: u64,
    offset: i128,
    cycle_step: i128,
    elapsed: Duration,
    delivery: Duration,
    driver: Option<u64>,
    wait_ns: Option<u64>,
}

struct Successor {
    accepted: Option<bool>,
    dispatch: Option<DeliveryTiming>,
    frames: u64,
    offset: i128,
    cycle_step: i128,
    driver: Option<u64>,
}

struct Interval {
    accepted: Option<bool>,
    successor: Option<Successor>,
    next_depth: Option<Native>,
    predecessor: Option<Predecessor>,
    recovery: Option<RecoveryRead>,
    late: Option<[LatePacket; 2]>,
    following_late: Option<LatePacket>,
    late_prefix: Option<studio_core::audio::LatePrefix>,
    prefix_read: Option<RecoveryRead>,
    // Zero-based delivery index immediately after the gap.
    packet: u64,
    driver: Option<u64>,
    native: [Native; 2],
    video: VideoWindow,
    before: u64,
    after: u64,
    first_missing: u64,
    missing: u64,
    dispatch: [Instant; 2],
    history_keys: Option<[DispatchKey; 2]>,
    prior_delivery: Instant,
    prior: Handoff,
    next: Handoff,
    after_return: Duration,
    prior_frames: u64,
    scheduler: Option<DispatchTiming>,
    worker_cpu: Option<(Duration, [Duration; 2])>,
    native_poll: Option<NativePollTiming>,
}

fn relative_ns(at: Instant, origin: Instant) -> i128 {
    if at >= origin {
        at.duration_since(origin).as_nanos() as i128
    } else {
        -(origin.duration_since(at).as_nanos() as i128)
    }
}

impl Interval {
    fn position(&self, origin: u64) -> i128 {
        i128::from(self.first_missing) - i128::from(origin)
    }
}

// Bounds relative to the preceding return let the reader check that both
// samples were taken between native buffer return and queue dispatch.
struct DeliveryTiming {
    prior_producer: Duration,
    next_return: Duration,
    next_dispatch: Duration,
    timing: DispatchTiming,
}

impl DeliveryTiming {
    fn between(prior: &Boundary, next: &Boundary) -> Option<Self> {
        Some(Self {
            timing: next.scheduler_since(prior)?,
            prior_producer: prior.dispatch.duration_since(prior.requeued),
            next_return: next.requeued.duration_since(prior.requeued),
            next_dispatch: next.dispatch.duration_since(prior.requeued),
        })
    }
}

// Linux Instant and PipeWire use CLOCK_MONOTONIC. Bracket each clock read at
// report time, outside the worker. Keep both limits in case we were preempted.
struct ClockAnchor {
    before: Instant,
    ns: u64,
    after: Instant,
}

impl ClockAnchor {
    // The first call may include lazy initialization. Use the narrowest
    // measured bracket, preserving its own limits even on a busy machine.
    fn narrowest(reads: [Self; 3]) -> Self {
        reads
            .into_iter()
            .min_by_key(|read| read.after - read.before)
            .unwrap()
    }

    fn read() -> Self {
        Self {
            before: Instant::now(),
            ns: GraphTime::monotonic_ns(),
            after: Instant::now(),
        }
    }

    // The profiler can reconstruct this same rounded reference from the
    // printed cycle, then compare the bounds with its unrounded signal.
    fn offset(&self, entry: Instant, cycle: u64) -> (i128, i128) {
        let rate = i128::from(studio_media::SAMPLE_RATE);
        let reference = (i128::from(cycle) * 1_000_000_000 + rate / 2) / rate;
        let base = i128::from(self.ns) - reference;
        (
            base + relative_ns(entry, self.after),
            base + relative_ns(entry, self.before),
        )
    }
}

fn write_native_poll(
    out: &mut impl std::io::Write,
    timing: Option<&NativePollTiming>,
    dispatch: Instant,
    cycle: u64,
    anchor: &ClockAnchor,
) -> std::io::Result<()> {
    match timing {
        Some(poll) => {
            write!(
                out,
                "{} intervening, before final poll {} ns, until dequeue {} ns, intervening time ",
                poll.intervening_polls,
                poll.before_final_poll.as_nanos(),
                poll.until_dequeue.as_nanos(),
            )?;
            match poll.intervening_time {
                Some(time) => write!(out, "{} ns", time.as_nanos())?,
                None => write!(out, "unavailable")?,
            }
            if let Some(work) = poll.intervening_work {
                write!(
                    out,
                    ", intervening work {} callbacks {} timeouts {} ns CPU (callback polls {} ns, timeout polls {} ns), elapsed callback polls {} ns (before first {} ns), timeout polls {} ns, interrupted {}",
                    work.with_callback,
                    work.timeouts,
                    work.cpu_ns,
                    work.callback_poll_cpu_ns,
                    work.timeout_cpu_ns,
                    work.callback_poll_ns,
                    work.before_callback_ns,
                    work.timeout_ns,
                    work.interrupted
                )?;
                if let Some(skips) = work.callback_skips() {
                    write!(out, ", route callbacks")?;
                    for skip in skips {
                        write!(out, " {skip}")?;
                    }
                    #[cfg(feature = "linux-wait-trace")]
                    if let Some((index, lead)) = work.last_route_entry {
                        write!(
                            out,
                            ", last route entry {lead} ns before final poll at index {index}"
                        )?;
                    }
                }
                if let Some([[a, b], [c, d], [e, f]]) = work.spa_wall_ns() {
                    write!(
                        out,
                        ", intervening SPA before/wait {a}/{b} {c}/{d} {e}/{f} ns"
                    )?;
                }
            }
            write!(out, ", first callback ")?;
            match poll.until_first_process {
                Some(elapsed) => {
                    // Both durations are differences of ordered Instants.
                    let entry = dispatch + poll.before_final_poll + elapsed;
                    let (low, high) = anchor.offset(entry, cycle);
                    write!(
                        out,
                        "{} ns, callback relative to cycle {low} to {high} ns, input after first ",
                        elapsed.as_nanos()
                    )?;
                    match poll.input_after_first {
                        Some(delay) => write!(out, "{} ns", delay.as_nanos())?,
                        None => write!(out, "unavailable")?,
                    }
                    write!(out, ", CPU before callback ")?;
                    match poll.first_process_cpu {
                        Some(cpu) => write!(out, "{} ns", cpu.as_nanos())?,
                        None => write!(out, "unavailable")?,
                    }
                    if let Some(phases) = poll.phases {
                        let [before, wait, after] = phases.wall_ns;
                        write!(
                            out,
                            ", SPA before/wait/after {before}/{wait}/{after} ns, CPU "
                        )?;
                        match (phases.cpu_ns, phases.wait_cpu_ns) {
                            (Some([a, b, c]), _) => write!(out, "{a}/{b}/{c} ns")?,
                            (None, Some(cpu)) => write!(out, "wait only {cpu} ns")?,
                            (None, None) => write!(out, "unavailable")?,
                        }
                        write!(out, ", poll request {} ms", poll.poll_request_ms)?;
                    }
                    writeln!(out)?;
                }
                None => writeln!(out, "unavailable")?,
            }
        }
        None => writeln!(out, "unavailable")?,
    }
    Ok(())
}

// The clock anchor already brackets the Instant conversion. A graph clock
// was also rounded to 48 kHz frames and then back to whole nanoseconds.
fn wait_cycle_position((low, high): (i128, i128), wait_ns: u32) -> &'static str {
    const ERROR: i128 = 10_418;
    let wait = i128::from(wait_ns);
    if high < -ERROR {
        "after"
    } else if low - wait > ERROR {
        "before"
    } else if low > ERROR && high - wait < -ERROR {
        "inside"
    } else {
        "uncertain"
    }
}

fn write_wait_cycle(
    out: &mut impl std::io::Write,
    name: &str,
    index: usize,
    interval: &Interval,
    anchor: &ClockAnchor,
) -> std::io::Result<()> {
    if let Some(poll) = interval.native_poll
        && let Some(phases) = poll.phases
        && let Some((wait, tail)) = recording_wait::final_event_ns(&poll)
    {
        let start = interval.dispatch[0] + poll.before_final_poll;
        let [before, _, _] = phases.wall_ns;
        let exit = start + Duration::from_nanos(u64::from(before) + u64::from(wait));
        let (low, high) = anchor.offset(exit, interval.after);
        let position = wait_cycle_position((low, high), wait);
        writeln!(
            out,
            "{name} gap event wait: {index} exit {low} to {high} ns from cycle, cycle {position} wait, {tail} ns to dequeue"
        )?;
    }
    Ok(())
}

fn write_dispatch(
    out: &mut impl std::io::Write,
    sample: Option<&DeliveryTiming>,
) -> std::io::Result<()> {
    if let Some(bounds) = sample {
        write!(
            out,
            "prior producer {} ns, next return {} ns, next dispatch {} ns, ",
            bounds.prior_producer.as_nanos(),
            bounds.next_return.as_nanos(),
            bounds.next_dispatch.as_nanos()
        )?;
    }
    write_scheduler(out, sample.map(|s| s.timing))
}

fn write_scheduler(
    out: &mut impl std::io::Write,
    timing: Option<DispatchTiming>,
) -> std::io::Result<()> {
    if let Some(timing) = timing {
        writeln!(
            out,
            "elapsed {} ns, CPU {} ns, runnable wait {} ns, timeslices {}",
            timing.elapsed.as_nanos(),
            timing.runtime_ns,
            timing.runnable_wait_ns,
            timing.timeslices
        )
    } else {
        writeln!(out, "unavailable")
    }
}

// A continuous timestamp does not guarantee a nonzero payload. Only the
// private diagnostic records positions, never PCM or partial sample values.
struct ZeroPacket {
    dispatch: Option<DeliveryTiming>,
    sequence: u64,
    cycle: u64,
    previous: Option<(u64, i128)>,
    next: Option<(u64, i128)>,
    first: u64,
    frames: usize,
    channels: u8,
}

impl ZeroPacket {
    fn cycles(&self) -> String {
        let neighbor = |value: Option<(u64, i128)>| match value {
            Some((cycle, offset)) => format!("{cycle} offset {offset}"),
            None => "none".to_owned(),
        };
        format!(
            "packet {} cycle {}, previous {}, next {}",
            self.sequence,
            self.cycle,
            neighbor(self.previous),
            neighbor(self.next)
        )
    }
}

// Keep the first and last zero-channel packets intact. When the trace
// fills, sample the packets leaving the tail over a longer time span.
// All three regions stay in delivery order, even across clock resets.
const ZERO_EDGE: usize = 16;
const ZERO_HISTORY: usize = MAX_GAPS - 2 * ZERO_EDGE;
const ZERO_STRIDE: u64 = 8;

// The probe fixture keeps only fields used by the pre-gain reading.
struct ZeroRun {
    sequence: u64,
    first: u64,
    packets: u64,
    frames: u64,
    channels: u8,
    mixed: [u64; 5],
}

#[derive(Default)]
struct ZeroTrace {
    runs: Vec<ZeroRun>,
    read_through: u64,
    first: Vec<ZeroPacket>,
    history: VecDeque<ZeroPacket>,
    last: VecDeque<ZeroPacket>,
    omitted: u64,
}

impl ZeroTrace {
    fn enabled() -> Self {
        Self {
            runs: Vec::with_capacity(MAX_GAPS),
            read_through: 0,
            first: Vec::with_capacity(ZERO_EDGE),
            history: VecDeque::with_capacity(ZERO_HISTORY),
            last: VecDeque::with_capacity(ZERO_EDGE),
            omitted: 0,
        }
    }

    fn push(&mut self, packet: ZeroPacket) {
        if self.first.len() < ZERO_EDGE {
            self.first.push(packet);
            return;
        }
        if self.last.len() == ZERO_EDGE {
            let outgoing = self.last.pop_front().unwrap();
            if self.history.len() < ZERO_HISTORY {
                self.history.push_back(outgoing);
            } else {
                self.omitted += 1;
                if self.omitted.is_multiple_of(ZERO_STRIDE) {
                    self.history.pop_front();
                    self.history.push_back(outgoing);
                }
            }
        }
        self.last.push_back(packet);
    }

    fn accept(&mut self, sequence: u64) {
        let Some(packet) = self.last.back().or_else(|| self.first.last()) else {
            return;
        };
        if packet.sequence != sequence {
            return;
        }
        if let Some(run) = self.runs.last_mut()
            && run.sequence + run.packets == sequence
            && run.channels == packet.channels
            && run.first.checked_add(run.frames) == Some(packet.first)
        {
            run.frames += packet.frames as u64;
            run.packets += 1;
        } else if self.runs.len() < MAX_GAPS {
            self.runs.push(ZeroRun {
                sequence,
                first: packet.first,
                packets: 1,
                frames: packet.frames as u64,
                channels: packet.channels,
                mixed: [0; 5],
            });
        }
    }

    fn last_mut(&mut self) -> Option<&mut ZeroPacket> {
        self.last.back_mut().or_else(|| self.first.last_mut())
    }

    fn iter(&self) -> impl Iterator<Item = &ZeroPacket> {
        self.first.iter().chain(&self.history).chain(&self.last)
    }

    fn len(&self) -> usize {
        self.first.len() + self.history.len() + self.last.len()
    }

    #[cfg(test)]
    fn capacity(&self) -> usize {
        self.first.capacity() + self.history.capacity() + self.last.capacity()
    }
}

// Sample contiguous deliveries independently of profiler activity. Keep
// the cap separate so a long run of silence cannot displace controls.
struct ControlPair {
    dispatch: Option<DeliveryTiming>,
    sequence: u64,
    first: u64,
    frames: usize,
    before: u64,
    after: u64,
}

struct FirstZero {
    accepted: Option<bool>,
    next: u64,
    end: u64,
    read: crate::ZeroReturnRead,
}

impl FirstZero {
    fn observe(
        &mut self,
        first: u64,
        pcm: &studio_core::audio::MixBlock,
        coverage: &studio_core::audio::BlockCoverage,
    ) {
        // Playout advances monotonically. Never backfill an earlier read
        // or charge a repeated block twice after a retry.
        let start = first.max(self.next);
        let end = self.end.min(first.saturating_add(pcm.len() as u64));
        self.next = self.next.max(end);
        if start >= end {
            return;
        }
        let span = (start - first) as usize..(end - first) as usize;
        let missing = coverage
            .missing_offsets()
            .filter(|n| span.contains(n))
            .count() as u64;
        let signal = pcm[span].iter().filter(|p| **p != [0.0; 2]).count() as u64;
        // ClockedInput zero-fills holes. Only count received zeros here.
        self.read.zero += end - start - signal - missing;
        self.read.signal += signal;
        self.read.missing += missing;
        self.read.unchecked -= end - start;
    }
}

#[derive(Default)]
pub(super) struct Stats {
    controls: Vec<ControlPair>,
    omitted_controls: u64,
    previous_nonzero: bool,
    zero_packets: ZeroTrace,
    trace: Option<Vec<Interval>>,
    tone_tail: Option<tail::Tail>,
    ready_pairs: Option<Box<ready_pairs::Summary>>,
    #[cfg(feature = "linux-wait-trace")]
    steady_wait: steady_wait::Trace,
    size_trace: sizes::Trace,
    prior_late: Option<(u64, LatePacket)>,
    last_fetch: Option<RecoveryRead>,
    rejections: rejections::Trace,
    first_delivery: Option<Instant>,
    first_packet_frames: u64,
    preceding_edge: Option<Predecessor>,
    previous: Option<Boundary>,
    pending_video: VideoWindow,
    total_hold: Duration,
    peak_hold: Duration,
    packets: u64,
    comparable: u64,
    driver_jumps: u64,
    driver_with_gap: u64,
    driver_matches: u64,
    gap_runs: u64,
    current_gap_run: u64,
    longest_gap_run: u64,
    gap_packets: crate::GapPackets,
    raw_wait: raw_wait::Summary,
    unmarked: u64,
    unmarked_gap_frames: u128,
    widest_unmarked_frames: u64,
    pause_marked: u64,
    empty_marked: u64,
    empty_zero_returns: u64,
    empty_zero_return_frames: u128,
    first_zero: Option<FirstZero>,
    pause_gap_frames: u128,
    pause_empty_marked: u64,
    pause_empty_positioned: u128,
    pause_empty_overlap: u128,
    unmapped: u64,
    cycle_matches: u64,
    first: Option<Gap>,
    widest: Option<Gap>,
}

#[derive(Clone, Copy, Debug, PartialEq)]
struct Gap {
    length: u64,
    driver: Option<u64>,
    cycle: i128,
    timestamp: u64,
}

#[derive(Debug, PartialEq, Eq)]
pub(super) struct SilentReturn {
    pub gap: usize,
    pub side: &'static str,
    pub packets: u64,
    pub frames: u64,
}

// Only relative times leave the process. A consumer can finish a queued
// delivery after a failed worker has stopped, so preserve signed offsets.
pub(super) fn interrupted_stop(
    inputs: [&Stats; 2],
    stopped: Option<Instant>,
    noticed: Instant,
) -> Option<String> {
    let stop = stopped?;
    let offsets = |stats: &Stats| {
        let packet = stats.previous.as_ref()?;
        if packet.dispatch > packet.delivered || packet.delivered > noticed {
            return None;
        }
        Some((
            stop.checked_duration_since(packet.dispatch)?.as_nanos(),
            stats.delivery_to_stop_ns(stop)?,
        ))
    };
    let (system, left) = offsets(inputs[0])?;
    let (mic, right) = offsets(inputs[1])?;
    let error = relative_ns(stop, noticed);
    Some(format!(
        "Interrupted dispatch stop: error to stop {error} ns, system dispatch to stop {system} ns, delivery to stop {left} ns, microphone dispatch to stop {mic} ns, delivery to stop {right} ns"
    ))
}

#[test]
fn interrupted_stop_preserves_late_delivery_and_worker_exit_order() {
    let mut stats = Stats::default();
    let stop = Instant::now();
    let at = |ns| stop + Duration::from_nanos(ns);
    assert!(interrupted_stop([&stats; 2], Some(stop), stop).is_none());
    let graph = GraphTime {
        cycle: 0,
        ticks: 0,
        rate: (1, 48_000),
    };
    let mut packet = Stats::test_boundary(graph, 0, 480);
    packet.dispatch = at(2);
    packet.delivered = at(7);
    stats.previous = Some(packet);
    assert_eq!(
        interrupted_stop([&stats; 2], Some(at(5)), at(10)).unwrap(),
        "Interrupted dispatch stop: error to stop -5 ns, system dispatch to stop 3 ns, delivery to stop -2 ns, microphone dispatch to stop 3 ns, delivery to stop -2 ns"
    );
    assert!(
        interrupted_stop([&stats; 2], Some(at(7)), at(7))
            .unwrap()
            .contains("delivery to stop 0 ns")
    );
    assert!(interrupted_stop([&stats; 2], None, at(7)).is_none());
    assert!(interrupted_stop([&stats; 2], Some(at(1)), at(10)).is_none());
    assert!(interrupted_stop([&stats; 2], Some(at(10)), at(6)).is_none());
}

impl Stats {
    /// Called once per forward gap with an EMPTY marker. Use raw stream
    /// coordinates before resampling, including when no trace is retained.
    fn observe_empty_span(
        &mut self,
        first: u64,
        missing: u64,
        span: EmptySpan,
        paused: bool,
    ) -> Option<u64> {
        self.pause_empty_marked += u64::from(paused);
        let EmptySpan::Positioned {
            first: at, frames, ..
        } = span
        else {
            return None;
        };
        let left = (first - missing).max(at);
        let right = first.min(at.saturating_add(frames));
        let overlap = right.saturating_sub(left);
        if paused {
            self.pause_empty_positioned += u128::from(missing);
            self.pause_empty_overlap += u128::from(overlap);
        }
        Some(overlap)
    }

    pub(super) fn snapshot(&self) -> crate::GraphGaps {
        crate::GraphGaps {
            packet_endpoints: self
                .previous
                .map(|last| [self.first_packet_frames, last.frames]),
            gap_runs: self.gap_runs,
            longest_gap_run: self.longest_gap_run,
            gap_packets: self.gap_packets,
            driver_matches: self.driver_matches,
            unmarked: self.unmarked,
            unmarked_gap_frames: self.unmarked_gap_frames,
            widest_unmarked_frames: self.widest_unmarked_frames,
            pause_marked: self.pause_marked,
            empty_marked: self.empty_marked,
            empty_zero_returns: self.empty_zero_returns,
            empty_zero_return_frames: self.empty_zero_return_frames,
            first_empty_zero_read: self.first_zero.as_ref().map(|v| v.read),
            first_empty_zero_accepted: self.first_zero.as_ref().and_then(|v| v.accepted),
            pause_gap_frames: self.pause_gap_frames,
            pause_empty_marked: self.pause_empty_marked,
            pause_empty_positioned: self.pause_empty_positioned,
            pause_empty_overlap: self.pause_empty_overlap,
            unmapped: self.unmapped,
        }
    }

    /// Only the next delivery describes skipped buffers. Use the first
    /// widest interval, even if a later reset reuses the same positions.
    pub(super) fn widest_empty_overlap(
        &self,
        gaps: u64,
        raw: std::ops::Range<u64>,
        mix: std::ops::Range<u64>,
    ) -> Option<(u64, u64)> {
        let trace = self.trace.as_ref()?;
        if trace.len() as u64 != gaps {
            return None;
        }
        let width = raw.end.checked_sub(raw.start)?;
        let gap = trace.iter().find(|gap| gap.missing == width)?;
        let next = gap.native[1];
        if gap.first_missing != raw.start || !next.reasons.has_empty_chunk() {
            return None;
        }
        let EmptySpan::Positioned { first, frames, .. } = next.empty_span else {
            return None;
        };
        let left = raw.start.max(first);
        let right = raw.end.min(first.saturating_add(frames));
        Some((
            right.saturating_sub(left),
            right.min(mix.end).saturating_sub(left.max(mix.start)),
        ))
    }

    // An omitted interval could overlap the same sample after a reset.
    pub(super) fn pulse_gaps(
        &self,
        origin: u64,
        expected: u64,
    ) -> Option<impl Iterator<Item = super::pulse_loss::Gap> + '_> {
        let trace = self.trace.as_ref()?;
        if trace.len() as u64 != expected {
            return None;
        }
        Some(trace.iter().map(move |gap| super::pulse_loss::Gap {
            start: gap.position(origin),
            frames: gap.missing,
            wait_ns: gap.scheduler.map(|s| s.runnable_wait_ns),
        }))
    }

    /// Keep every trace index, including intervals without two scheduler samples.
    pub(super) fn gap_waits(&self) -> Option<impl Iterator<Item = (u64, Option<u64>)> + '_> {
        let trace = self.trace.as_ref()?;
        Some(
            trace
                .iter()
                .map(|gap| (gap.prior_frames, gap.scheduler.map(|s| s.runnable_wait_ns))),
        )
    }

    /// Join the two bounded traces after capture. A packet can share its
    /// timestamp with an earlier delivery after a clock reset.
    pub(super) fn silent_returns(&self) -> impl Iterator<Item = (usize, u8, Option<bool>)> + '_ {
        let mut zeros = self.zero_packets.iter().peekable();
        self.trace
            .iter()
            .flatten()
            .enumerate()
            .filter_map(move |(i, gap)| {
                while zeros.next_if(|p| p.sequence < gap.packet).is_some() {}
                let packet = zeros.next_if(|p| p.sequence == gap.packet)?;
                let accepted = gap.late.map(|[_, next]| next.accepted);
                Some((i, packet.channels, accepted))
            })
    }

    /// A missing zero entry only establishes a two-sided successor when
    /// the zero trace is complete. Match by delivery order across resets.
    pub(super) fn longest_silent_return(&self) -> Option<SilentReturn> {
        if self.zero_packets.omitted != 0 {
            return None;
        }
        let mut best: Option<SilentReturn> = None;
        let mut zeros = self.zero_packets.iter().peekable();
        for (gap, interval) in self.trace.as_ref()?.iter().enumerate() {
            while zeros.next_if(|p| p.sequence < interval.packet).is_some() {}
            let Some(first) = zeros.next_if(|p| p.sequence == interval.packet) else {
                continue;
            };
            let side = match first.channels {
                1 => "left",
                2 => "right",
                _ => continue,
            };
            let mut last = first;
            let mut frames = first.frames as u64;
            while let Some((_, 0)) = last.next {
                let next = last.sequence.checked_add(1)?;
                let Some(packet) = zeros.next_if(|p| p.sequence == next) else {
                    if best.as_ref().is_none_or(|b| frames > b.frames) {
                        best = Some(SilentReturn {
                            gap,
                            side,
                            packets: next - first.sequence,
                            frames,
                        });
                    }
                    break;
                };
                if packet.channels != first.channels {
                    break;
                }
                frames = frames.checked_add(packet.frames as u64)?;
                last = packet;
            }
        }
        best
    }

    /// Compare only an exact, fully accepted run. A timestamp reset can
    /// replace samples at these positions without changing raw delivery order.
    pub(super) fn silent_return_read(&self, span: &SilentReturn) -> Option<[u64; 6]> {
        let sequence = self.trace.as_ref()?.get(span.gap)?.packet;
        let run = self
            .zero_packets
            .runs
            .iter()
            .find(|run| run.sequence == sequence)?;
        if run.packets != span.packets || run.frames != span.frames {
            return None;
        }
        let [neither, left, right, both, missing] = run.mixed;
        let unchecked = run.frames.checked_sub(run.mixed.iter().sum())?;
        Some([neither, left, right, both, missing, unchecked])
    }

    pub(super) fn late_snapshot(&self, buffer: &ClockedInput) -> Option<LateFrames> {
        self.trace.as_ref().map(|_| buffer.late_frames())
    }

    pub(super) fn observe_prefix(&mut self, sequence: u64, prefix: studio_core::audio::LatePrefix) {
        // A contiguous delivery or a gap beyond the trace budget must
        // never update the last retained return.
        if let Some(gap) = self.trace.as_mut().and_then(|rows| rows.last_mut())
            && gap.packet == sequence
        {
            gap.late_prefix = Some(prefix);
            gap.prefix_read = self.last_fetch.filter(|fetch| {
                fetch.first < prefix.end
                    && fetch.first.checked_add(studio_core::audio::FRAMES as u64)
                        == Some(prefix.cursor)
            });
        }
    }

    pub(super) fn observe_late(
        &mut self,
        sequence: u64,
        accepted: bool,
        before: LateFrames,
        after: LateFrames,
    ) {
        let current = LatePacket {
            accepted,
            counts: LateFrames {
                within_10ms: after.within_10ms - before.within_10ms,
                through_50ms: after.through_50ms - before.through_50ms,
                through_200ms: after.through_200ms - before.through_200ms,
            },
        };
        let prior = self.prior_late.replace((sequence, current));
        let Some(trace) = &mut self.trace else {
            return;
        };
        if let Some(edge) = &self.previous
            && self.packets.checked_sub(1) == Some(sequence)
        {
            self.rejections.observe(sequence, accepted, edge);
        }
        // On consecutive jumps the same push can complete the latest pair
        // and follow the preceding one. At capacity only the latter remains.
        for gap in trace.iter_mut().rev().take(2) {
            if gap.packet == sequence {
                gap.accepted = Some(accepted);
                if let Some((index, prior)) = prior
                    && sequence.checked_sub(1) == Some(index)
                {
                    gap.late = Some([prior, current]);
                }
            } else if gap.packet.checked_add(1) == Some(sequence) {
                gap.following_late = Some(current);
                if let Some(edge) = gap.successor.as_mut() {
                    edge.accepted = Some(accepted);
                }
            }
        }
    }

    pub(super) fn deliveries(&self) -> Option<[Instant; 2]> {
        Some([self.first_delivery?, self.previous.as_ref()?.delivered])
    }

    pub(super) fn delivery_to_stop_ns(&self, stop: Instant) -> Option<i128> {
        let packet = self.previous.as_ref()?;
        (packet.dispatch <= stop && packet.dispatch <= packet.delivered)
            .then(|| relative_ns(stop, packet.delivered))
    }

    pub(super) fn interrupted_waits(&self, gaps: u64) -> Option<String> {
        self.ready_pairs.as_ref()?.interrupted(self.packets, gaps)
    }

    pub(super) fn enable_trace(&mut self) {
        self.tone_tail = None;
        self.prior_late = None;
        self.last_fetch = None;
        self.trace = Some(Vec::with_capacity(MAX_GAPS));
        self.ready_pairs = Some(Box::default());
        #[cfg(feature = "linux-wait-trace")]
        {
            self.steady_wait = steady_wait::Trace::enabled();
        }
        self.raw_wait = raw_wait::Summary::default();
        self.rejections = rejections::Trace::enabled();
        self.size_trace = sizes::Trace::enabled();
        self.zero_packets = ZeroTrace::enabled();
        self.controls = Vec::with_capacity(MAX_GAPS);
    }

    pub(super) fn accept_clock(&mut self, sequence: u64) {
        if self.trace.is_some() {
            self.zero_packets.accept(sequence);
        }
    }

    pub(super) fn tracing(&self) -> bool {
        self.trace.is_some()
    }

    // Compare the raw post-gap position with the first actual fetch of
    // its mix block. Acceptance and mixer coverage are checked separately.
    pub(super) fn recovery_read(&mut self, first: u64, due: Instant, read: Instant) {
        let Some(trace) = &mut self.trace else {
            return;
        };
        // The gap is not yet in the trace when its return packet misses
        // this fetch. Keep the same pre-read timestamp for that case.
        self.last_fetch = Some(RecoveryRead { first, due, read });
        for gap in trace {
            let position = gap.first_missing + gap.missing;
            if gap.recovery.is_none()
                && position >= first
                && position - first < studio_core::audio::FRAMES as u64
            {
                gap.recovery = Some(RecoveryRead { first, due, read });
            }
        }
    }

    pub(super) fn pending_zero_read(&self) -> bool {
        self.first_zero.as_ref().is_some_and(|v| v.next < v.end)
    }

    pub(super) fn observe_zero_read(
        &mut self,
        first: u64,
        pcm: &studio_core::audio::MixBlock,
        coverage: &studio_core::audio::BlockCoverage,
    ) {
        if let Some(window) = &mut self.first_zero {
            window.observe(first, pcm, coverage);
        }
        if self.trace.is_none() {
            return;
        }
        let trace = &mut self.zero_packets;
        let end = first.saturating_add(pcm.len() as u64);
        let start = first.max(trace.read_through);
        trace.read_through = end.max(trace.read_through);
        // Up to MAX_GAPS accepted runs. Clock resets can put a later
        // delivery at an earlier position, so do not stop at the first gap.
        for run in &mut trace.runs {
            let left = run.first.max(start);
            let right = run.first.saturating_add(run.frames).min(end);
            if left >= right {
                continue;
            }
            let span = (left - first) as usize..(right - first) as usize;
            // Missing input is zero-filled. Remove it from the both-zero
            // bucket so only genuinely received silence contributes there.
            let missing = coverage
                .missing_offsets()
                .filter(|n| span.contains(n))
                .count() as u64;
            for &[l, r] in &pcm[span] {
                let mask = usize::from(l == 0.0) | (usize::from(r == 0.0) << 1);
                run.mixed[mask] += 1;
            }
            run.mixed[3] -= missing;
            run.mixed[4] += missing;
        }
    }

    fn trace_zeros(&mut self, current: &Boundary, samples: &[studio_media::Stereo]) {
        if self.trace.is_none() || samples.is_empty() {
            return;
        }
        let first = current.first;
        let cycle = current.graph.cycle;
        // A nonzero delivery also closes the immediately preceding packet.
        // Keep chronological neighbors even across a timestamp reset.
        if let Some(prior) = self.zero_packets.last_mut()
            && prior.next.is_none()
        {
            let offset = i128::from(first) - i128::from(prior.first) - prior.frames as i128;
            prior.next = Some((cycle, offset));
        }
        let left = samples.iter().all(|frame| frame[0] == 0.0);
        let right = samples.iter().all(|frame| frame[1] == 0.0);
        let prior_nonzero = std::mem::replace(&mut self.previous_nonzero, !left && !right);
        if !left && !right {
            if prior_nonzero
                && self.packets.is_multiple_of(8)
                && let Some(prior) = self.previous
                && prior.first.checked_add(prior.frames) == Some(first)
            {
                if self.controls.len() == MAX_GAPS {
                    self.omitted_controls += 1;
                } else {
                    self.controls.push(ControlPair {
                        dispatch: DeliveryTiming::between(&prior, current),
                        sequence: self.packets,
                        first,
                        frames: samples.len(),
                        before: prior.graph.cycle,
                        after: cycle,
                    });
                }
            }
            return;
        }
        self.zero_packets.push(ZeroPacket {
            dispatch: self
                .previous
                .as_ref()
                .and_then(|prior| DeliveryTiming::between(prior, current)),
            sequence: self.packets,
            cycle,
            previous: self.previous.map(|prior| {
                let offset = i128::from(first) - i128::from(prior.first) - i128::from(prior.frames);
                (prior.graph.cycle, offset)
            }),
            next: None,
            first,
            frames: samples.len(),
            channels: u8::from(left) | (u8::from(right) << 1),
        });
    }

    pub(super) fn observe_packet(&mut self, packet: &Packet<'_>, delivered: Instant, consumed: u64) {
        let current = Boundary {
            native: Native {
                queue: QueueSnapshot {
                    depth: packet.queue,
                    available: packet.available,
                },
                reasons: packet.reasons,
                empty_span: packet.empty_span,
            },
            graph: packet.graph,
            first: packet.first_sample,
            frames: packet.samples.len() as u64,
            dequeued: packet.dequeued,
            requeued: packet.requeued,
            dispatch: packet.dispatch,
            scheduler: packet.scheduler,
            delivered,
        };
        self.observe_samples(current, packet.samples, consumed);
    }

    fn observe_samples(&mut self, current: Boundary, samples: &[studio_media::Stereo], consumed: u64) {
        self.trace_zeros(&current, samples);
        let before = self.empty_marked;
        let first = current.first;
        self.observe_boundary(current);
        // Inspect only the first delivery after a marked forward gap.
        // An EMPTY flag describes a skipped chunk, never this packet.
        if self.empty_marked != before
            && !samples.is_empty()
            && samples.iter().all(|frame| *frame == [0.0; 2])
        {
            self.empty_zero_returns += 1;
            self.empty_zero_return_frames += samples.len() as u128;
            self.first_zero.get_or_insert_with(|| FirstZero {
                accepted: None,
                next: first.max(consumed),
                end: first.saturating_add(samples.len() as u64),
                read: crate::ZeroReturnRead {
                    unchecked: samples.len() as u64,
                    ..Default::default()
                },
            });
        }
    }

    pub(super) fn delivery_clock(
        &self,
        dequeued: Instant,
        delivered: Instant,
    ) -> Option<DeliveryClock> {
        let edge = self.previous?;
        let depth = edge.native.queue.depth;
        (edge.dequeued == dequeued && edge.delivered == delivered).then_some(DeliveryClock {
            graph: edge.graph,
            dispatch: edge.dispatch,
            queued: i128::from(depth.queued_size) + i128::from(depth.buffered_frames),
        })
    }

    // Each delivery is observed and pushed synchronously on this input.
    // Latch its result before a repeated timestamp can be rejected.
    pub(super) fn note_return_clock(&mut self, accepted: bool) {
        if let Some(window) = &mut self.first_zero {
            window.accepted.get_or_insert(accepted);
        }
    }

    #[cfg(test)]
    pub(super) fn observe(&mut self, graph: GraphTime, first: u64, frames: u64) {
        self.observe_boundary(Self::test_boundary(graph, first, frames));
    }

    #[cfg(test)]
    fn test_boundary(graph: GraphTime, first: u64, frames: u64) -> Boundary {
        let now = Instant::now();
        Boundary {
            native: Native::default(),
            graph,
            first,
            frames,
            dequeued: now,
            requeued: now,
            dispatch: now,
            scheduler: None,
            delivered: now,
        }
    }

    pub(super) fn video_poll(&mut self, poll: Instant, audio: u64, batch: Option<(u64, u64)>) {
        if self.trace.is_none() || self.previous.is_none() {
            return;
        }
        self.pending_video.polls += 1;
        if let Some((count, video)) = batch {
            self.pending_video.pictures += count;
            self.pending_video.last = Some(Picture { poll, video, audio });
        }
    }

    fn observe_boundary(&mut self, current: Boundary) {
        if self.trace.is_some() {
            let hold = current.requeued.duration_since(current.dequeued);
            self.packets += 1;
            self.total_hold += hold;
            self.peak_hold = self.peak_hold.max(hold);
        }
        let Boundary {
            graph,
            first,
            dequeued,
            ..
        } = current;
        let Some(prior) = self.previous.replace(current) else {
            self.first_delivery = Some(current.delivered);
            self.first_packet_frames = current.frames;
            return;
        };
        if self.trace.is_some() && prior.frames != current.frames {
            self.size_trace.record(self.packets - 1, &prior, &current);
        }
        let Boundary {
            graph: previous,
            first: start,
            frames: length,
            ..
        } = prior;
        let driver = graph.advance(previous);
        let jump = driver.is_some_and(|step| step.saturating_sub(length) > TIMESTAMP_TOLERANCE);
        self.comparable += u64::from(driver.is_some());
        self.driver_jumps += u64::from(jump);

        // Every delivery closes a window, even a rejected or contiguous
        // packet. Several packets can be drained before a single video poll.
        let video = std::mem::take(&mut self.pending_video);
        let poll = self.trace.as_ref().and_then(|_| current.poll_since(&prior));
        let scheduler = self
            .trace
            .as_ref()
            .and_then(|_| current.scheduler_since(&prior));
        if self.trace.is_some() {
            self.rejections.note_transfer(
                self.packets - 1,
                &prior,
                &current,
                poll.as_ref(),
                scheduler,
            );
        }
        let wait_ns = scheduler.map(|timing| timing.runnable_wait_ns);
        let predecessor = if self
            .trace
            .as_ref()
            .is_some_and(|trace| trace.len() < MAX_GAPS)
        {
            self.preceding_edge.replace(Predecessor {
                frames: length,
                offset: i128::from(first) - i128::from(start) - i128::from(length),
                cycle_step: i128::from(graph.cycle) - i128::from(previous.cycle),
                elapsed: dequeued.duration_since(prior.dequeued),
                delivery: current.delivered.duration_since(prior.delivered),
                driver,
                wait_ns,
            })
        } else {
            None
        };
        if let Some(summary) = &mut self.ready_pairs {
            let offset = i128::from(first) - i128::from(start) - i128::from(length);
            summary.observe(offset, length, poll.as_ref(), wait_ns);
            #[cfg(feature = "linux-wait-trace")]
            if offset == 0 {
                self.steady_wait.observe(&prior, &current, driver, wait_ns);
            }
        }
        if let Some(last) = self.trace.as_mut().and_then(|trace| trace.last_mut())
            && last.packet + 2 == self.packets
        {
            last.successor = Some(Successor {
                accepted: None,
                dispatch: DeliveryTiming::between(&prior, &current),
                frames: length,
                offset: i128::from(first) - i128::from(start) - i128::from(length),
                cycle_step: i128::from(graph.cycle) - i128::from(previous.cycle),
                driver,
            });
            last.next_depth = Some(current.native);
        }
        let timestamp = first.saturating_sub(start);
        if timestamp.saturating_sub(length) <= TIMESTAMP_TOLERANCE {
            self.current_gap_run = 0;
            return;
        }
        // Observe every raw boundary before applying the optional trace cap.
        self.gap_runs += u64::from(self.current_gap_run == 0);
        self.current_gap_run += 1;
        self.longest_gap_run = self.longest_gap_run.max(self.current_gap_run);
        // The flag on the following packet describes the break. Count every
        // forward gap, including those beyond the optional interval trace.
        self.gap_packets.observe(length, timestamp - length);
        if let Some(tail) = &mut self.tone_tail
            && self
                .trace
                .as_ref()
                .is_some_and(|rows| rows.len() == MAX_GAPS)
        {
            tail.record(self.packets - 1, &prior, &current, wait_ns, poll.as_ref());
        }
        if self.trace.is_some() {
            self.raw_wait.record(
                length,
                timestamp - length,
                scheduler,
                current.native.reasons.stream_paused().then_some(first),
                poll.as_ref().and_then(raw_wait::FinalEvent::read),
                [
                    current.dequeued.duration_since(prior.dequeued).as_nanos(),
                    current.delivered.duration_since(prior.delivered).as_nanos(),
                ],
            );
        }
        if !current.native.reasons.marked() {
            self.unmarked += 1;
            self.unmarked_gap_frames += u128::from(timestamp - length);
            self.widest_unmarked_frames = self.widest_unmarked_frames.max(timestamp - length);
        }
        if current.native.reasons.stream_paused() {
            self.pause_marked += 1;
            self.pause_gap_frames += u128::from(timestamp - length);
        }
        if current.native.reasons.has_empty_chunk() {
            self.empty_marked += 1;
            let _ = self.observe_empty_span(
                first,
                timestamp - length,
                current.native.empty_span,
                current.native.reasons.stream_paused(),
            );
        }
        if let Some(trace) = &mut self.trace
            && trace.len() < MAX_GAPS
        {
            trace.push(Interval {
                predecessor,
                recovery: None,
                late: None,
                following_late: None,
                late_prefix: None,
                prefix_read: None,
                packet: self.packets - 1,
                driver,
                native: [prior.native, current.native],
                accepted: None,
                successor: None,
                next_depth: None,
                video,
                before: previous.cycle,
                after: graph.cycle,
                first_missing: first - (timestamp - length),
                missing: timestamp - length,
                prior_frames: length,
                scheduler,
                worker_cpu: current
                    .scheduler
                    .zip(prior.scheduler)
                    .filter(|_| current.dispatch > prior.dispatch)
                    .and_then(|(next, prev)| next.worker_cpu_since(prev)),
                native_poll: poll,
                dispatch: [prior.dispatch, current.dispatch],
                history_keys: prior
                    .scheduler
                    .zip(current.scheduler)
                    .map(|(a, b)| [a.history_key(), b.history_key()]),
                prior_delivery: prior.delivered,
                prior: prior.handoff(),
                next: current.handoff(),
                after_return: dequeued.duration_since(prior.requeued),
            });
        }
        let cycle = i128::from(graph.cycle) - i128::from(previous.cycle);
        self.unmapped += u64::from(driver.is_none());
        self.driver_with_gap += u64::from(jump);
        self.driver_matches +=
            u64::from(jump && driver.is_some_and(|d| d.abs_diff(timestamp) <= TIMESTAMP_TOLERANCE));
        self.cycle_matches +=
            u64::from(cycle.abs_diff(i128::from(timestamp)) <= u128::from(TIMESTAMP_TOLERANCE));
        let gap = Gap {
            length,
            driver,
            cycle,
            timestamp,
        };
        self.first.get_or_insert(gap);
        // Keep the first tie, matching InputStamps::widest_start. A long
        // previous packet can have a large step but only a short gap.
        if self
            .widest
            .is_none_or(|old| timestamp - length > old.timestamp - old.length)
        {
            self.widest = Some(gap);
        }
    }

    // Keep both dispatches on the same clock as the interrupted encoder peak.
    // The earlier final input is the anchor, so either sign is possible.
    fn write_dispatch_spans(
        &self,
        out: &mut impl std::io::Write,
        name: &str,
        anchor: Instant,
    ) -> std::io::Result<()> {
        if let Some(trace) = &self.trace {
            writeln!(
                out,
                "{name} dispatch spans: {} intervals from first final dispatch",
                trace.len()
            )?;
            for (i, gap) in trace.iter().enumerate() {
                let [before, after] = gap.dispatch;
                writeln!(
                    out,
                    "{name} dispatch span: {i} packet {} from {} to {} ns",
                    gap.packet,
                    relative_ns(before, anchor),
                    relative_ns(after, anchor)
                )?;
            }
        }
        Ok(())
    }

    /// Associate raw gap boundaries with the audio poll for the peak picture.
    /// Format after capture, without revealing the process clock origin.
    pub(super) fn clock_trace(&self, name: &str, poll: Instant) -> Option<String> {
        use std::fmt::Write;
        let trace = self.trace.as_ref()?;
        let mut result = format!("{name} gap clocks: {} intervals", trace.len());
        for (index, gap) in trace.iter().enumerate() {
            let offset = relative_ns(poll, gap.prior_delivery);
            write!(
                result,
                "\n{name} gap clock: {index} peak poll minus prior delivery {offset} ns"
            )
            .unwrap();
        }
        write!(result, "\n{name} gap pictures: {} intervals", trace.len()).unwrap();
        for (index, gap) in trace.iter().enumerate() {
            let video = &gap.video;
            write!(
                result,
                "\n{name} gap picture: {index} {} polls, {} pictures",
                video.polls, video.pictures
            )
            .unwrap();
            if let Some(last) = &video.last {
                write!(result, ", newest {} samples from gap start, {} vs latest audio, poll {} ns after prior delivery",
                    i128::from(last.video) - i128::from(gap.first_missing),
                    i128::from(last.video) - i128::from(last.audio),
                    last.poll.duration_since(gap.prior_delivery).as_nanos()).unwrap();
            }
        }
        Some(result)
    }

    /// Join only accepted stereo silence starting at the returning delivery.
    /// A clock reset may place a different packet at the same mix positions.
    fn write_stereo_returns(
        &self,
        out: &mut impl std::io::Write,
        name: &str,
    ) -> std::io::Result<()> {
        let mut runs = self.zero_packets.runs.iter().peekable();
        for (index, gap) in self.trace.iter().flatten().enumerate() {
            while runs.next_if(|run| run.sequence < gap.packet).is_some() {}
            let Some(run) = runs.next_if(|run| run.sequence == gap.packet) else {
                continue;
            };
            if run.channels != 3 {
                continue;
            }
            let [neither, left, right, both, missing] = run.mixed;
            let other = neither + left + right;
            let Some(unchecked) = run.frames.checked_sub(other + both + missing) else {
                continue;
            };
            writeln!(
                out,
                "{name} stereo zero run after gap {index} began at packet {}. Retained frames {} (accepted packet count {}). Before gain at those positions, {both} frames were zero on both channels, {other} had signal, {missing} were missing and {unchecked} were unchecked.",
                run.sequence, run.frames, run.packets
            )?;
        }
        Ok(())
    }

    fn write_deliveries(
        &self,
        out: &mut impl std::io::Write,
        name: &str,
        origin: u64,
    ) -> std::io::Result<()> {
        writeln!(
            out,
            "{name} zero packets: {} retained, {} omitted",
            self.zero_packets.len(),
            self.zero_packets.omitted
        )?;
        self.write_stereo_returns(out, name)?;
        // Match positions, not packet identity. A clock reset can replace
        // earlier samples. Exclude synthetic fill and partially checked runs.
        if let Some(run) = self
            .zero_packets
            .runs
            .iter()
            .filter(|run| {
                run.channels == 3 && run.frames > 0 && run.mixed == [0, 0, 0, run.frames, 0]
            })
            .max_by_key(|run| (run.frames, std::cmp::Reverse(run.sequence)))
        {
            writeln!(
                out,
                "{name} longest retained stereo silence: packet {} count {}, start {} frames {}. Both channels were zero before gain at every position, with no missing frames.",
                run.sequence,
                run.packets,
                i128::from(run.first) - i128::from(origin),
                run.frames
            )?;
        }
        if self.zero_packets.omitted != 0 {
            writeln!(
                out,
                "{name} zero sampling: {ZERO_EDGE} first, {ZERO_HISTORY} rolling every {ZERO_STRIDE}, {ZERO_EDGE} last"
            )?;
        }
        for run in &self.zero_packets.runs {
            let [neither, left, right, both, missing] = run.mixed;
            let unchecked = run.frames - run.mixed.iter().sum::<u64>();
            writeln!(
                out,
                "{name} zero read: packet {} pre-gain zeros neither {neither}, left {left}, right {right}, both {both}, missing {missing}, unchecked {unchecked}",
                run.sequence
            )?;
        }
        for (index, packet) in self.zero_packets.iter().enumerate() {
            writeln!(
                out,
                "{name} zero packet: {index} starts {} for {} frames, channels {}",
                i128::from(packet.first) - i128::from(origin),
                packet.frames,
                packet.channels
            )?;
            writeln!(out, "{name} zero cycles: {index} {}", packet.cycles())?;
        }
        writeln!(
            out,
            "{name} control pairs: {} retained, {} omitted",
            self.controls.len(),
            self.omitted_controls
        )?;
        for pair in &self.controls {
            writeln!(
                out,
                "{name} control pair: packet {} starts {} for {} frames, cycles {} to {}",
                pair.sequence,
                i128::from(pair.first) - i128::from(origin),
                pair.frames,
                pair.before,
                pair.after
            )?;
        }
        writeln!(
            out,
            "{name} delivery scheduler: {} pairs",
            self.zero_packets.len() + self.controls.len()
        )?;
        let zeros = self.zero_packets.iter().map(|p| (p.sequence, &p.dispatch));
        let controls = self.controls.iter().map(|p| (p.sequence, &p.dispatch));
        for (sequence, sample) in zeros.chain(controls) {
            write!(out, "{name} delivery dispatch: packet {sequence} ")?;
            if let Some(bounds) = sample {
                write!(
                    out,
                    "prior producer {} ns, next return {} ns, next dispatch {} ns, ",
                    bounds.prior_producer.as_nanos(),
                    bounds.next_return.as_nanos(),
                    bounds.next_dispatch.as_nanos()
                )?;
            }
            write_scheduler(out, sample.as_ref().map(|s| s.timing))?;
        }
        Ok(())
    }

    pub(super) fn write_report(
        &self,
        out: &mut impl std::io::Write,
        name: &str,
        gaps: u64,
        origin: u64,
    ) -> std::io::Result<()> {
        if let Some(trace) = &self.trace {
            writeln!(
                out,
                "{name} gap trace: {} intervals, {} omitted",
                trace.len(),
                gaps - trace.len() as u64
            )?;
            writeln!(out, "{name} gap positions: {} from mix start", trace.len())?;
            if let Some(tail) = &self.tone_tail {
                tail.write(out, name, origin, gaps, trace)?;
            } else if let Some(first) = trace.first() {
                // Packet corrections can move a gap relative to its graph cycle.
                writeln!(
                    out,
                    "Mix anchor {name}: {} frames from first gap cycle",
                    i128::from(origin) - i128::from(first.before)
                )?;
            }
            self.raw_wait.write(out, name, gaps)?;
            self.rejections.write(out, name, origin)?;
            let packets = self.gap_packets;
            if packets.covers(gaps) {
                writeln!(
                    out,
                    "{name} gap widths: prior packet {} to {} frames, one length {}, multiple lengths {}, other {}",
                    packets.minimum_prior_frames,
                    packets.maximum_prior_frames,
                    packets.one,
                    packets.multiple,
                    packets.other
                )?;
            }
            if let Some(summary) = &self.ready_pairs {
                summary.write(out, name)?;
                #[cfg(feature = "linux-wait-trace")]
                self.steady_wait.write(out, name)?;
            }
            self.size_trace.write(out, name, origin)?;
            self.size_trace.write_growth(out, name, trace)?;
            handoff::write(out, name, trace)?;
            self.write_deliveries(out, name, origin)?;
            writeln!(out, "{name} gap handoffs: {} pairs", trace.len())?;
            writeln!(out, "{name} gap successors: {} intervals", trace.len())?;
            writeln!(out, "{name} post-gap packets: {} intervals", trace.len())?;
            writeln!(out, "{name} gap scheduler: {} pairs", trace.len())?;
            writeln!(
                out,
                "{name} gap queues: {} intervals (available/queued buffers/queued size/resampler frames)",
                trace.len()
            )?;
            let anchor = ClockAnchor::narrowest(std::array::from_fn(|_| ClockAnchor::read()));
            if let Some(tail) = &self.tone_tail {
                tail.write_callbacks(out, name, &anchor)?;
            }
            writeln!(out, "{name} gap polls: {} pairs", trace.len())?;
            writeln!(
                out,
                "{name} gap native pairs: {} with reasons and empty spans",
                trace.len()
            )?;
            writeln!(
                out,
                "{name} buffer holds: {} packets, total {} ns, peak {} ns",
                self.packets,
                self.total_hold.as_nanos(),
                self.peak_hold.as_nanos()
            )?;
            for (index, interval) in trace.iter().enumerate() {
                writeln!(
                    out,
                    "{name} gap cycles: {} to {}, missing {} input frames",
                    interval.before, interval.after, interval.missing
                )?;
                writeln!(
                    out,
                    "{name} gap position: {index} starts {} for {} frames",
                    interval.position(origin),
                    interval.missing
                )?;
                write!(out, "{name} gap mix: {index} ")?;
                if let Some(observation) = &interval.recovery {
                    let delivered = interval.dispatch[1] + interval.next.consumer;
                    writeln!(
                        out,
                        "block {} due {} ns, read {} ns from delivery",
                        i128::from(observation.first) - i128::from(origin),
                        relative_ns(observation.due, delivered),
                        relative_ns(observation.read, delivered),
                    )?;
                } else {
                    writeln!(out, "unobserved")?;
                }
                writeln!(
                    out,
                    "{name} gap buffer: {index} prior {} frames held {} ns, next dequeue {} ns after return",
                    interval.prior_frames,
                    interval.prior.hold.as_nanos(),
                    interval.after_return.as_nanos()
                )?;
                write!(out, "{name} gap predecessor: {index} ")?;
                if let Some(edge) = &interval.predecessor {
                    write!(
                        out,
                        "after {} frames offset {}, cycle {}, dequeue {} ns, runnable wait ",
                        edge.frames,
                        edge.offset,
                        edge.cycle_step,
                        edge.elapsed.as_nanos()
                    )?;
                    if let Some(wait) = edge.wait_ns {
                        write!(out, "{wait} ns")?;
                    } else {
                        write!(out, "unavailable")?;
                    }
                    write!(out, ", delivery {} ns, driver ", edge.delivery.as_nanos())?;
                    if let Some(step) = edge.driver {
                        writeln!(out, "{step}")?;
                    } else {
                        writeln!(out, "unknown")?;
                    }
                } else {
                    writeln!(out, "none")?;
                }
                write!(out, "{name} gap successor: {index} ")?;
                if let Some(edge) = &interval.successor {
                    write!(
                        out,
                        "after {} frames offset {}, cycle {}, driver ",
                        edge.frames, edge.offset, edge.cycle_step
                    )?;
                    match edge.driver {
                        Some(step) => writeln!(out, "{step}")?,
                        None => writeln!(out, "unknown")?,
                    }
                } else {
                    writeln!(out, "unavailable")?;
                }
                let decision = |accepted| match accepted {
                    Some(true) => "accepted",
                    Some(false) => "rejected",
                    None => "unknown",
                };
                let successor = interval
                    .successor
                    .as_ref()
                    .map_or("unavailable", |edge| decision(edge.accepted));
                write!(
                    out,
                    "{name} post-gap packet: {index} packet {} clock {}, successor clock {successor}, ",
                    interval.packet,
                    decision(interval.accepted)
                )?;
                write_dispatch(
                    out,
                    interval
                        .successor
                        .as_ref()
                        .and_then(|edge| edge.dispatch.as_ref()),
                )?;
                let [before, after] = interval.native;
                let driver = interval
                    .driver
                    .map_or_else(|| "unknown".to_owned(), |step| step.to_string());
                write!(
                    out,
                    "{name} gap native: {index} packet {} driver {driver}, available {} to {}, discontinuity {} to {}, reasons {} to {}, empty ",
                    interval.packet,
                    before.queue.available,
                    after.queue.available,
                    before.reasons.marked(),
                    after.reasons.marked(),
                    before.reasons,
                    after.reasons,
                )?;
                write_empty_span(out, after.empty_span, interval.first_missing)?;
                let depth = |p: Native| p.queue.to_string();
                writeln!(
                    out,
                    "{name} gap queue: {index} prior {}, next {}, successor {}",
                    depth(before),
                    depth(after),
                    interval.next_depth.map_or_else(|| "unavailable".to_owned(), depth)
                )?;
                writeln!(
                    out,
                    "{name} gap handoff: {index} prior producer {} ns consumer {} ns, next held {} ns producer {} ns consumer {} ns",
                    interval.prior.producer.as_nanos(),
                    interval.prior.consumer.as_nanos(),
                    interval.next.hold.as_nanos(),
                    interval.next.producer.as_nanos(),
                    interval.next.consumer.as_nanos(),
                )?;
                {
                    let kind = if after.reasons.stream_paused() {
                        "pause"
                    } else {
                        "input"
                    };
                    // Both events use the same monotonic bracket. Do not infer
                    // their timing from the most recent profiler snapshot.
                    let dequeued =
                        interval.dispatch[1] - interval.next.producer - interval.next.hold;
                    let delivered = interval.dispatch[1] + interval.next.consumer;
                    let (a, b) = anchor.offset(dequeued, interval.after);
                    let (c, d) = anchor.offset(delivered, interval.after);
                    writeln!(
                        out,
                        "{name} {kind} return: {index} dequeue {a} to {b} ns, delivery {c} to {d} ns from cycle"
                    )?;
                }
                write!(out, "{name} gap late: {index} packet {} ", interval.packet)?;
                if let Some([prior, next]) = interval.late {
                    let [a, b] = interval.dispatch;
                    writeln!(
                        out,
                        "prior {prior}, next {next}, dispatch interval {} ns",
                        relative_ns(b, a)
                    )?;
                } else {
                    writeln!(out, "unavailable")?;
                }
                if let Some(split) = interval.late_prefix {
                    let relative = |position| i128::from(position) - i128::from(origin);
                    let kind = if split.end <= split.cursor {
                        "whole"
                    } else {
                        "prefix"
                    };
                    writeln!(
                        out,
                        "{name} gap late {kind}: {index} packet {} corrected {} to {}, mix cursor {}, late {}, ahead {} frames",
                        interval.packet,
                        relative(split.first),
                        relative(split.end),
                        relative(split.cursor),
                        split.cursor.min(split.end) - split.first,
                        split.end.saturating_sub(split.cursor),
                    )?;
                    if let Some(fetch) = interval.prefix_read {
                        let dispatch = interval.dispatch[1];
                        let dequeue = dispatch - interval.next.producer - interval.next.hold;
                        let delivered = dispatch + interval.next.consumer;
                        writeln!(
                            out,
                            "{name} {kind} timing: {index} block {} due {}, dequeue {}, dispatch {}, delivery {} ns from read start",
                            relative(fetch.first),
                            relative_ns(fetch.due, fetch.read),
                            relative_ns(dequeue, fetch.read),
                            relative_ns(dispatch, fetch.read),
                            relative_ns(delivered, fetch.read),
                        )?;
                    }
                }
                write!(out, "{name} gap following: {index} ")?;
                if let Some(packet) = interval.following_late {
                    writeln!(out, "packet {} {packet}", interval.packet + 1)?;
                } else {
                    writeln!(out, "unavailable")?;
                }
                write!(out, "{name} gap dispatch: {index} ")?;
                write_scheduler(out, interval.scheduler)?;
                write!(out, "{name} gap worker: {index} ")?;
                if let Some((cpu, [lower, upper])) = interval.worker_cpu {
                    writeln!(
                        out,
                        "CPU {} ns in {} to {} ns",
                        cpu.as_nanos(),
                        lower.as_nanos(),
                        upper.as_nanos()
                    )?;
                } else {
                    writeln!(out, "unavailable")?;
                }
                write!(out, "{name} gap poll: {index} ")?;
                write_native_poll(
                    out,
                    interval.native_poll.as_ref(),
                    interval.dispatch[0],
                    interval.after,
                    &anchor,
                )?;
                // Report only existing samples. The two inputs share one native worker.
                write!(out, "{name} worker iteration: {index} ")?;
                if let (Some([prior, current]), Some(poll)) =
                    (interval.history_keys, interval.native_poll)
                    && let Some([a, b]) = current.poll_span(prior, poll.intervening_polls)
                {
                    writeln!(out, "{a} to {b}, request {} ms", poll.poll_request_ms)?;
                } else {
                    writeln!(out, "unavailable")?;
                }
                write_wait_cycle(out, name, index, interval, &anchor)?;
                #[cfg(feature = "linux-wait-trace")]
                if let Some(work) = interval.native_poll.and_then(|p| p.intervening_work)
                    && let Some(first) = work.ready_before_callback()
                {
                    let order = if first { "before" } else { "after" };
                    writeln!(out, "{name} gap ready order: {index} {order} callback")?;
                }
                #[cfg(feature = "linux-wait-trace")]
                if let Some(work) = interval.native_poll.and_then(|p| p.intervening_work)
                    && work.with_callback > 1
                    && let Some(waits) = work.callback_waits_ns()
                {
                    write!(out, "{name} gap callback waits: {index}")?;
                    for ns in waits {
                        write!(out, " {ns}")?;
                    }
                    writeln!(out, " ns")?;
                }
                if let Some(work) = interval.native_poll.and_then(|p| p.intervening_work)
                    && work.max_ready > 0
                {
                    write!(
                        out,
                        "{name} gap ready: {index} {} polls without audio callback, max result {}, elapsed {} ns, CPU {} ns, wait ",
                        work.ready_polls, work.max_ready, work.ready_ns, work.ready_cpu_ns
                    )?;
                    match work.ready_wait_ns() {
                        Some(ns) => writeln!(out, "{ns} ns")?,
                        None => writeln!(out, "unavailable")?,
                    }
                }
            }
        }
        writeln!(
            out,
            "{name} gap markers: {} of {gaps} forward gaps without a discontinuity flag",
            self.unmarked
        )?;
        writeln!(
            out,
            "{name} pause markers: {} of {gaps} forward gaps with a stream pause",
            self.pause_marked
        )?;
        writeln!(
            out,
            "{name} empty markers: {} of {gaps} forward gaps with an EMPTY chunk",
            self.empty_marked
        )?;
        if self.empty_marked > 0 {
            writeln!(
                out,
                "{name} all-zero returns: {} of {} EMPTY-marked gaps, {} raw frames before clock acceptance",
                self.empty_zero_returns, self.empty_marked, self.empty_zero_return_frames
            )?;
            if let Some(window) = &self.first_zero {
                if let Some(accepted) = window.accepted {
                    let outcome = if accepted { "accepted" } else { "rejected" };
                    writeln!(out, "{name} zero return clock: {outcome}")?;
                }
                let read = window.read;
                writeln!(
                    out,
                    "{name} first zero return positions: before gain {} zero, {} with signal, {} missing, {} unchecked",
                    read.zero, read.signal, read.missing, read.unchecked
                )?;
            }
        }
        if self.unmarked > 0 {
            writeln!(
                out,
                "{name} unmarked gap frames: {} raw frames before mixing, widest {} frames",
                self.unmarked_gap_frames, self.widest_unmarked_frames
            )?;
        }
        if self.pause_marked > 0 {
            writeln!(
                out,
                "{name} pause gap frames: {} raw frames before mixing",
                self.pause_gap_frames
            )?;
            if self.pause_empty_marked > 0 {
                writeln!(
                    out,
                    "{name} pause EMPTY: {} gaps, {} positioned gap frames, {} overlapping frames",
                    self.pause_empty_marked, self.pause_empty_positioned, self.pause_empty_overlap
                )?;
            }
        }
        let first = describe(self.first);
        writeln!(out, "{name} widest graph gap: {}", describe(self.widest))?;
        writeln!(
            out,
            "{name} graph: {} comparable, {} driver jumps, {} with timestamp gaps, {} driver matches, {} unmapped gaps, {} cycle matches, first gap {first}",
            self.comparable,
            self.driver_jumps,
            self.driver_with_gap,
            self.driver_matches,
            self.unmapped,
            self.cycle_matches,
        )
    }
}

// Both endpoints belong to one capture worker. Compare its last two
// endpoint observations, not the later time at which the mixer stopped.
fn last_batches(
    out: &mut impl std::io::Write,
    system: Boundary,
    mic: Boundary,
    origin: u64,
) -> std::io::Result<()> {
    let mut pair = [("system", system), ("microphone", mic)];
    pair.sort_by_key(|(_, packet)| packet.dispatch);
    for (name, packet) in pair {
        writeln!(
            out,
            "{name} last input: cycle {} starts {} for {} frames, producer {} ns",
            packet.graph.cycle,
            i128::from(packet.first) - i128::from(origin),
            packet.frames,
            packet.handoff().producer.as_nanos(),
        )?;
    }
    let [(_, first), (_, last)] = pair;
    let step = last.dispatch.duration_since(first.dispatch);
    write!(out, "Last input batches: {} ns apart, ", step.as_nanos())?;
    write_scheduler(out, last.scheduler_since(&first))
}

/// The final callback may have read ahead of the last accepted picture.
/// These are observed deliveries, not a claim that any MP4 was published.
pub(super) fn interrupted_deliveries(
    out: &mut impl std::io::Write,
    endpoints: &[super::EndpointStats; 2],
    origin: Option<u64>,
    submitted: u32,
) -> std::io::Result<Option<Instant>> {
    let Some(origin) = origin else {
        return Ok(None);
    };
    if submitted == 0 || endpoints.iter().any(|s| s.dispatch.graph.trace.is_none()) {
        return Ok(None);
    }
    writeln!(
        out,
        "Interrupted deliveries: {submitted} submitted pictures"
    )?;
    let anchor = if let [Some(system), Some(mic)] = endpoints
        .each_ref()
        .map(|stats| stats.dispatch.graph.previous)
    {
        last_batches(out, system, mic, origin)?;
        // Preserve the actual mix epoch, independent of packet delay and queue depth.
        writeln!(
            out,
            "Interrupted mix clock: {} frames from last system cycle",
            i128::from(origin) - i128::from(system.graph.cycle)
        )?;
        Some(system.dispatch.min(mic.dispatch))
    } else {
        None
    };
    for (name, stats) in ["system", "microphone"].into_iter().zip(endpoints) {
        writeln!(
            out,
            "{name} interrupted input: {} packets, {} raw frames, min {}, max {}",
            stats.stamps.packets, stats.raw_frames, stats.shortest, stats.longest
        )?;
        let stamps = &stats.stamps;
        let offset = |sample: u64| i128::from(sample) - i128::from(origin);
        let first = stamps.first_gap.as_ref().map_or_else(
            || "none".to_string(),
            |range| format!("{}+{}", offset(range.start), range.end - range.start),
        );
        let widest = stamps.widest_start.map_or_else(
            || "none".to_string(),
            |start| format!("{}+{}", offset(start), stamps.widest),
        );
        writeln!(
            out,
            "{name} interrupted gaps: {} intervals, first {first}, widest {widest}",
            stamps.gaps
        )?;
        stats
            .dispatch
            .graph
            .write_report(out, name, stamps.gaps, origin)?;
        if let Some(anchor) = anchor {
            stats
                .dispatch
                .graph
                .write_dispatch_spans(out, name, anchor)?;
        }
        stats.write_dequeue(out, name)?;
        stats.write_delivery(out, name)?;
    }
    Ok(anchor)
}

/// Format only after the last mix block. Input traces can cover preroll,
/// while a shared missing run can only start on the requested mix timeline.
pub(super) fn mix_trace(levels: &super::Levels) -> Option<String> {
    use std::fmt::Write;
    let (gaps, omitted) = levels.shared.trace()?;
    let origin = levels.origin?;
    let mut result = format!(
        "Shared mix trace: {} intervals, {omitted} omitted",
        gaps.len()
    );
    for (index, gap) in gaps.iter().enumerate() {
        let start = gap.start.checked_sub(origin)?;
        writeln!(result).unwrap();
        write!(
            result,
            "Shared mix gap: {index} starts {start} for {} frames",
            gap.end - gap.start
        )
        .unwrap();
    }
    Some(result)
}

fn describe(gap: Option<Gap>) -> String {
    let Some(gap) = gap else {
        return "none".to_owned();
    };
    let driver = gap
        .driver
        .map_or_else(|| "unknown".to_owned(), |d| d.to_string());
    format!(
        "length {} driver {driver} cycle {} timestamp {}",
        gap.length, gap.cycle, gap.timestamp
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn empty_overlap_clips_to_the_widest_gap_and_then_to_the_mix() {
        let mut stats = Stats::default();
        stats.enable_trace();
        stats.observe(time(0, 0), 0, 480);
        let mut after = Stats::test_boundary(time(1440, 1440), 1440, 480);
        after.native.reasons = GapReasons::EMPTY_SIZED;
        after.native.empty_span = EmptySpan::Positioned {
            first: 928,
            frames: 800,
            chunks: 1,
        };
        stats.observe_boundary(after);
        assert_eq!(
            stats.widest_empty_overlap(1, 480..1440, 960..1200),
            Some((512, 240))
        );
        assert_eq!(
            stats.widest_empty_overlap(1, 480..1440, 0..480),
            Some((512, 0))
        );
        assert_eq!(stats.widest_empty_overlap(2, 480..1440, 0..480), None);
        assert_eq!(stats.widest_empty_overlap(1, 481..1441, 0..480), None);
    }

    #[test]
    fn later_empty_declaration_cannot_replace_a_first_tie() {
        let mut stats = Stats::default();
        stats.enable_trace();
        stats.observe(time(0, 0), 0, 480);
        stats.observe(time(960, 960), 960, 480);
        let mut after = Stats::test_boundary(time(1920, 1920), 1920, 480);
        after.native.reasons = GapReasons::EMPTY_SIZED;
        after.native.empty_span = EmptySpan::Positioned {
            first: 1440,
            frames: 480,
            chunks: 1,
        };
        stats.observe_boundary(after);
        assert_eq!(stats.widest_empty_overlap(2, 480..960, 480..960), None);
        assert_eq!(stats.widest_empty_overlap(2, 1440..1920, 1440..1920), None);
    }

    #[test]
    fn late_pairs_keep_adjacent_packet_deltas_and_rejections() {
        let mut stats = Stats::default();
        let buffer = ClockedInput::default();
        assert!(stats.late_snapshot(&buffer).is_none());
        stats.enable_trace();
        let mut before = LateFrames {
            within_10ms: 20,
            through_50ms: 10,
            through_200ms: 4,
        };
        for (index, accepted) in [true, false, true].into_iter().enumerate() {
            let n = index as u64;
            stats.observe(time(960 * n, 960 * n), 960 * n, 480);
            let mut after = before;
            if accepted {
                after.within_10ms += 8 + n;
                after.through_50ms += 12;
                after.through_200ms += n;
            }
            stats.observe_late(n, accepted, before, after);
            before = after;
        }
        let mut out = Vec::new();
        stats.write_report(&mut out, "system", 2, 0).unwrap();
        let report = String::from_utf8(out).unwrap();
        assert!(report.contains("gap following: 0 packet 2 accepted [10, 12, 2]"));
        assert!(report.contains("gap following: 1 unavailable"));
        assert!(
            report.contains(
                "gap late: 0 packet 1 prior accepted [8, 12, 0], next rejected [0, 0, 0]"
            )
        );
        assert!(
            report.contains(
                "gap late: 1 packet 2 prior rejected [0, 0, 0], next accepted [10, 12, 2]"
            )
        );
    }

    #[test]
    fn late_prefix_reports_a_split_only_on_the_returning_packet() {
        let mut stats = super::super::EndpointStats::default();
        let mut buffer = ClockedInput::default();
        stats.dispatch.graph.enable_trace();
        let origin = 8_640;
        let now = Instant::now();
        let mut pcm = [[0.0; 2]; 480];
        for (i, offset) in [86, 470, 598].into_iter().enumerate() {
            let first = origin + offset;
            stats.dispatch.graph.observe(time(first, first), first, 128);
            stats.observe_at(&mut buffer, first, &[[0.5; 2]; 128], false, now, now);
            if i == 0 {
                assert_eq!(buffer.read(origin, &mut pcm), 128);
            }
        }
        assert_eq!(buffer.read(origin + 480, &mut pcm), 246);
        assert_eq!(pcm[..118], [[0.5; 2]; 118]);
        let mut out = Vec::new();
        stats
            .dispatch
            .graph
            .write_report(&mut out, "microphone", 1, origin)
            .unwrap();
        let report = String::from_utf8(out).unwrap();
        assert!(
            report.contains(
                "gap late: 0 packet 1 prior accepted [0, 0, 0], next accepted [10, 0, 0]"
            )
        );
        assert_eq!(report.matches("gap late prefix:").count(), 1);
        assert!(report.contains("microphone gap late prefix: 0 packet 1 corrected 470 to 598, mix cursor 480, late 10, ahead 118 frames\n"));
    }

    #[test]
    fn late_prefix_whole_packet_keeps_its_end_and_only_times_overlapping_reads() {
        let mut stats = super::super::EndpointStats::default();
        let mut buffer = ClockedInput::default();
        let origin = 1_200_000;
        let now = Instant::now();
        stats.dispatch.graph.enable_trace();
        let mut pcm = [[0.0; 2]; 480];
        for (i, offset) in [0, 960, 1751, 3287].into_iter().enumerate() {
            let first = origin + offset;
            stats.dispatch.graph.observe(time(first, first), first, 128);
            stats.observe_at(&mut buffer, first, &[[0.5; 2]; 128], false, now, now);
            if i == 0 {
                for block in 0..4 {
                    let pos = origin + block * 480;
                    stats.dispatch.graph.recovery_read(pos, now, now);
                    buffer.read(pos, &mut pcm);
                }
            }
        }
        let mut out = Vec::new();
        stats
            .dispatch
            .graph
            .write_report(&mut out, "system", stats.stamps.gaps, origin)
            .unwrap();
        let report = String::from_utf8(out).unwrap();
        assert!(report.contains("system gap trace: 3 intervals, 0 omitted"));
        assert_eq!(report.matches("gap late whole:").count(), 2);
        assert!(!report.contains("gap late prefix:"));
        assert!(report.contains("system gap late whole: 0 packet 1 corrected 960 to 1088, mix cursor 1920, late 128, ahead 0 frames\n"));
        assert!(report.contains("system gap late whole: 1 packet 2 corrected 1751 to 1879, mix cursor 1920, late 128, ahead 0 frames\n"));
        assert_eq!(report.matches("whole timing:").count(), 1);
        assert!(report.contains("system whole timing: 1 block 1440 due 0,"));
    }

    #[test]
    fn late_pairs_follow_corrected_input_after_underrun() {
        let mut stats = super::super::EndpointStats::default();
        let mut buffer = ClockedInput::default();
        stats.dispatch.graph.enable_trace();
        let mut pcm = [[0.0; 2]; 480];
        buffer.read_coverage(0, &mut pcm);
        buffer.read_coverage(480, &mut pcm);
        let now = Instant::now();
        for start in [0, 960, 1440] {
            stats.dispatch.graph.observe(time(start, start), start, 480);
            stats.observe_at(&mut buffer, start, &pcm, false, now, now);
        }
        let mut out = Vec::new();
        stats
            .dispatch
            .graph
            .write_report(&mut out, "system", 1, 0)
            .unwrap();
        let report = String::from_utf8(out).unwrap();
        assert!(
            report.contains(
                "gap late: 0 packet 1 prior accepted [0, 480, 0], next accepted [0, 0, 0]"
            )
        );
    }

    #[test]
    fn late_pairs_keep_a_rejected_successor_after_the_trace_fills() {
        let mut stats = Stats::default();
        stats.enable_trace();
        let total = LateFrames::default();
        for n in 0..=(MAX_GAPS as u64 + 2) {
            let first = n * 960;
            stats.observe(time(first, first), first, 480);
            stats.observe_late(n, n != MAX_GAPS as u64 + 1, total, total);
        }
        let trace = stats.trace.as_ref().unwrap();
        assert_eq!(trace.len(), MAX_GAPS);
        let last = trace.last().unwrap();
        assert_eq!(last.packet, MAX_GAPS as u64);
        assert!(last.late.unwrap()[1].accepted);
        assert!(!last.following_late.unwrap().accepted);
    }

    #[test]
    fn late_pairs_capture_only_the_successor_push() {
        let mut stats = super::super::EndpointStats::default();
        let mut buffer = ClockedInput::default();
        stats.dispatch.graph.enable_trace();
        let mut pcm = [[0.0; 2]; 480];
        let now = Instant::now();
        for start in [0, 960, 1440, 1920] {
            if start == 1440 {
                buffer.read_coverage(1440, &mut pcm);
            }
            stats.dispatch.graph.observe(time(start, start), start, 480);
            stats.observe_at(&mut buffer, start, &pcm, false, now, now);
        }
        let mut out = Vec::new();
        stats
            .dispatch
            .graph
            .write_report(&mut out, "system", 1, 0)
            .unwrap();
        let report = String::from_utf8(out).unwrap();
        assert!(report.contains("gap following: 0 packet 2 accepted [480, 0, 0]"));
    }

    #[test]
    fn late_pairs_never_infer_zero_from_an_unobserved_packet() {
        let mut stats = Stats::default();
        stats.enable_trace();
        stats.observe(time(0, 0), 0, 480);
        stats.observe(time(960, 960), 960, 480);
        stats.observe_late(1, true, LateFrames::default(), LateFrames::default());
        let mut out = Vec::new();
        stats.write_report(&mut out, "system", 1, 0).unwrap();
        assert!(
            String::from_utf8(out)
                .unwrap()
                .contains("gap late: 0 packet 1 unavailable")
        );
    }

    fn trace(stats: &mut Stats, cycle: u64, first: u64, samples: &[studio_media::Stereo]) {
        let current = Stats::test_boundary(time(cycle, cycle), first, samples.len() as u64);
        stats.trace_zeros(&current, samples);
    }

    #[test]
    fn stereo_return_separates_missing_unchecked_and_replaced_positions() {
        let mut stats = Stats::default();
        stats.enable_trace();
        for (i, start) in [0, 256, 384, 512].into_iter().enumerate() {
            let sample = if i == 0 { [1.0; 2] } else { [0.0; 2] };
            trace(&mut stats, start, start, &[sample; 128]);
            stats.observe(time(start, start), start, 128);
            stats.accept_clock(i as u64);
        }
        let mut input = ClockedInput::default();
        input.push(256, &[[0.0; 2]; 128], false).unwrap();
        input.push(384, &[[0.0, 1.0]; 64], false).unwrap();
        let mut pcm = [[0.0; 2]; 480];
        let coverage = input.read_coverage(0, &mut pcm);
        stats.observe_zero_read(0, &pcm, &coverage);
        let mut output = Vec::new();
        stats.write_stereo_returns(&mut output, "system").unwrap();
        assert_eq!(
            String::from_utf8(output).unwrap(),
            "system stereo zero run after gap 0 began at packet 1. Retained frames 384 (accepted packet count 3). Before gain at those positions, 128 frames were zero on both channels, 64 had signal, 32 were missing and 160 were unchecked.\n"
        );
    }

    #[test]
    fn stereo_return_requires_the_exact_accepted_delivery() {
        let mut stats = Stats::default();
        stats.enable_trace();
        for (n, start, frame) in [
            (0, 0, [1.0; 2]),
            (1, 256, [0.0; 2]),
            (2, 256, [0.0; 2]),
            (3, 512, [1.0, 0.0]),
            (4, 640, [0.0; 2]),
            (5, 896, [0.0; 2]),
        ] {
            trace(&mut stats, n, start, &[frame; 128]);
            stats.observe(time(n, n), start, 128);
            if n != 1 {
                stats.accept_clock(n);
            }
        }
        let mut output = Vec::new();
        stats.write_deliveries(&mut output, "mic", 0).unwrap();
        let text = String::from_utf8(output).unwrap();
        assert_eq!(text.matches("stereo zero run after gap").count(), 1);
        assert!(text.contains("mic stereo zero run after gap 2 began at packet 5."));
        assert!(text.contains("0 were missing and 128 were unchecked."));
    }

    #[test]
    fn stereo_silence_requires_complete_received_positions() {
        use studio_core::audio::ClockedInput;

        let mut stats = Stats::default();
        stats.enable_trace();
        let mut input = ClockedInput::default();
        let silent = [[0.0; 2]; 128];
        let mut pcm = [[0.0; 2]; 480];
        for i in 0..3 {
            let start = 128 * i;
            trace(&mut stats, start, start, &silent);
            stats.observe(time(start, start), start, 128);
            if i != 0 {
                stats.accept_clock(i);
            }
            input.push(start, &silent, false).unwrap();
        }
        let render = |stats: &Stats| {
            let mut out = Vec::new();
            stats.write_deliveries(&mut out, "system", 16).unwrap();
            String::from_utf8(out).unwrap()
        };
        assert!(!render(&stats).contains("stereo silence"));
        let coverage = input.read_coverage(0, &mut pcm);
        stats.observe_zero_read(0, &pcm, &coverage);
        assert!(render(&stats).contains(
            "system longest retained stereo silence: packet 1 count 2, start 112 frames 256."
        ));
        for mixed in [
            [0, 0, 0, 255, 1],
            [0, 0, 0, 255, 0],
            [1, 0, 0, 255, 0],
            [0, 1, 0, 255, 0],
        ] {
            stats.zero_packets.runs[0].mixed = mixed;
            assert!(!render(&stats).contains("stereo silence"));
        }
    }

    #[test]
    fn stereo_silence_excludes_rejected_zero_and_unread_hole() {
        use studio_core::audio::ClockedInput;

        let mut endpoint = super::super::EndpointStats::default();
        endpoint.dispatch.graph.enable_trace();
        endpoint.dispatch.rejected = Some(Default::default());
        let mut input = ClockedInput::default();
        // Packet 2 repeats the return timestamp with different PCM. Only
        // packets 3 and 4 should contribute received silence across frame 480.
        for (i, start) in [0, 256, 256, 384, 512, 640, 768, 896]
            .into_iter()
            .enumerate()
        {
            let value = if (2..=4).contains(&i) { 0.0 } else { 0.25 };
            let samples = [[value; 2]; 128];
            let graph = &mut endpoint.dispatch.graph;
            trace(graph, start, start, &samples);
            graph.observe(time(start, start), start, 128);
            endpoint.observe(&mut input, start, &samples, false);
        }
        assert_eq!(endpoint.rejected, 1);
        assert_eq!(endpoint.dispatch.rejected_repeat_after_gap, 1);
        assert_eq!(endpoint.dispatch.repeat_positions, Some([0, 128, 0]));
        assert_eq!(endpoint.dispatch.repeat_windows.open, 128);
        assert_eq!(endpoint.dispatch.repeat_windows.intact, 1);

        let graph = &mut endpoint.dispatch.graph;
        let mut pcm = [[0.0; 2]; 480];
        for start in [0, 480] {
            let coverage = input.read_coverage(start, &mut pcm);
            let missing: Vec<_> = coverage.missing_offsets().collect();
            let expected = if start == 0 { 128..256 } else { 0..0 };
            let expected: Vec<_> = expected.collect();
            assert_eq!(missing, expected);
            graph.observe_zero_read(start, &pcm, &coverage);
            for (i, frame) in pcm.into_iter().enumerate() {
                let zero = matches!(start + i as u64, 128..256 | 384..640);
                assert_eq!(frame, [if zero { 0.0 } else { 0.25 }; 2]);
            }
        }
        assert_eq!(graph.zero_packets.runs.len(), 1);
        let mut out = Vec::new();
        graph.write_deliveries(&mut out, "system", 0).unwrap();
        let text = String::from_utf8(out).unwrap();
        assert!(text.contains(
            "system longest retained stereo silence: packet 3 count 2, start 384 frames 256."
        ));
    }

    #[test]
    fn stereo_silence_keeps_the_earliest_longest_retained_match() {
        let mut stats = Stats::default();
        stats.enable_trace();
        for (i, frames) in [64, 128, 128, 256].into_iter().enumerate() {
            let start = i as u64 * 480;
            let left = if i == 3 { 0.1 } else { 0.0 };
            trace(&mut stats, start, start, &vec![[left, 0.0]; frames]);
            stats.observe(time(start, start), start, frames as u64);
            stats.accept_clock(i as u64);
            stats.zero_packets.runs[i].mixed[3] = frames as u64;
        }
        let mut out = Vec::new();
        stats.write_deliveries(&mut out, "mic", 0).unwrap();
        let text = String::from_utf8(out).unwrap();
        assert_eq!(text.matches("stereo silence").count(), 1);
        assert!(text.contains(
            "mic longest retained stereo silence: packet 1 count 1, start 480 frames 128."
        ));
    }

    #[test]
    fn delivery_scheduler_keeps_unavailable_and_measured_zero_distinct() {
        let mut stats = Stats::default();
        stats.enable_trace();
        for i in 0..=8 {
            let level = if i == 0 { 0.0 } else { 0.1 };
            trace(&mut stats, i, i, &[[level, level]]);
            stats.observe(time(i, i), i, 1);
        }
        assert!(stats.controls[0].dispatch.is_none());
        stats.controls[0].dispatch = Some(DeliveryTiming {
            prior_producer: Duration::from_nanos(3),
            next_return: Duration::from_nanos(50),
            next_dispatch: Duration::from_nanos(54),
            timing: DispatchTiming {
                elapsed: Duration::from_nanos(52),
                runtime_ns: 2,
                runnable_wait_ns: 0,
                timeslices: 1,
            },
        });
        let mut out = Vec::new();
        stats.write_deliveries(&mut out, "system", 0).unwrap();
        let text = String::from_utf8(out).unwrap();
        assert!(text.ends_with(concat!(
            "system delivery scheduler: 2 pairs\n",
            "system delivery dispatch: packet 0 unavailable\n",
            "system delivery dispatch: packet 8 prior producer 3 ns, next return 50 ns, next dispatch 54 ns, ",
            "elapsed 52 ns, CPU 2 ns, runnable wait 0 ns, timeslices 1\n"
        )));
    }

    #[test]
    fn last_inputs_follow_dispatch_order_even_when_raw_clocks_disagree() {
        let mut graph = super::super::EndpointStats::default();
        graph.dispatch.graph.observe(time(77, 88), 1050, 480);
        let mic = graph.dispatch.graph.previous.unwrap();
        let mut system = mic;
        system.first = 990;
        system.dispatch += Duration::from_millis(8);
        system.requeued = system.dispatch - Duration::from_micros(2);
        let mut out = Vec::new();
        last_batches(&mut out, system, mic, 1000).unwrap();
        let text = String::from_utf8(out).unwrap();
        assert!(text.starts_with("microphone last input:"));
        assert!(text.contains("starts -10 for 480 frames, producer 2000 ns"));
        assert!(text.ends_with("Last input batches: 8000000 ns apart, unavailable\n"));
        let mut same = Vec::new();
        last_batches(&mut same, mic, mic, 1000).unwrap();
        assert!(same.ends_with(b"Last input batches: 0 ns apart, unavailable\n"));
    }

    #[test]
    fn interrupted_deliveries_require_tracing_and_a_submitted_timeline() {
        let mut stats = [
            super::super::EndpointStats::default(),
            super::super::EndpointStats::default(),
        ];
        let mut out = Vec::new();
        interrupted_deliveries(&mut out, &stats, Some(100), 1).unwrap();
        for endpoint in &mut stats {
            let graph = &mut endpoint.dispatch.graph;
            graph.enable_trace();
            trace(graph, 42, 98, &[[0.0, 0.1]; 4]);
            graph.observe(time(42, 42), 98, 4);
            endpoint.observe(&mut Default::default(), 98, &[[0.0, 0.1]; 4], false);
        }
        interrupted_deliveries(&mut out, &stats, None, 1).unwrap();
        interrupted_deliveries(&mut out, &stats, Some(100), 0).unwrap();
        assert!(out.is_empty());
        let anchor = interrupted_deliveries(&mut out, &stats, Some(100), 1).unwrap();
        assert_eq!(anchor, stats[0].dispatch.graph.previous.map(|p| p.dispatch));
        let result = String::from_utf8(out).unwrap();
        assert!(result.starts_with("Interrupted deliveries: 1 submitted pictures\n"));
        assert!(result.contains("Interrupted mix clock: 58 frames from last system cycle\n"));
        for name in ["system", "microphone"] {
            assert!(result.contains(&format!(
                "{name} interrupted input: 1 packets, 4 raw frames, min 4, max 4"
            )));
            assert!(result.contains(&format!(
                "{name} zero packet: 0 starts -2 for 4 frames, channels 1"
            )));
            assert!(result.contains(&format!("{name} control pairs: 0 retained, 0 omitted")));
        }
        assert!(interrupted_deliveries(&mut &mut [0u8; 1][..], &stats, Some(100), 1).is_err());
    }

    #[test]
    fn dispatch_spans_keep_both_signs_and_packets_from_a_single_poll() {
        let mut stats = Stats::default();
        let anchor = Instant::now() + Duration::from_millis(5);
        let mut out = Vec::new();
        stats
            .write_dispatch_spans(&mut out, "system", anchor)
            .unwrap();
        assert!(out.is_empty());
        stats.enable_trace();
        for (i, ms) in [3, 6, 6].into_iter().enumerate() {
            let start = (i as u64) * 960;
            let at = anchor - Duration::from_millis(5) + Duration::from_millis(ms);
            stats.observe_boundary(Boundary {
                dequeued: at,
                requeued: at,
                dispatch: at,
                delivered: at,
                ..Stats::test_boundary(time(start, start), start, 480)
            });
        }
        stats
            .write_dispatch_spans(&mut out, "system", anchor)
            .unwrap();
        assert_eq!(
            String::from_utf8(out).unwrap(),
            concat!(
                "system dispatch spans: 2 intervals from first final dispatch\n",
                "system dispatch span: 0 packet 1 from -2000000 to 1000000 ns\n",
                "system dispatch span: 1 packet 2 from 1000000 to 1000000 ns\n"
            )
        );
    }

    #[test]
    fn interrupted_gaps_keep_signed_offsets_and_worker_observations() {
        let mut stats = std::array::from_fn(|_| super::super::EndpointStats::default());
        for endpoint in &mut stats {
            endpoint.dispatch.graph.enable_trace();
            let now = Instant::now();
            for start in [0, 960, 2160] {
                endpoint
                    .dispatch
                    .graph
                    .observe(time(start, start * 2), start, 480);
                endpoint.dispatch.native.observe(start, 480, now);
                endpoint.observe_at(
                    &mut Default::default(),
                    start,
                    &[[0.1, 0.1]; 480],
                    false,
                    now,
                    now,
                );
            }
        }
        let mut out = Vec::new();
        interrupted_deliveries(&mut out, &stats, Some(500), 1).unwrap();
        let result = String::from_utf8(out).unwrap();
        for name in ["system", "microphone"] {
            for detail in [
                "interrupted gaps: 2 intervals, first -20+480, widest 940+720",
                "gap trace: 2 intervals, 0 omitted",
                "dispatch spans: 2 intervals from first final dispatch",
                "gap position: 0 starts -20 for 480 frames",
                "gap cycles: 960 to 2160, missing 720 input frames",
                "gap buffer: 1 prior 480 frames",
                "gap handoff: 1 prior producer",
                "gap dispatch: 1 unavailable",
                "gap worker: 1 unavailable",
                "gap polls: 2 pairs",
                "gap poll: 1 unavailable",
                "dequeue: 0 late intervals",
                "delivery: 0 late intervals",
            ] {
                assert!(result.contains(&format!("{name} {detail}")), "{detail}");
            }
        }
    }

    #[test]
    fn zero_packets_require_a_whole_channel_and_explicit_tracing() {
        let mut stats = Stats::default();
        trace(&mut stats, 100, 1, &[[0.0, 0.0]]);
        assert_eq!(stats.zero_packets.capacity(), 0);
        stats.enable_trace();
        trace(&mut stats, 100, 2, &[]);
        trace(&mut stats, 100, 3, &[[0.0, 1.0], [0.001, 0.0]]);
        trace(&mut stats, 100, 5, &[[0.0, 0.0], [-0.0, 0.1]]);
        trace(&mut stats, 100, 7, &[[0.5, 0.0]]);
        trace(&mut stats, 100, 8, &[[0.0, 0.0]; 512]);
        let packets: Vec<_> = stats
            .zero_packets
            .iter()
            .map(|p| (p.first, p.frames, p.channels))
            .collect();
        assert_eq!(packets, [(5, 2, 1), (7, 1, 2), (8, 512, 3)]);
    }

    #[test]
    fn longest_silent_return_uses_frames_and_a_confirmed_successor() {
        let mut stats = Stats::default();
        assert_eq!(stats.longest_silent_return(), None);
        stats.enable_trace();
        let stereo = [1.0, 1.0];
        let left = [0.0, 1.0];
        let right = [1.0, 0.0];
        for (cycle, (first, frame, length)) in [
            (0, stereo, 1),
            (480, left, 1),
            (481, left, 1),
            (482, stereo, 1),
            (0, stereo, 1),
            (480, right, 3),
            (483, stereo, 1),
            (960, left, 3),
            (963, stereo, 1),
            (1440, right, 9),
        ]
        .into_iter()
        .enumerate()
        {
            trace(&mut stats, cycle as u64, first, &vec![frame; length]);
            stats.observe(time(cycle as u64, cycle as u64), first, length as u64);
        }
        assert_eq!(stats.trace.as_ref().unwrap().len(), 4);
        assert_eq!(
            stats.longest_silent_return(),
            Some(SilentReturn {
                gap: 1,
                side: "right",
                packets: 1,
                frames: 3,
            })
        );
        stats.zero_packets.omitted = 1;
        assert_eq!(stats.longest_silent_return(), None);
    }

    #[test]
    fn silent_return_read_distinguishes_missing_replaced_and_unchecked_samples() {
        let mut stats = Stats::default();
        stats.enable_trace();
        for (n, start, sample) in [
            (0, 0, [1.0, 1.0]),
            (1, 720, [0.0, 1.0]),
            (2, 1200, [0.0, 1.0]),
            (3, 1680, [1.0, 1.0]),
        ] {
            trace(&mut stats, n, start, &[sample; 480]);
            stats.observe(time(n, n), start, 480);
            stats.accept_clock(n);
        }
        let span = stats.longest_silent_return().unwrap();
        assert_eq!(span.packets, 2);
        let mut input = ClockedInput::default();
        let mut pcm = [[0.0; 2]; 480];
        // A replacement at the same position has the opposite silent side.
        input.push(960, &[[1.0, 0.0]; 240], false).unwrap();
        let coverage = input.read_coverage(960, &mut pcm);
        stats.observe_zero_read(960, &pcm, &coverage);
        stats.observe_zero_read(960, &pcm, &coverage);
        assert_eq!(
            stats.silent_return_read(&span),
            Some([0, 0, 240, 0, 240, 480])
        );
    }

    #[test]
    fn partial_clock_acceptance_cannot_report_the_whole_raw_return() {
        let mut stats = Stats::default();
        stats.enable_trace();
        for (n, start, sample) in [
            (0, 0, [1.0, 1.0]),
            (1, 480, [0.0, 1.0]),
            (2, 481, [0.0, 1.0]),
            (3, 482, [1.0, 1.0]),
        ] {
            trace(&mut stats, n, start, &[sample]);
            stats.observe(time(n, n), start, 1);
            if n != 2 {
                stats.accept_clock(n);
            }
        }
        let span = stats.longest_silent_return().unwrap();
        assert_eq!(stats.silent_return_read(&span), None);
    }

    #[test]
    fn silent_return_requires_same_side_until_both_channels_resume() {
        let mut stats = Stats::default();
        stats.enable_trace();
        for (cycle, first, frame) in [
            (0, 0, [1.0, 1.0]),
            (1, 480, [0.0, 1.0]),
            (2, 481, [1.0, 0.0]),
            (3, 482, [1.0, 1.0]),
            (4, 960, [0.0, 0.0]),
            (5, 961, [1.0, 1.0]),
            (6, 1440, [1.0, 0.0]),
            (7, 0, [1.0, 1.0]),
            (8, 1920, [0.0, 1.0]),
            (9, 2400, [1.0, 1.0]),
        ] {
            trace(&mut stats, cycle, first, &[frame]);
            stats.observe(time(cycle, cycle), first, 1);
        }
        assert_eq!(stats.trace.as_ref().unwrap().len(), 5);
        assert_eq!(stats.longest_silent_return(), None);
    }

    #[test]
    fn silent_returns_match_delivery_indices_even_after_clock_resets() {
        let mut stats = Stats::default();
        assert_eq!(stats.silent_returns().next(), None);
        stats.enable_trace();
        for (cycle, first, frame) in [
            (0, 0, [1.0, 1.0]),
            (1, 480, [0.0, 1.0]),
            (2, 0, [1.0, 1.0]),
            (3, 480, [1.0, 1.0]),
            (4, 481, [0.0, 0.0]),
            (5, 960, [1.0, 0.0]),
            (6, 1440, [0.0, 0.0]),
        ] {
            trace(&mut stats, cycle, first, &[frame]);
            stats.observe(time(cycle, cycle), first, 1);
            if cycle < 6 {
                let late = LateFrames::default();
                stats.observe_late(cycle, cycle != 5, late, late);
            }
        }
        let matches: Vec<_> = stats.silent_returns().collect();
        let expected = [(0, 1, Some(true)), (2, 2, Some(false)), (3, 3, None)];
        assert_eq!(matches, expected);
    }

    #[test]
    fn zero_packet_neighbors_are_actual_deliveries_including_timestamp_resets() {
        let mut stats = Stats::default();
        stats.enable_trace();
        for (cycle, first, level) in [
            (10, 100, 0.0),
            (20, 103, 0.0),
            (30, 98, 0.5),
            (40, 100, 0.0),
        ] {
            trace(&mut stats, cycle, first, &[[level, level]; 2]);
            stats.observe(time(cycle, cycle), first, 2);
        }
        let rows: Vec<_> = stats.zero_packets.iter().map(ZeroPacket::cycles).collect();
        assert_eq!(
            rows,
            [
                "packet 0 cycle 10, previous none, next 20 offset 1",
                "packet 1 cycle 20, previous 10 offset 1, next 30 offset -7",
                "packet 3 cycle 40, previous 30 offset 0, next none",
            ]
        );
    }

    #[test]
    fn controls_require_two_nonzero_contiguous_deliveries_at_fixed_indices() {
        let mut stats = Stats::default();
        assert_eq!(stats.controls.capacity(), 0);
        stats.enable_trace();
        for i in 0..=40 {
            let first = if i == 24 { 100 } else { i };
            let right = if matches!(i, 7 | 16) { 0.0 } else { 0.1 };
            trace(&mut stats, 200 + i, first, &[[0.5, right]]);
            stats.observe(time(200 + i, i), first, 1);
        }
        let observed: Vec<_> = stats
            .controls
            .iter()
            .map(|p| (p.sequence, p.first, p.frames, p.before, p.after))
            .collect();
        assert_eq!(observed, [(32, 32, 1, 231, 232), (40, 40, 1, 239, 240)]);
    }

    #[test]
    fn controls_are_bounded_independently_from_zero_packets() {
        let mut stats = Stats::default();
        stats.enable_trace();
        let capacity = stats.controls.capacity();
        for i in 0..=8 * (MAX_GAPS as u64 + 3) {
            trace(&mut stats, i, i, &[[0.1, 0.1]]);
            stats.observe(time(i, i), i, 1);
        }
        assert_eq!(stats.controls.capacity(), capacity);
        assert_eq!(stats.controls.len(), MAX_GAPS);
        assert_eq!(stats.omitted_controls, 3);
        assert_eq!(stats.zero_packets.len(), 0);
    }

    #[test]
    fn zero_packet_trace_keeps_all_short_runs_and_fixed_storage() {
        let mut stats = Stats::default();
        stats.enable_trace();
        let capacity = stats.zero_packets.capacity();
        assert_eq!(capacity, MAX_GAPS);
        for i in 0..=4096 {
            trace(&mut stats, i, i, &[[0.0, 0.0]]);
            stats.observe(time(i, i), i, 1);
            let packets = &stats.zero_packets;
            assert_eq!(packets.capacity(), capacity);
            assert_eq!(packets.len() as u64 + packets.omitted, i + 1);
            assert_eq!(packets.len(), (i as usize + 1).min(MAX_GAPS));
            if i < MAX_GAPS as u64 {
                assert!(packets.iter().map(|p| p.sequence).eq(0..=i));
            }
        }
        let ids: Vec<_> = stats.zero_packets.iter().map(|p| p.sequence).collect();
        assert!(ids[..16].iter().copied().eq(0..16));
        assert!(ids[16..48].iter().copied().eq((3831..4080).step_by(8)));
        assert!(ids[48..].iter().copied().eq(4081..=4096));
    }

    #[test]
    fn sampled_zeros_keep_actual_neighbors_and_scheduler_order() {
        let mut stats = Stats::default();
        stats.enable_trace();
        for i in 0..=144 {
            let level = if i % 2 == 0 { 0.5 } else { 0.0 };
            trace(&mut stats, i + 100, i * 2, &[[level, level]; 2]);
            stats.observe(time(i + 100, i), i * 2, 2);
        }
        let mut output = Vec::new();
        stats.write_deliveries(&mut output, "system", 4).unwrap();
        let output = String::from_utf8(output).unwrap();
        assert!(output.contains("system zero packets: 64 retained, 8 omitted"));
        assert!(output.contains("system zero sampling: 16 first, 32 rolling every 8, 16 last"));
        assert!(output.contains("system zero packet: 0 starts -2 for 2 frames, channels 3"));
        assert!(output.contains(
            "system zero cycles: 63 packet 143 cycle 243, previous 242 offset 0, next 244 offset 0"
        ));
        let mut dispatch = output
            .lines()
            .filter(|s| s.starts_with("system delivery dispatch:"));
        for p in stats.zero_packets.iter() {
            assert_eq!(p.previous, Some((p.cycle - 1, 0)));
            assert_eq!(p.next, Some((p.cycle + 1, 0)));
            assert_eq!(
                dispatch.next().unwrap(),
                format!(
                    "system delivery dispatch: packet {} unavailable",
                    p.sequence
                )
            );
        }
        assert_eq!(dispatch.next(), None);
    }

    #[test]
    fn shared_trace_only_contains_relative_recording_gaps() {
        use studio_core::audio::{FRAMES, SharedGaps, TimelineBuffer};
        let origin = u64::MAX - 10_000;
        let mut levels = super::super::Levels {
            origin: Some(origin),
            ..Default::default()
        };
        assert_eq!(mix_trace(&levels), None);
        levels.shared = SharedGaps::traced();
        assert_eq!(
            mix_trace(&levels).unwrap(),
            "Shared mix trace: 0 intervals, 0 omitted"
        );
        let mut source = TimelineBuffer::default();
        source.push(origin + 90, &[[0.0; 2]; 10]);
        for start in [origin, origin + FRAMES as u64] {
            let block = source.read_coverage(start, &mut [[0.0; 2]; FRAMES]);
            levels.shared.observe(&block, &block).unwrap();
        }
        assert_eq!(
            mix_trace(&levels).unwrap(),
            concat!(
                "Shared mix trace: 2 intervals, 0 omitted\n",
                "Shared mix gap: 0 starts 0 for 90 frames\n",
                "Shared mix gap: 1 starts 100 for 860 frames"
            )
        );
    }

    #[test]
    fn first_zero_return_keeps_its_own_clock_result() {
        for (traced, accepted) in [(false, false), (false, true), (true, false), (true, true)] {
            let mut stats = Stats::default();
            if traced {
                stats.enable_trace();
            }
            stats.observe(time(0, 0), 0, 128);
            stats.note_return_clock(!accepted);
            assert_eq!(stats.snapshot().first_empty_zero_accepted, None);
            for (first, result) in [(416, accepted), (800, !accepted)] {
                let mut edge = Stats::test_boundary(time(first, first * 2), first, 128);
                edge.native.reasons = GapReasons::EMPTY_SIZED;
                stats.observe_samples(edge, &[[0.0; 2]; 128], 960);
                stats.note_return_clock(result);
                stats.note_return_clock(!result);
                assert_eq!(stats.snapshot().first_empty_zero_accepted, Some(accepted));
            }
        }
    }

    #[test]
    fn first_zero_return_keeps_already_consumed_positions_unchecked() {
        for consumed in [480, 960] {
            let mut stats = Stats::default();
            stats.observe(time(0, 0), 0, 128);
            let mut edge = Stats::test_boundary(time(416, 832), 416, 128);
            edge.native.reasons = GapReasons::EMPTY_SIZED;
            stats.observe_samples(edge, &[[0.0; 2]; 128], consumed);
            assert_eq!(stats.pending_zero_read(), consumed == 480);
            let mut input = ClockedInput::default();
            let mut pcm = [[0.0; 2]; 480];
            // Replaying a block that was consumed before delivery cannot
            // turn a previously unchecked prefix into a measured loss.
            for first in [0, 480] {
                let coverage = input.read_coverage(first, &mut pcm);
                stats.observe_zero_read(first, &pcm, &coverage);
            }
            let read = stats.snapshot().first_empty_zero_read.unwrap();
            assert_eq!(read.unchecked, if consumed == 480 { 64 } else { 128 });
            assert_eq!(read.missing, 128 - read.unchecked);
            assert!(!stats.pending_zero_read());
        }
    }

    #[test]
    fn first_zero_return_counts_only_observed_positions_once() {
        for traced in [false, true] {
            let mut stats = Stats::default();
            if traced {
                stats.enable_trace();
            }
            stats.observe(time(0, 0), 0, 128);
            assert!(stats.snapshot().first_empty_zero_read.is_none());
            for first in [416, 800] {
                let mut edge = Stats::test_boundary(time(first, first * 2), first, 128);
                edge.native.reasons = GapReasons::EMPTY_SIZED;
                stats.observe_samples(edge, &[[0.0; 2]; 128], 0);
            }
            assert!(stats.pending_zero_read());
            let mut input = ClockedInput::default();
            input.push(416, &[[0.0; 2]; 64], false).unwrap();
            input.push(480, &[[1.0, 0.0]; 32], false).unwrap();
            let mut pcm = [[0.0; 2]; 480];
            let coverage = input.read_coverage(0, &mut pcm);
            stats.observe_zero_read(0, &pcm, &coverage);
            stats.observe_zero_read(0, &pcm, &coverage);
            assert_eq!(stats.snapshot().first_empty_zero_read.unwrap().unchecked, 64);
            let coverage = input.read_coverage(480, &mut pcm);
            stats.observe_zero_read(480, &pcm, &coverage);
            assert!(!stats.pending_zero_read());
            assert_eq!(
                stats.snapshot().first_empty_zero_read.unwrap(),
                crate::ZeroReturnRead {
                    zero: 64,
                    signal: 32,
                    missing: 32,
                    unchecked: 0,
                }
            );
            let mut report = Vec::new();
            stats.write_report(&mut report, "system", 2, 0).unwrap();
            assert!(String::from_utf8(report).unwrap().contains(
                "system first zero return positions: before gain 64 zero, 32 with signal, 32 missing, 0 unchecked"
            ));
        }
    }

    #[test]
    fn count_empty_zero_returns_before_clock_acceptance_without_retaining_samples() {
        for traced in [false, true] {
            let mut stats = Stats::default();
            if traced {
                stats.enable_trace();
            }
            let mut deliver = |first, reasons, samples: &[[f32; 2]]| {
                let clock = time(first, first * 2);
                let mut edge = Stats::test_boundary(clock, first, samples.len() as u64);
                edge.native.reasons = reasons;
                stats.observe_samples(edge, samples, 0);
            };
            let zero = [[0.0, -0.0]; 128];
            deliver(0, GapReasons::EMPTY_SIZED, &zero);
            deliver(128, GapReasons::EMPTY_SIZED, &zero);
            deliver(384, GapReasons::HEADER, &zero);
            let mut signal = zero;
            signal[127][1] = f32::MIN_POSITIVE;
            deliver(640, GapReasons::EMPTY_SIZED, &signal);
            for i in 0..65 {
                deliver(896 + i * 256, GapReasons::EMPTY_SIZED, &zero);
            }
            deliver(896 + 65 * 256, GapReasons::EMPTY_SIZED, &zero[..64]);
            let summary = stats.snapshot();
            assert_eq!(summary.empty_marked, 67);
            assert_eq!(summary.empty_zero_returns, 66);
            assert_eq!(summary.empty_zero_return_frames, 65 * 128 + 64);
            let mut report = Vec::new();
            stats.write_report(&mut report, "system", 68, 0).unwrap();
            let report = String::from_utf8(report).unwrap();
            assert!(report.contains("system all-zero returns: 66 of 67 EMPTY-marked gaps"));
            assert!(report.contains("8384 raw frames before clock acceptance"));
        }
    }

    #[test]
    fn pause_markers_clip_empty_spans_on_the_same_gap() {
        let mut stats = Stats::default();
        let span = EmptySpan::Positioned {
            first: 928,
            frames: 800,
            chunks: 1,
        };
        assert_eq!(stats.observe_empty_span(1440, 960, span, false), Some(512));
        assert_eq!(stats.snapshot().pause_empty_marked, 0);
        assert_eq!(stats.observe_empty_span(1440, 960, span, true), Some(512));
        assert_eq!(stats.observe_empty_span(2400, 480, span, true), Some(0));
        assert_eq!(
            stats.observe_empty_span(2880, 480, EmptySpan::Clock, true),
            None
        );
        let summary = stats.snapshot();
        assert_eq!(summary.pause_empty_marked, 3);
        assert_eq!(summary.pause_empty_positioned, 1440);
        assert_eq!(summary.pause_empty_overlap, 512);
    }

    #[test]
    fn pause_markers_trace_return_across_the_whole_handoff() {
        let mut stats = Stats::default();
        stats.enable_trace();
        let ns = Duration::from_nanos;
        let base = Instant::now();
        for i in 0..3 {
            let mut edge = Stats::test_boundary(time(i * 960, i * 1920), i * 960, 480);
            edge.dequeued = base + ns(100 * i);
            edge.requeued = edge.dequeued + ns(7);
            edge.dispatch = edge.requeued + ns(13);
            edge.delivered = edge.dispatch + ns(23);
            if i == 2 {
                edge.native.reasons = GapReasons::PAUSE;
            }
            stats.observe_boundary(edge);
        }
        let mut report = Vec::new();
        stats.write_report(&mut report, "system", 2, 0).unwrap();
        let text = String::from_utf8(report).unwrap();
        let mut lines = text
            .lines()
            .filter(|s| s.starts_with("system pause return:"));
        let parts: Vec<_> = lines.next().unwrap().split_whitespace().collect();
        assert!(lines.next().is_none());
        assert_eq!(parts[3], "1");
        let [a, b, c, d] = [5, 7, 10, 12].map(|i| parts[i].parse::<i128>().unwrap());
        assert!(a <= b);
        assert_eq!((c - a, d - b), (43, 43));
    }

    #[test]
    fn consecutive_gap_runs_end_on_tolerance_repeats_and_backwards_steps() {
        let mut stats = Stats::default();
        // Forward gaps start at 960, 1920, 3456, 4416 and 5360.
        // A 96-frame offset is still contiguous for this diagnostic.
        for first in [0, 960, 1920, 2496, 3456, 3456, 4416, 4400, 5360] {
            stats.observe(time(first, first), first, 480);
        }
        let snapshot = stats.snapshot();
        assert_eq!(snapshot.gap_runs, 4);
        assert_eq!(snapshot.longest_gap_run, 2);
    }

    #[test]
    fn unmarked_gap_widths_exclude_marked_packets_and_survive_trace_limits() {
        for traced in [false, true] {
            let mut stats = Stats::default();
            if traced {
                stats.enable_trace();
            }
            let mut first = 0;
            for i in 0..=70 {
                if i != 0 {
                    first += 480
                        + match i {
                            1 => 96,
                            2 => 2048,
                            70 => 960,
                            _ => 480,
                        };
                }
                let mut edge = Stats::test_boundary(time(first, first * 2), first, 480);
                edge.native.reasons = match i {
                    2 => GapReasons::PAUSE,
                    3 => GapReasons::HEADER,
                    _ => GapReasons::default(),
                };
                stats.observe_boundary(edge);
            }
            let summary = stats.snapshot();
            assert_eq!(summary.unmarked, 67);
            assert_eq!(summary.unmarked_gap_frames, 66 * 480 + 960);
            assert_eq!(summary.widest_unmarked_frames, 960);
            assert_eq!(summary.pause_gap_frames, 2048);
            let mut report = Vec::new();
            stats.write_report(&mut report, "system", 69, 0).unwrap();
            assert!(String::from_utf8(report).unwrap().contains(
                "system unmarked gap frames: 32640 raw frames before mixing, widest 960 frames"
            ));
        }
    }

    #[test]
    fn pause_markers_survive_trace_limits_and_do_not_need_tracing() {
        for traced in [false, true] {
            let mut stats = Stats::default();
            if traced {
                stats.enable_trace();
            }
            for first in [0, 576] {
                let mut edge = Stats::test_boundary(time(first, first * 2), first, 480);
                edge.native.reasons = GapReasons::PAUSE;
                stats.observe_boundary(edge);
            }
            assert_eq!(stats.snapshot().pause_marked, 0);
            assert_eq!(stats.snapshot().pause_gap_frames, 0);
            for i in 1..=70 {
                // The extra width comes after the bounded trace has filled.
                let first = 576 + i * 960 + if i == 70 { 240 } else { 0 };
                let mut edge = Stats::test_boundary(time(first, first * 2), first, 480);
                edge.native.reasons = match i {
                    1 => GapReasons::HEADER,
                    2 => GapReasons::default(),
                    _ => GapReasons::PAUSE,
                };
                stats.observe_boundary(edge);
            }
            let summary = stats.snapshot();
            assert_eq!(summary.gap_runs, 1);
            assert_eq!(summary.longest_gap_run, 70);
            assert_eq!(summary.pause_marked, 68);
            assert_eq!(summary.pause_gap_frames, 68 * 480 + 240);
            assert_eq!(summary.unmarked, 1);
            let mut report = Vec::new();
            stats.write_report(&mut report, "system", 70, 0).unwrap();
            let text = String::from_utf8(report).unwrap();
            assert_eq!(
                text.matches("system input return:").count(),
                if traced { 2 } else { 0 }
            );
            assert_eq!(
                text.matches("system pause return:").count(),
                if traced { MAX_GAPS - 2 } else { 0 }
            );
            assert!(
                text.contains("system pause markers: 68 of 70 forward gaps with a stream pause")
            );
            assert!(text.contains("system pause gap frames: 32880 raw frames before mixing"));
            assert_eq!(
                text.contains("system raw gap stream pauses: 68 of 70 gaps"),
                traced
            );
        }
    }

    fn time(cycle: u64, ticks: u64) -> GraphTime {
        GraphTime {
            cycle,
            ticks,
            rate: (1, 96_000),
        }
    }

    #[test]
    fn peak_poll_offsets_are_signed_and_omit_untraced_inputs() {
        let base = Instant::now();
        let mut stats = Stats::default();
        assert!(stats.clock_trace("system", base).is_none());
        stats.enable_trace();
        assert_eq!(
            stats.clock_trace("system", base).unwrap(),
            "system gap clocks: 0 intervals\nsystem gap pictures: 0 intervals"
        );
        for i in 0..4 {
            let at = base + Duration::from_millis(i * 20);
            stats.observe_boundary(Boundary {
                native: Native::default(),
                graph: time(960 * i, 960 * i),
                first: 960 * i,
                frames: 480,
                dequeued: at,
                requeued: at,
                dispatch: at,
                scheduler: None,
                delivered: at + Duration::from_millis(1),
            });
        }
        assert_eq!(
            stats
                .clock_trace("system", base + Duration::from_millis(21))
                .unwrap()
                .split("\nsystem gap pictures:")
                .next()
                .unwrap(),
            "system gap clocks: 3 intervals\nsystem gap clock: 0 peak poll minus prior delivery 20000000 ns\nsystem gap clock: 1 peak poll minus prior delivery 0 ns\nsystem gap clock: 2 peak poll minus prior delivery -20000000 ns"
        );
    }

    #[test]
    fn gap_pictures_close_on_each_delivery_and_keep_the_newest_comparison() {
        let base = Instant::now();
        let at = |ms| base + Duration::from_millis(ms);
        let mut stats = Stats::default();
        stats.enable_trace();
        let origin = u64::MAX - 50_000;
        let deliver = |stats: &mut Stats, ms, stamp| {
            stats.observe_boundary(Boundary {
                native: Native::default(),
                graph: time(stamp, stamp),
                first: origin + stamp,
                frames: 480,
                dequeued: at(ms),
                requeued: at(ms),
                dispatch: at(ms),
                scheduler: None,
                delivered: at(ms),
            })
        };
        deliver(&mut stats, 0, 0);
        stats.video_poll(at(1), origin, Some((1, origin + 80)));
        deliver(&mut stats, 10, 480); // contiguous, discard previous picture
        stats.video_poll(at(11), origin + 480, Some((2, origin + 800)));
        stats.video_poll(at(15), origin + 1440, Some((1, origin + 1200)));
        stats.video_poll(at(20), origin + 1440, None);
        deliver(&mut stats, 30, 1440);
        deliver(&mut stats, 30, 2400); // same drain, no opportunity to compare
        stats.video_poll(at(35), origin + 2400, None);
        deliver(&mut stats, 50, 3360);
        let report = stats.clock_trace("system", at(11)).unwrap();
        assert!(report.ends_with(concat!(
            "system gap pictures: 3 intervals\n",
            "system gap picture: 0 3 polls, 3 pictures, newest 240 samples from gap start, -240 vs latest audio, poll 5000000 ns after prior delivery\n",
            "system gap picture: 1 0 polls, 0 pictures\n",
            "system gap picture: 2 1 polls, 0 pictures"
        )));
    }

    #[test]
    fn neutral_spans_report_only_signed_positions_relative_to_the_gap() {
        let mut out = Vec::new();
        for (first, origin) in [(0, u64::MAX), (900, 900), (u64::MAX - 1024, 0)] {
            write_empty_span(
                &mut out,
                EmptySpan::Positioned {
                    first,
                    frames: 1024,
                    chunks: 2,
                },
                origin,
            )
            .unwrap();
        }
        for span in [
            EmptySpan::Untraced,
            EmptySpan::Clock,
            EmptySpan::Layout,
            EmptySpan::Corrupt,
            EmptySpan::Disjoint,
        ] {
            write_empty_span(&mut out, span, u64::MAX).unwrap();
        }
        assert_eq!(
            String::from_utf8(out).unwrap(),
            format!(
                "2 chunks 1024 frames at -{}\n2 chunks 1024 frames at 0\n2 chunks 1024 frames at {}\nuntraced\nclock\nlayout\ncorrupt\ndisjoint\n",
                u64::MAX,
                u64::MAX - 1024
            )
        );
    }

    #[test]
    fn native_gap_pairs_keep_both_packet_states_and_driver_resets_only_when_traced() {
        use studio_platform::linux::audio::Endpoint;
        let now = Instant::now();
        for traced in [false, true] {
            let mut stats = Stats::default();
            if traced {
                stats.enable_trace();
            }
            for (first, ticks, available, discontinuity) in [
                (0, 0, 3, false),
                (480, 960, 2, true),
                (1440, 2880, 0, false),
                (2400, 0, 1, true),
            ] {
                stats.observe_packet(
                    &Packet {
                        header: Default::default(),
                        queue: Default::default(),
                        matches_native: None,
                        order: None,
                        graph: time(first, ticks),
                        first_sample: first,
                        endpoint: Endpoint::Microphone,
                        samples: &[[0.1, 0.2]; 480],
                        discontinuity,
                        empty_span: Default::default(),
                        reasons: if discontinuity {
                            GapReasons::HEADER
                        } else {
                            Default::default()
                        },
                        dequeued: now,
                        requeued: now,
                        dispatch: now,
                        scheduler: None,
                        available,
                    },
                    now,
                    0,
                );
            }
            let mut bytes = Vec::new();
            stats.write_report(&mut bytes, "mic", 2, 0).unwrap();
            let text = String::from_utf8(bytes).unwrap();
            assert_eq!(stats.snapshot().unmarked, 1);
            assert!(
                text.contains("mic gap markers: 1 of 2 forward gaps without a discontinuity flag")
            );
            let rows = text
                .lines()
                .filter(|line| line.contains("gap native"))
                .collect::<Vec<_>>();
            if traced {
                assert_eq!(
                    rows,
                    [
                        "mic gap native pairs: 2 with reasons and empty spans",
                        "mic gap native: 0 packet 2 driver 960, available 2 to 0, discontinuity true to false, reasons header to none, empty none",
                        "mic gap native: 1 packet 3 driver unknown, available 0 to 1, discontinuity false to true, reasons none to header, empty none",
                    ]
                );
            } else {
                assert!(rows.is_empty());
            }
        }
    }

    #[test]
    fn wait_cycle_position_includes_conversion_uncertainty_at_both_edges() {
        for (bounds, expected) in [
            ((-10_430, -10_419), "after"),
            ((-10_430, -10_418), "uncertain"),
            ((10_418, 10_450), "uncertain"),
            ((10_419, 89_581), "inside"),
            ((10_419, 89_582), "uncertain"),
            ((110_418, 110_425), "uncertain"),
            ((110_419, 110_425), "before"),
        ] {
            assert_eq!(wait_cycle_position(bounds, 100_000), expected);
        }
        assert_eq!(wait_cycle_position((0, 0), 0), "uncertain");
    }

    #[test]
    fn wait_cycle_position_reports_the_event_exit_before_the_first_callback() {
        let mut stats = Stats::default();
        stats.enable_trace();
        for i in 0..2 {
            stats.observe(time(i * 960, i * 960), i * 960, 480);
        }
        let gap = &mut stats.trace.as_mut().unwrap()[0];
        let ns = Duration::from_nanos;
        let anchor = ClockAnchor {
            before: gap.dispatch[0],
            after: gap.dispatch[0] + ns(25),
            ns: 19_950_000,
        };
        gap.after = 960;
        let mut out = Vec::new();
        write_wait_cycle(&mut out, "system", 0, gap, &anchor).unwrap();
        assert!(out.is_empty());
        gap.native_poll = Some(NativePollTiming {
            poll_request_ms: 10,
            previous_publication: None,
            intervening_polls: 0,
            intervening_work: None,
            intervening_time: None,
            before_final_poll: ns(20),
            until_dequeue: ns(100_100),
            until_first_process: Some(ns(100_050)),
            first_process_cpu: None,
            phases: Some(studio_platform::linux::audio::NativePollPhases {
                wall_ns: [10, 100_000, 40],
                cpu_ns: None,
                wait_cpu_ns: None,
            }),
            input_after_first: None,
        });
        write_wait_cycle(&mut out, "system", 0, gap, &anchor).unwrap();
        assert_eq!(
            String::from_utf8(out).unwrap(),
            "system gap event wait: 0 exit 50005 to 50030 ns from cycle, cycle inside wait, 90 ns to dequeue\n"
        );
        gap.native_poll.as_mut().unwrap().until_first_process = Some(ns(100_049));
        let mut out = Vec::new();
        write_wait_cycle(&mut out, "system", 0, gap, &anchor).unwrap();
        assert!(out.is_empty());
    }

    #[test]
    fn gap_poll_trace_keeps_intervening_iterations_and_measured_zero() {
        let mut stats = Stats::default();
        stats.enable_trace();
        for i in 0..3 {
            stats.observe(time(i * 960, i * 960), i * 960, 480);
        }
        stats.trace.as_mut().unwrap()[1].native_poll = Some(NativePollTiming {
            poll_request_ms: 10,
            intervening_time: None,
            intervening_work: None,
            previous_publication: None,
            first_process_cpu: None,
            phases: None,
            input_after_first: None,
            intervening_polls: 2,
            before_final_poll: Duration::from_nanos(17),
            until_dequeue: Duration::ZERO,
            until_first_process: Some(Duration::ZERO),
        });
        let mut out = Vec::new();
        stats.write_report(&mut out, "system", 2, 0).unwrap();
        let text = String::from_utf8(out).unwrap();
        assert_eq!(
            text.lines()
                .filter(|s| s.starts_with("system gap poll"))
                .map(|s| s.split(", callback relative").next().unwrap())
                .collect::<Vec<_>>(),
            [
                "system gap polls: 2 pairs",
                "system gap poll: 0 unavailable",
                "system gap poll: 1 2 intervening, before final poll 17 ns, until dequeue 0 ns, intervening time unavailable, first callback 0 ns",
            ]
        );
    }

    #[test]
    fn traced_gap_splits_the_previous_buffer_hold_from_the_next_dequeue() {
        let base = Instant::now();
        let mut stats = Stats::default();
        stats.enable_trace();
        for (first, frames, us, hold) in [
            (0, 480, 0, 35),
            (480, 240, 10000, 82),
            (1440, 960, 30000, 10),
        ] {
            let dequeued = base + Duration::from_micros(us);
            stats.observe_boundary(Boundary {
                native: Native::default(),
                graph: time(first, first * 2),
                first,
                frames,
                dequeued,
                requeued: dequeued + Duration::from_micros(hold),
                dispatch: dequeued + Duration::from_micros(hold + 17),
                scheduler: None,
                delivered: dequeued + Duration::from_micros(hold + 17 + frames),
            });
        }
        assert_eq!(stats.packets, 3);
        assert_eq!(stats.total_hold, Duration::from_micros(127));
        assert_eq!(stats.peak_hold, Duration::from_micros(82));
        let rows = stats.trace.unwrap();
        assert_eq!(rows.len(), 1);
        assert_eq!((rows[0].prior_frames, rows[0].missing), (240, 720));
        assert_eq!(rows[0].prior.hold, Duration::from_micros(82));
        assert_eq!(rows[0].prior.producer, Duration::from_micros(17));
        assert_eq!(rows[0].prior.consumer, Duration::from_micros(240));
        assert_eq!(rows[0].next.hold, Duration::from_micros(10));
        assert_eq!(rows[0].next.producer, Duration::from_micros(17));
        assert_eq!(rows[0].next.consumer, Duration::from_micros(960));
        assert_eq!(rows[0].after_return, Duration::from_micros(19918));
        assert_eq!(rows[0].scheduler, None);
    }

    #[test]
    fn widest_gap_uses_missing_frames_and_keeps_all_steps_from_the_first_tie() {
        let mut stats = Stats::default();
        stats.observe(time(0, 0), 100, 960);
        assert_eq!(describe(stats.widest), "none");
        stats.observe(time(1088, 2176), 1188, 240); // 128 missing
        stats.observe(time(1808, 3616), 1908, 480); // 480 missing
        stats.observe(time(1792, 3200), 2868, 480); // tied after driver reset
        assert_eq!(
            describe(stats.first),
            "length 960 driver 1088 cycle 1088 timestamp 1088"
        );
        assert_eq!(
            describe(stats.widest),
            "length 240 driver 720 cycle 720 timestamp 720"
        );
    }

    #[test]
    fn positions_follow_packet_ends_across_preroll_and_repeated_timestamps() {
        let mut stats = Stats::default();
        stats.enable_trace();
        let origin = u64::MAX - 4096;
        stats.observe(time(0, 0), origin - 720, 240);
        stats.observe(time(480, 960), origin, 960);
        stats.observe(time(960, 1920), origin, 480);
        stats.observe(time(1440, 2880), origin + 720, 480);
        let trace = stats.trace.unwrap();
        assert_eq!(trace.len(), 2);
        assert_eq!((trace[0].position(origin), trace[0].missing), (-480, 480));
        assert_eq!((trace[1].position(origin), trace[1].missing), (480, 240));
    }

    #[test]
    fn gap_widths_use_the_prior_input_size_even_when_the_returning_size_changes() {
        for traced in [false, true] {
            let mut stats = Stats::default();
            if traced {
                stats.enable_trace();
            }
            for (first, size) in [
                (0, 128),
                (256, 256),
                (1024, 512),
                (1664, 64),
                (1824, 64),
                (0, 64),
            ] {
                stats.observe(time(first, first * 2), first, size);
            }
            let sizes = stats.snapshot().gap_packets;
            assert_eq!(
                (sizes.minimum_prior_frames, sizes.maximum_prior_frames),
                (128, 512)
            );
            assert_eq!((sizes.one, sizes.multiple, sizes.other), (1, 1, 1));
            assert!(sizes.covers(3));
            assert!(!sizes.covers(4));
            let mut out = Vec::new();
            stats.write_report(&mut out, "system", 3, 0).unwrap();
            let text = String::from_utf8(out).unwrap();
            assert_eq!(
                text.contains("system gap widths: prior packet 128 to 512 frames, one length 1, multiple lengths 1, other 1"),
                traced
            );
        }
    }

    #[test]
    fn first_and_last_packet_lengths_survive_period_changes_without_tracing() {
        let mut stats = Stats::default();
        assert_eq!(stats.snapshot().packet_endpoints, None);
        for (at, frames) in [(0, 512), (512, 128), (640, 128), (768, 512)] {
            stats.observe(time(at, at * 2), at, frames);
            assert_eq!(stats.snapshot().packet_endpoints, Some([512, frames]));
        }
        assert!(stats.trace.is_none());
    }

    #[test]
    fn traced_mix_origin_uses_the_first_graph_cycle_before_packet_correction() {
        let mut stats = Stats::default();
        stats.enable_trace();
        stats.observe(time(1000, 2000), 900, 480);
        let mut out = Vec::new();
        stats.write_report(&mut out, "microphone", 1, 500).unwrap();
        assert!(!String::from_utf8(out).unwrap().contains("Mix anchor"));
        stats.observe(time(1960, 3920), 1860, 480);
        for (origin, expected) in [(500, -500), (1200, 200)] {
            let mut out = Vec::new();
            stats
                .write_report(&mut out, "microphone", 1, origin)
                .unwrap();
            let line = format!("Mix anchor microphone: {expected} frames from first gap cycle");
            assert!(String::from_utf8(out).unwrap().lines().any(|s| s == line));
        }
    }

    #[test]
    fn late_prefix_timing_keeps_the_read_before_the_gap_was_known() {
        use studio_core::audio::LatePrefix;
        let mut stats = Stats::default();
        stats.enable_trace();
        let ns = Duration::from_nanos;
        let read = Instant::now();
        stats.observe(time(0, 0), 0, 128);
        stats.recovery_read(480, read - ns(12), read);
        stats.observe(time(950, 950), 950, 128);
        let gap = &mut stats.trace.as_mut().unwrap()[0];
        gap.dispatch[1] = read + ns(3);
        gap.next.hold = ns(5);
        gap.next.producer = ns(2);
        gap.next.consumer = ns(9);
        stats.observe_prefix(
            1,
            LatePrefix {
                first: 950,
                cursor: 960,
                end: 1078,
            },
        );
        stats.recovery_read(960, read + ns(100), read + ns(101));
        let mut out = Vec::new();
        stats.write_report(&mut out, "system", 1, 480).unwrap();
        let report = String::from_utf8(out).unwrap();
        assert!(report.contains(
            "system prefix timing: 0 block 0 due -12, dequeue -4, dispatch 3, delivery 12 ns from read start\n"
        ));
        assert!(report.contains("system gap mix: 0 unobserved\n"));
        stats.observe(time(1420, 1420), 1420, 128);
        stats.observe_prefix(
            2,
            LatePrefix {
                first: 1420,
                cursor: 1920,
                end: 2048,
            },
        );
        assert!(stats.trace.as_ref().unwrap()[1].prefix_read.is_none());
    }

    #[test]
    fn recovery_read_preserves_block_boundaries_and_signed_delivery_margin() {
        let mut stats = Stats::default();
        stats.enable_trace();
        stats.observe(time(0, 0), 0, 480);
        stats.observe(time(960, 1920), 960, 480);
        let gap = &mut stats.trace.as_mut().unwrap()[0];
        gap.next.consumer = Duration::from_nanos(10);
        let receipt = gap.dispatch[1] + gap.next.consumer;
        let ns = Duration::from_nanos;
        stats.recovery_read(480, receipt, receipt);
        assert!(stats.trace.as_ref().unwrap()[0].recovery.is_none());
        stats.recovery_read(960, receipt - ns(3), receipt + ns(5));
        stats.recovery_read(960, receipt, receipt + ns(50));
        let mut out = Vec::new();
        stats.write_report(&mut out, "system", 1, 480).unwrap();
        assert!(
            String::from_utf8(out)
                .unwrap()
                .contains("system gap mix: 0 block 480 due -3 ns, read 5 ns from delivery\n")
        );
    }

    #[test]
    fn recovery_read_distinguishes_unobserved_from_early_delivery() {
        let mut stats = Stats::default();
        stats.enable_trace();
        for n in 0..3 {
            stats.observe(time(n * 960, n * 1920), n * 960, 480);
        }
        let gap = &stats.trace.as_ref().unwrap()[1];
        let receipt = gap.dispatch[1] + gap.next.consumer;
        stats.recovery_read(
            1441,
            receipt + Duration::from_nanos(8),
            receipt + Duration::from_nanos(9),
        );
        let mut out = Vec::new();
        stats.write_report(&mut out, "microphone", 2, 1).unwrap();
        let report = String::from_utf8(out).unwrap();
        assert!(report.contains("microphone gap mix: 0 unobserved\n"));
        assert!(
            report.contains("microphone gap mix: 1 block 1440 due 8 ns, read 9 ns from delivery\n")
        );
    }

    #[test]
    fn raw_gap_intervals_include_delivery_only_after_the_trace_fills() {
        let mut stats = Stats::default();
        stats.enable_trace();
        let start = Instant::now();
        for i in 0..=65 {
            let mut packet = Stats::test_boundary(time(i * 256, i * 256), i * 256, 128);
            let at = start + Duration::from_nanos(i * 4_666_667);
            packet.dequeued = at;
            packet.requeued = at;
            packet.dispatch = at;
            packet.delivered = at + Duration::from_nanos(u64::from(i == 65));
            stats.observe_boundary(packet);
        }
        assert_eq!(stats.trace.as_ref().unwrap().len(), MAX_GAPS);
        let mut out = Vec::new();
        stats.write_report(&mut out, "system", 65, 0).unwrap();
        assert!(String::from_utf8(out).unwrap().contains(
            "system raw gap late intervals with unavailable runnable wait: dequeue only 0, delivery only 1, both 0, neither 64\n"
        ));
    }

    #[test]
    fn trace_only_forward_input_gaps_and_bound_storage_without_losing_totals() {
        let mut stats = Stats::default();
        stats.observe(time(2000, 100), 0, 480);
        stats.observe(time(2480, 1060), 576, 480);
        assert!(stats.trace.is_none());
        stats.enable_trace();
        stats.observe(time(2960, 2020), 1152, 480);
        assert!(stats.trace.as_ref().unwrap().is_empty());
        for i in 0..70 {
            stats.observe(time(2000 + i * 960, 100 + i * 1920), 2112 + i * 960, 480);
        }
        assert_eq!(stats.snapshot().unmarked, 70);
        assert_eq!(stats.snapshot().gap_packets.one, 70);
        let mut out = Vec::new();
        stats.write_report(&mut out, "system", 70, 0).unwrap();
        assert!(String::from_utf8(out).unwrap().contains(
            "system raw gap runnable wait: below prior duration 0 gaps 0 frames, at least prior duration 0 gaps 0 frames, unavailable 70 gaps 33600 frames"
        ));
        let trace = stats.trace.unwrap();
        assert_eq!(trace.len(), MAX_GAPS);
        assert_eq!(
            (trace[0].before, trace[0].after, trace[0].missing),
            (2960, 2000, 480)
        );
        assert_eq!(stats.driver_with_gap + stats.unmapped, 70);
    }

    #[test]
    fn delay_correction_can_move_timestamps_independently_of_both_clocks() {
        let mut stats = Stats::default();
        stats.observe(time(5000, 0), 0, 480);
        stats.observe(time(5480, 960), 960, 384);
        assert_eq!(
            stats.first,
            Some(Gap {
                length: 480,
                driver: Some(480),
                cycle: 480,
                timestamp: 960
            })
        );
        assert_eq!((stats.driver_jumps, stats.cycle_matches), (0, 0));
        stats.observe(time(6248, 2496), 1728, 480);
        stats.observe(time(7000, 4000), 1728, 480);
        assert_eq!(
            (stats.comparable, stats.driver_jumps, stats.driver_with_gap),
            (3, 2, 1)
        );
        assert_eq!((stats.driver_matches, stats.cycle_matches), (1, 1));
        assert_eq!(stats.first.unwrap().length, 480);
    }

    #[test]
    fn driver_reset_does_not_hide_cycle_reversal_or_subsequent_recovery() {
        let mut stats = Stats::default();
        stats.observe(time(1000, 1000), 0, 480);
        stats.observe(time(500, 0), 960, 480);
        stats.observe(time(1460, 2112), 1920, 480);
        stats.observe(time(1940, 3264), 2496, 480);
        assert_eq!(
            stats.first,
            Some(Gap {
                length: 480,
                driver: None,
                cycle: -500,
                timestamp: 960
            })
        );
        assert_eq!((stats.comparable, stats.unmapped), (2, 1));
        assert_eq!(
            (
                stats.driver_jumps,
                stats.driver_matches,
                stats.cycle_matches
            ),
            (1, 1, 1)
        );
    }
}
