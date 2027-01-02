//! Classify missing mix frames after capture, without collecting more worker samples.
mod spacing;
use super::super::AudioReport;
use super::{DispatchTiming, EmptySpan, NativePollTiming};
use std::collections::BTreeMap;
use std::io::{self, Write};
use std::ops::Range;
use std::time::Duration;

#[derive(Clone, Copy, Debug, PartialEq)]
struct EventWait {
    wall_ns: u32,
    cpu_ns: Option<u32>,
    // From the return of the SPA wait to the first callback on either input.
    after_ns: u32,
    after_cpu_ns: Option<u32>,
    // Include the first callback even if it served only the peer input.
    to_dequeue_ns: u128,
}

impl EventWait {
    fn read(poll: &NativePollTiming) -> Option<Self> {
        let phases = poll.phases?;
        let first = poll.until_first_process?;
        let [before, wall_ns, after] = phases.wall_ns;
        if first > poll.until_dequeue
            || u128::from(before) + u128::from(wall_ns) + u128::from(after) != first.as_nanos()
        {
            return None;
        }
        // The inner hooks can still provide a valid pair of CPU readings
        // when either short outer phase is below clock resolution.
        let cpu_ns = phases
            .cpu_ns
            .map(|costs| costs[1])
            .or(phases.wait_cpu_ns)
            .filter(|&cpu| cpu <= wall_ns);
        Some(Self {
            wall_ns,
            cpu_ns,
            after_ns: after,
            after_cpu_ns: phases.cpu_ns.map(|cpu| cpu[2]).filter(|&ns| ns <= after),
            to_dequeue_ns: u128::from(after) + (poll.until_dequeue - first).as_nanos(),
        })
    }
}

// The first callback can be on the other route. Include the time from
// that callback through this input's dequeue, even when its wait was zero.
pub(super) fn final_event_ns(poll: &NativePollTiming) -> Option<(u32, u128)> {
    let event = EventWait::read(poll)?;
    Some((event.wall_ns, event.to_dequeue_ns))
}

// SPA durations are accumulated by class. Only one intervening poll
// identifies an individual wait without relying on those totals as a peak.
pub(super) fn peer_wait_ns(poll: &NativePollTiming) -> Option<u32> {
    let work = poll.intervening_work?;
    let [route] = work.callback_skips()? else {
        return None;
    };
    if poll.intervening_polls != 1 || !route.peer_pcm_only() {
        return None;
    }
    let [before, wait] = work.spa_wall_ns()?[0];
    let wall = poll.intervening_time?;
    (wall <= poll.before_final_poll
        && wall.as_nanos() == u128::from(work.callback_poll_ns)
        && work.before_callback_ns <= work.callback_poll_ns
        && u64::from(before) + u64::from(wait) <= work.before_callback_ns)
        .then_some(wait)
}

// One callback-free ready iteration gives an individual wait, even
// when other iterations served audio callbacks in an unknown order.
fn single_ready_wait(poll: &NativePollTiming) -> Option<u32> {
    let work = poll.intervening_work?;
    if work.ready_polls != 1 || work.interrupted != 0 {
        return None;
    }
    let wait = work.ready_wait_ns()?;
    (u64::from(wait) <= work.ready_ns).then_some(wait)
}

// Both clocks must span the prior packet and the entire gap. Only compare
// return timestamps for equal packet lengths and equal missing ranges.
fn packet_return(
    before: u64,
    after: u64,
    driver: Option<u64>,
    prior: u64,
    missing: u64,
) -> Option<u64> {
    let span = prior.checked_add(missing)?;
    (prior > 0 && missing > 0 && after.checked_sub(before)? == span && driver? == span)
        .then_some(after)
}

// Between the preceding dispatch and the final poll, either stream can
// trigger a callback. Missing counters do not establish callback absence.
#[derive(Clone, Copy, Debug, PartialEq)]
enum Earlier {
    None,
    WithoutAudio,
    WithAudio,
}

impl Earlier {
    fn observe(iterations: u64, callbacks: Option<u64>) -> Option<Self> {
        match (iterations, callbacks) {
            (0, None | Some(0)) => Some(Self::None),
            (_, Some(0)) => Some(Self::WithoutAudio),
            (_, Some(n)) if n <= iterations => Some(Self::WithAudio),
            _ => None,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq)]
struct WorkerSpan {
    prior: u64,
    returning: u64,
    sole_peer_pcm: bool,
}

impl WorkerSpan {
    fn read(gap: &super::Interval) -> Option<Self> {
        let [previous, current] = gap.history_keys?;
        let poll = gap.native_poll.as_ref()?;
        let [prior, returning] = current.poll_span(previous, poll.intervening_polls)?;
        let sole_peer_pcm = poll.intervening_polls == 1
            && poll.intervening_work.as_ref().is_some_and(|work| {
                matches!(work.callback_skips(), Some([entry]) if entry.peer_pcm_only())
            });
        Some(Self {
            prior,
            returning,
            sole_peer_pcm,
        })
    }
}

#[derive(Default)]
struct SharedPolls {
    both: u64,
    return_only: u64,
    split: u64,
    unknown: u64,
    sole_peer_pcm: u64,
}

impl SharedPolls {
    fn add(&mut self, left: Option<WorkerSpan>, right: Option<WorkerSpan>, frames: u64) {
        let (Some(a), Some(b)) = (left, right) else {
            self.unknown += frames;
            return;
        };
        if a.returning != b.returning {
            self.split += frames;
        } else if a.prior == b.prior {
            self.both += frames;
        } else {
            self.return_only += frames;
            // The earlier route must have seen exactly the later route's
            // preceding packet in its one intervening iteration.
            let first = if a.prior < b.prior { a } else { b };
            if first.sole_peer_pcm {
                self.sole_peer_pcm += frames;
            }
        }
    }

    fn write(&self, out: &mut impl Write) -> io::Result<()> {
        let Self {
            both,
            return_only,
            split,
            unknown,
            sole_peer_pcm,
        } = self;
        if both + return_only + split + unknown > 0 {
            writeln!(
                out,
                "Worker polls for shared losses with matching graph timestamps. Both inputs shared the prior and returning polls for {both} frames. Only returns shared a poll for {return_only} frames. Separate returns for {split} frames. Unknown for {unknown} frames."
            )?;
            if *return_only > 0 {
                writeln!(
                    out,
                    "Of the {return_only} frames with separate prior polls and a shared return, {sole_peer_pcm} had a single intervening poll with PCM only on the other input."
                )?;
            }
        }
        Ok(())
    }
}

struct Jump {
    worker_span: Option<WorkerSpan>,
    packet_return: Option<u64>,
    earlier: Option<Earlier>,
    stream_paused: bool,
    empty: EmptySpan,
    intervening: Option<Duration>,
    peer_wait_ns: Option<u32>,
    ready_wait_ns: Option<u32>,
    event: Option<EventWait>,
    range: Range<u64>,
    prior: u64,
    timing: Option<DispatchTiming>,
    worker_cpu: Option<(Duration, [Duration; 2])>,
}

impl Jump {
    fn trailing_empty(&self) -> bool {
        matches!(self.empty, EmptySpan::Positioned { first, frames, .. }
            if frames == self.prior && self.range.start.checked_add(frames) == Some(first)
                && first.checked_add(frames) == Some(self.range.end))
    }
}

#[derive(Debug, PartialEq)]
struct WorkerPeak {
    index: usize,
    cpu: Duration,
    minimum: Duration,
    maximum: Duration,
}

// These wall times run from publication to dequeue. The event wait is
// nested in the final poll and can include time waiting to be scheduled.
fn write_poll(
    out: &mut impl Write,
    name: &str,
    kind: &str,
    index: usize,
    poll: &NativePollTiming,
) -> io::Result<()> {
    write!(
        out,
        "{name} {kind} loss at gap {index} from dispatch to dequeue. Before final poll {} ns ({} intervening polls), ",
        poll.before_final_poll.as_nanos(),
        poll.intervening_polls
    )?;
    if let Some(first) = poll.until_first_process
        && let Some(tail) = poll.until_dequeue.checked_sub(first)
    {
        write!(out, "until first audio callback {} ns", first.as_nanos())?;
        if let Some(phases) = poll.phases {
            let [before, wait, after] = phases.wall_ns;
            if u128::from(before) + u128::from(wait) + u128::from(after) == first.as_nanos() {
                write!(out, " (including {wait} ns in event wait)")?;
            }
        }
        writeln!(out, ", then {} ns to dequeue.", tail.as_nanos())
    } else {
        writeln!(
            out,
            "final poll to dequeue {} ns.",
            poll.until_dequeue.as_nanos()
        )
    }
}

// A single mix interval can appear in both input traces. Only join exact,
// fully covered packet ranges. Both measurements refer to the same worker.
#[derive(Debug, PartialEq)]
struct PacketLoss {
    worker_span: Option<WorkerSpan>,
    packet_return: Option<u64>,
    earlier: Option<Earlier>,
    covered: u64,
    long: Option<bool>,
    // The final event can include scheduler delay. Never add these durations.
    long_poll_quick_return: Option<bool>,
}

#[derive(Debug, Default, PartialEq)]
struct PacketLosses(BTreeMap<(u64, u64, u64), PacketLoss>);

impl PacketLosses {
    fn add(&mut self, jump: &Jump, frames: u64) {
        let missing = jump.range.end.saturating_sub(jump.range.start);
        if jump.prior == 0 {
            return;
        }
        let long = jump.timing.map(|timing| {
            u128::from(timing.runnable_wait_ns) * u128::from(studio_media::SAMPLE_RATE)
                >= u128::from(jump.prior) * 1_000_000_000
        });
        if missing != jump.prior
            && !(long == Some(false)
                && jump.trailing_empty()
                && matches!(jump.empty, EmptySpan::Positioned { chunks: 1, .. }))
        {
            return;
        }
        self.0
            .entry((jump.range.start, jump.prior, missing))
            .or_insert(PacketLoss {
                worker_span: jump.worker_span,
                packet_return: jump.packet_return,
                earlier: jump.earlier,
                covered: 0,
                long,
                long_poll_quick_return: jump.event.map(|event| {
                    let rate = u128::from(studio_media::SAMPLE_RATE);
                    let period = u128::from(jump.prior) * 1_000_000_000;
                    u128::from(event.wall_ns) * rate >= 2 * period
                        && event.to_dequeue_ns * rate < period
                }),
            })
            .covered += frames;
    }

    // Count mixer coverage after the gap, independent of whether any
    // later input packet has the same size or contains audible samples.
    fn write_recovery(
        &self,
        out: &mut impl Write,
        peer: &Self,
        end: u64,
        losses: [&[Range<u64>]; 2],
    ) -> io::Result<()> {
        let mut complete = 0;
        let mut interrupted = 0;
        let mut truncated = 0;
        for (&key, left) in &self.0 {
            let (start, width, missing) = key;
            let Some(right) = peer.0.get(&key) else {
                continue;
            };
            if width != missing
                || left.covered != width
                || right.covered != width
                || left.packet_return.is_none()
                || left.packet_return != right.packet_return
            {
                continue;
            }
            // The gap itself is fully inside both validated mix maps.
            let first = start + width;
            if (end - first) / 3 < width {
                truncated += 1;
                continue;
            }
            let stop = first + 3 * width;
            if losses.iter().any(|ranges| {
                let i = ranges.partition_point(|span| span.end <= first);
                ranges.get(i).is_some_and(|span| span.start < stop)
            }) {
                interrupted += 1;
            } else {
                complete += 1;
            }
        }
        let total = complete + interrupted + truncated;
        if total > 0 {
            writeln!(
                out,
                "After shared one-packet gaps with matching graph timestamps, both inputs covered the next three packet lengths in {complete} of {total} cases. Further loss in {interrupted}. Insufficient recording time in {truncated}."
            )?;
        }
        Ok(())
    }

    fn write_pairs(&self, out: &mut impl Write, peer: &Self) -> io::Result<()> {
        let mut totals = [0u64; 4];
        let mut clocks = [0u64; 3];
        let mut double = [0u64; 3];
        let mut short = [0u64; 3];
        let mut callbacks = [0u64; 4];
        let mut polls = SharedPolls::default();
        let mut spacing = spacing::Spacing::default();
        for (&key, left) in &self.0 {
            let Some(right) = peer.0.get(&key) else {
                continue;
            };
            let (_, prior, frames) = key;
            if left.covered != frames || right.covered != frames {
                continue;
            }
            let clock = match (left.packet_return, right.packet_return) {
                (Some(a), Some(b)) if a == b => 0,
                (Some(_), Some(_)) => 1,
                _ => 2,
            };
            if frames != prior {
                double[clock] += frames;
                continue;
            }
            let verified = left.packet_return.filter(|_| clock == 0);
            if verified.is_some() {
                polls.add(left.worker_span, right.worker_span, frames);
            }
            spacing.observe(key.0, frames, verified);
            let group = match (left.long, right.long) {
                (Some(true), Some(true)) => 0,
                (Some(false), Some(false)) => 2,
                (Some(_), Some(_)) => 1,
                _ => 3,
            };
            totals[group] += frames;
            clocks[clock] += frames;
            if group == 2 && clock == 0 {
                let poll = match (left.long_poll_quick_return, right.long_poll_quick_return) {
                    (Some(true), Some(true)) => 0,
                    (Some(_), Some(_)) => 1,
                    _ => 2,
                };
                short[poll] += frames;
                // Require both traces and count each shared frame once.
                let kind = match (left.earlier, right.earlier) {
                    (None, _) | (_, None) => 3,
                    (Some(Earlier::None), Some(Earlier::None)) => 0,
                    (Some(Earlier::WithAudio), _) | (_, Some(Earlier::WithAudio)) => 2,
                    _ => 1,
                };
                callbacks[kind] += frames;
            }
        }
        let total: u64 = totals.iter().sum();
        if total > 0 {
            let [both, one, neither, unknown] = totals;
            writeln!(
                out,
                "Both inputs lost one full packet at the same mix position for {total} shared frames in total. Capture runnable wait reached one packet period on both traces for {both} frames, on one for {one}, on neither for {neither}. Incomplete timing for {unknown} frames."
            )?;
            let [same, different, unverified] = clocks;
            writeln!(
                out,
                "Graph timestamps matched for {same} shared frames, differed for {different} and could not be verified for {unverified}."
            )?;
        }
        polls.write(out)?;
        spacing.write(out)?;
        let [delayed, other, unknown] = short;
        let measured = delayed + other;
        if measured + unknown > 0 {
            writeln!(
                out,
                "With matching graph timestamps and both runnable waits below one period, both final event waits lasted at least two periods and both dequeues followed in less than one period for {delayed} of {measured} measured shared frames. Incomplete poll timing for {unknown} frames."
            )?;
            let [none, other, audio, incomplete] = callbacks;
            writeln!(
                out,
                "Before the final poll for these shared frames, neither trace had an intervening poll for {none} frames. Intervening polls had no audio callbacks for {other} frames and at least one audio callback for {audio} frames. Incomplete callback counts for {incomplete} frames."
            )?;
        }
        let total: u64 = double.iter().sum();
        if total > 0 {
            let [same, different, unverified] = double;
            writeln!(
                out,
                "Shared two-packet gaps with short runnable waits and EMPTY only on the second packet on both inputs covered {total} frames. Graph timestamps matched for {same}, differed for {different} and could not be verified for {unverified}."
            )?;
        }
        Ok(())
    }
}

// Keep only the measured parts of disjoint mixer losses, in mix order.
// A position absent from either inventory stays unknown for the pair.
#[derive(Default, Debug, PartialEq)]
struct EmptyRanges(Vec<(Range<u64>, bool)>);

impl EmptyRanges {
    fn add(&mut self, at: u64, end: u64, empty: EmptySpan) {
        match empty {
            EmptySpan::None => self.0.push((at..end, false)),
            EmptySpan::Positioned { first, frames, .. } => {
                let Some(stop) = first.checked_add(frames) else {
                    return;
                };
                let left = first.clamp(at, end);
                let right = stop.clamp(at, end);
                if at < left {
                    self.0.push((at..left, false));
                }
                if left < right {
                    self.0.push((left..right, true));
                }
                if right < end {
                    self.0.push((right..end, false));
                }
            }
            _ => {}
        }
    }

    fn frames(&self, marked: bool) -> u64 {
        self.0
            .iter()
            .filter(|(_, flag)| *flag == marked)
            .map(|(span, _)| span.end - span.start)
            .sum()
    }

    fn write_shared(&self, out: &mut impl Write, peer: &Self, total: u64) -> io::Result<()> {
        let mut counts = [0u64; 4];
        let (mut i, mut j) = (0, 0);
        while let (Some((a, system)), Some((b, mic))) = (self.0.get(i), peer.0.get(j)) {
            let frames = a.end.min(b.end).saturating_sub(a.start.max(b.start));
            counts[usize::from(*system) + 2 * usize::from(*mic)] += frames;
            i += usize::from(a.end <= b.end);
            j += usize::from(b.end <= a.end);
        }
        let [neither, system, mic, both] = counts;
        let unknown = total - counts.iter().sum::<u64>();
        writeln!(
            out,
            "PipeWire EMPTY coverage of {total} shared missing mix frames. Both inputs {both}, system only {system}, microphone only {mic}, neither {neither}, unknown {unknown}."
        )
    }
}

#[derive(Default, Debug, PartialEq)]
struct Counts {
    packets: PacketLosses,
    // Only unique raw gaps can establish the presence or absence of a
    // positioned EMPTY declaration for a missing mixer interval.
    empty: EmptyRanges,
    // Unique missing positions by (trace index, prior packet length).
    trailing_empty: BTreeMap<(usize, u64), u64>,
    // Marker on the returning packet, independent of scheduler measurements.
    paused: BTreeMap<usize, u64>,
    // Independent of schedstat coverage. Only count unique mixer positions.
    measured_frames: u64,
    worker: Option<WorkerPeak>,
    long: u64,
    long_measured: u64,
    long_event_quick_dequeue: u64,
    // A short final event wait can follow a long callback-free ready wait.
    ready_frames: u64,
    ready_period: u64,
    ready_long_runnable: u64,
    shorter: u64,
    // Within shorter, count uniquely attributed mix positions. Rank by
    // elapsed event wait, never by CPU time or number of affected frames.
    event_frames: u64,
    event_peak: Option<(usize, EventWait)>,
    // Short final waits paired with a single measured peer-only poll.
    peer_frames: u64,
    peer_period: u64,
    // Nested subsets of event_frames, counted in missing mixer frames.
    after_period: u64,
    after_measured: u64,
    after_cpu_period: u64,
    // These totals include measured zero, independent of final event hooks.
    intervening_frames: u64,
    intervening_period: u64,
    // Subset of shorter. Missing schedstat samples stay in unknown.
    zero: u64,
    // Trace index, then the actual dispatch interval on the shared capture worker.
    delayed: Option<(usize, DispatchTiming)>,
    unknown: u64,
    ambiguous: u64,
    unmatched: u64,
}

impl Counts {
    fn total(&self) -> u64 {
        self.long + self.shorter + self.unknown + self.ambiguous + self.unmatched
    }

    fn add(&mut self, jumps: &[Jump], at: u64, frames: u64) {
        let mut matches = jumps
            .iter()
            .enumerate()
            .filter(|(_, jump)| jump.range.contains(&at));
        let Some((index, jump)) = matches.next() else {
            self.unmatched += frames;
            return;
        };
        if matches.next().is_some() {
            self.ambiguous += frames;
            return;
        }
        self.packets.add(jump, frames);
        if jump.stream_paused {
            *self.paused.entry(index).or_default() += frames;
        }
        self.empty.add(at, at + frames, jump.empty);
        if let Some((cpu, [lower, upper])) = jump.worker_cpu {
            self.measured_frames += frames;
            let minimum = lower.saturating_sub(cpu);
            if self.worker.as_ref().is_none_or(|old| {
                minimum > old.minimum || (minimum == old.minimum && index < old.index)
            }) {
                self.worker = Some(WorkerPeak {
                    index,
                    cpu,
                    minimum,
                    maximum: upper.saturating_sub(cpu),
                });
            }
        }
        if let Some(timing) = jump.timing.filter(|_| jump.prior > 0) {
            let ns = timing.runnable_wait_ns;
            let rate = u128::from(studio_media::SAMPLE_RATE);
            let period = u128::from(jump.prior) * 1_000_000_000;
            let long = u128::from(ns) * rate >= period;
            if let (Some(event), Some(wait)) = (jump.event, jump.ready_wait_ns)
                && u128::from(event.wall_ns) * rate < period
            {
                self.ready_frames += frames;
                if u128::from(wait) * rate >= period {
                    self.ready_period += frames;
                    if long {
                        self.ready_long_runnable += frames;
                    }
                }
            }
            if long {
                self.long += frames;
                if let Some(event) = jump.event {
                    self.long_measured += frames;
                    if u128::from(event.wall_ns) * rate >= period
                        && event.to_dequeue_ns * rate < period
                    {
                        self.long_event_quick_dequeue += frames;
                    }
                }
            } else {
                self.shorter += frames;
                if jump.trailing_empty() {
                    *self.trailing_empty.entry((index, jump.prior)).or_default() += frames;
                }
                if let Some(elapsed) = jump.intervening {
                    self.intervening_frames += frames;
                    if elapsed.as_nanos() * rate >= period {
                        self.intervening_period += frames;
                    }
                }
                if let Some(event) = jump.event {
                    self.event_frames += frames;
                    if let Some(wait) = jump.peer_wait_ns
                        && u128::from(event.wall_ns) * rate < period
                    {
                        self.peer_frames += frames;
                        if u128::from(wait) * rate >= period {
                            self.peer_period += frames;
                        }
                    }
                    if u128::from(event.after_ns) * rate >= period {
                        self.after_period += frames;
                        if let Some(cpu) = event.after_cpu_ns {
                            self.after_measured += frames;
                            if u128::from(cpu) * rate >= period {
                                self.after_cpu_period += frames;
                            }
                        }
                    }
                    if self.event_peak.is_none_or(|(old_index, old)| {
                        event.wall_ns > old.wall_ns
                            || (event.wall_ns == old.wall_ns && index < old_index)
                    }) {
                        self.event_peak = Some((index, event));
                    }
                }
                if ns == 0 {
                    self.zero += frames;
                }
                // A stopped worker can spend very little time runnable. Compare
                // full periods without rounding, and break ties by trace order
                // even if a clock reset reversed the order of the mix positions.
                if timing.elapsed.as_nanos() * rate >= 2 * period
                    && self.delayed.is_none_or(|(old_index, old)| {
                        timing.elapsed > old.elapsed
                            || (timing.elapsed == old.elapsed && index < old_index)
                    })
                {
                    self.delayed = Some((index, timing));
                }
            }
        } else {
            self.unknown += frames;
        }
    }

    fn write(&self, out: &mut impl Write, name: &str, kind: &str) -> io::Result<()> {
        if self.total() > 0 {
            writeln!(
                out,
                "{name} capture wait overlap for {} {kind} missing frames. At least one packet period {}, shorter {}, unmeasured {}, ambiguous timestamp gap {}, no timestamp gap {}.",
                self.total(),
                self.long,
                self.shorter,
                self.unknown,
                self.ambiguous,
                self.unmatched
            )?;
            if !self.paused.is_empty() {
                writeln!(
                    out,
                    "{name} PipeWire stream pauses marked gaps covering {} of {} {kind} missing frames. Check input routing and source availability.",
                    self.paused.values().sum::<u64>(),
                    self.total()
                )?;
            }
            if let Some(peak) = &self.worker {
                writeln!(
                    out,
                    "{name} worker CPU timing covered {} of {} {kind} missing frames. Largest lower bound at gap {} with {} to {} ns off CPU and {} ns on CPU.",
                    self.measured_frames,
                    self.total(),
                    peak.index,
                    peak.minimum.as_nanos(),
                    peak.maximum.as_nanos(),
                    peak.cpu.as_nanos()
                )?;
            }
            if self.long_measured > 0 {
                writeln!(
                    out,
                    "{name} long runnable wait covered {} {kind} missing frames. For {} of {} measured frames the final event wait lasted at least one packet period and dequeue followed in less than one period.",
                    self.long, self.long_event_quick_dequeue, self.long_measured
                )?;
            }
            if self.ready_frames > 0 {
                writeln!(
                    out,
                    "{name} had one earlier ready poll without audio callbacks and a short final event wait for {} {kind} missing frames. The earlier wait reached one packet period for {} of them, including {} with runnable wait at least one period.",
                    self.ready_frames, self.ready_period, self.ready_long_runnable
                )?;
            }
            if self.intervening_frames > 0 {
                writeln!(
                    out,
                    "{name} intervening polls measured for {} of {} {kind} missing frames with short runnable wait. Combined poll time reached one packet period in {} of them.",
                    self.intervening_frames, self.shorter, self.intervening_period
                )?;
            }
            if self.peer_frames > 0 {
                writeln!(
                    out,
                    "{name} had one intervening poll with PCM only on the other input for {} {kind} missing frames with short runnable and final event waits. The earlier event wait reached one packet period for {} of them.",
                    self.peer_frames, self.peer_period
                )?;
            }
            if let Some((index, event)) = self.event_peak {
                writeln!(
                    out,
                    "{name} time from event wait return to first audio callback reached one packet period for {} of {} {kind} missing frames with short runnable wait. Thread CPU reached one period for {} of {} measured in that subset.",
                    self.after_period,
                    self.event_frames,
                    self.after_cpu_period,
                    self.after_measured
                )?;
                write!(
                    out,
                    "{name} final event wait measured for {} of {} {kind} missing frames with short runnable wait. Longest at gap {index} lasted {} ns, thread CPU ",
                    self.event_frames, self.shorter, event.wall_ns
                )?;
                match event.cpu_ns {
                    Some(cpu) => writeln!(out, "{cpu} ns.")?,
                    None => writeln!(out, "unavailable.")?,
                }
            }
            if let Some((index, timing)) = self.delayed {
                writeln!(
                    out,
                    "{name} longest dispatch interval spanning at least two packet periods with short runnable wait during {kind} loss occurred at gap {index}, elapsed {} ns, CPU {} ns, runnable wait {} ns. Check for capture pauses and compare PipeWire xrun counters.",
                    timing.elapsed.as_nanos(),
                    timing.runtime_ns,
                    timing.runnable_wait_ns
                )?;
            }
            if self.zero > 0 {
                writeln!(
                    out,
                    "{name} zero runnable wait covered {} of {} {kind} missing frames in the shorter group. Check PipeWire xrun counters across the matching timestamp gaps.",
                    self.zero, self.shorter
                )?;
            }
        }
        Ok(())
    }
}

// Split at all raw edges, including nested or repeated positions after a clock
// reset. Runtime depends on the bounded traces, not the duration of a dropout.
fn classify(
    missing: &[Range<u64>],
    shared: &[Range<u64>],
    jumps: &[Jump],
    timeline: Range<u64>,
    totals: [u64; 2],
) -> Option<[Counts; 2]> {
    let mut cuts = Vec::new();
    for spans in [missing, shared] {
        let mut previous = timeline.start;
        for span in spans {
            if span.start < previous || span.is_empty() || span.end > timeline.end {
                return None;
            }
            cuts.extend([span.start, span.end]);
            previous = span.end;
        }
    }
    for jump in jumps {
        cuts.extend([jump.range.start, jump.range.end]);
    }
    cuts.sort_unstable();
    cuts.dedup();
    let mut counts = [Counts::default(), Counts::default()];
    for pair in cuts.windows(2) {
        let at = pair[0];
        let contains = |ranges: &[Range<u64>]| {
            let i = ranges.partition_point(|span| span.end <= at);
            ranges.get(i).is_some_and(|span| span.contains(&at))
        };
        let both = contains(shared);
        if contains(missing) {
            counts[usize::from(both)].add(jumps, at, pair[1] - at);
        } else if both {
            return None;
        }
    }
    (counts.each_ref().map(Counts::total) == totals).then_some(counts)
}

struct PendingReads {
    frames: u64,
    matched: u64,
    long: u64,
    timed: u64,
}

impl PendingReads {
    // Classify only pending reads within joint misses. Even a packet that
    // returned after the mix deadline may have skipped these positions.
    fn measure(
        reads: &[studio_core::audio::SharedRead],
        index: usize,
        jumps: &[Jump],
        timeline: Range<u64>,
    ) -> Option<Self> {
        let ranges: Vec<_> = reads
            .iter()
            .filter(|row| row.states[index] == studio_core::audio::GapState::Underrun)
            .map(|row| row.range.clone())
            .collect();
        if ranges.is_empty() {
            return None;
        }
        let frames = ranges.iter().try_fold(0u64, |total, r| {
            total.checked_add(r.end.checked_sub(r.start)?)
        })?;
        let [loss, _] = classify(&ranges, &[], jumps, timeline, [frames, 0])?;
        let timed = loss.long + loss.shorter;
        Some(Self {
            frames,
            matched: timed + loss.unknown,
            long: loss.long,
            timed,
        })
    }

    fn write(&self, out: &mut impl Write, name: &str) -> io::Result<()> {
        writeln!(
            out,
            "{name} pending during shared loss: {} of {} mix frames also fall inside a unique packet timestamp gap. Capture runnable wait reached one packet period for {} of {} frames with timing.",
            self.matched, self.frames, self.long, self.timed
        )
    }
}

struct InputSummary<'a> {
    counts: [Counts; 2],
    pending: Option<PendingReads>,
    ranges: &'a [Range<u64>],
}

fn input(
    report: &AudioReport,
    index: usize,
    missing: u64,
    both: u64,
) -> Option<InputSummary<'_>> {
    let levels = &report.levels;
    let origin = levels.origin?;
    let (shared, omitted) = levels.shared.trace()?;
    let source = &report.stats[index];
    let trace = source.dispatch.graph.trace.as_ref()?;
    if omitted != 0 || trace.len() as u64 != source.stamps.gaps {
        return None;
    }
    let mut jumps = Vec::with_capacity(trace.len());
    for gap in trace {
        jumps.push(Jump {
            worker_span: WorkerSpan::read(gap),
            packet_return: packet_return(
                gap.before,
                gap.after,
                gap.driver,
                gap.prior_frames,
                gap.missing,
            ),
            stream_paused: gap.native[1].reasons.stream_paused(),
            empty: gap.native[1].empty_span,
            range: gap.first_missing..gap.first_missing.checked_add(gap.missing)?,
            prior: gap.prior_frames,
            timing: gap.scheduler,
            worker_cpu: gap.worker_cpu,
            earlier: gap.native_poll.as_ref().and_then(|poll| {
                Earlier::observe(
                    poll.intervening_polls,
                    poll.intervening_work.map(|w| w.with_callback),
                )
            }),
            intervening: gap.native_poll.as_ref().and_then(|p| p.intervening_time),
            peer_wait_ns: gap.native_poll.as_ref().and_then(peer_wait_ns),
            ready_wait_ns: gap.native_poll.as_ref().and_then(single_ready_wait),
            event: gap.native_poll.as_ref().and_then(EventWait::read),
        });
    }
    let (ranges, 0) = levels.input_masks.as_ref()?[index].trace()? else {
        return None;
    };
    let timeline = origin..origin.checked_add(report.expected)?;
    let counts = classify(
        ranges,
        shared,
        &jumps,
        timeline.clone(),
        [missing.checked_sub(both)?, both],
    )?;
    let pending = levels
        .shared
        .shared_reads_outside_holes()
        .and_then(|reads| PendingReads::measure(reads, index, &jumps, timeline));
    Some(InputSummary {
        counts,
        pending,
        ranges,
    })
}

// A single timestamp jump may span both loss classes and several disjoint
// mixer runs. Group by trace index before comparing the covered frame counts.
fn write_repeated(out: &mut impl Write, name: &str, counts: &[Counts; 2]) -> io::Result<()> {
    let mut gaps = BTreeMap::<usize, u64>::new();
    for count in counts {
        for (&index, &frames) in &count.paused {
            *gaps.entry(index).or_default() += frames;
        }
    }
    if gaps.len() > 1
        && let Some((&index, &frames)) = gaps.iter().min_by_key(|&(_, &n)| std::cmp::Reverse(n))
    {
        writeln!(
            out,
            "{name} pause markers on {} distinct timestamp gaps. Largest mix loss {frames} frames at gap {index}.",
            gaps.len()
        )?;
    }
    Ok(())
}

fn write_empty(out: &mut impl Write, name: &str, counts: &[Counts; 2]) -> io::Result<()> {
    let total = counts.iter().map(Counts::total).sum::<u64>();
    let outside = counts.iter().map(|c| c.empty.frames(false)).sum::<u64>();
    let covered = counts.iter().map(|c| c.empty.frames(true)).sum::<u64>();
    writeln!(
        out,
        "{name} EMPTY declarations for {total} missing mix frames. Covered {covered}, outside {outside}, unknown {}.",
        total - outside - covered
    )?;
    // A gap can cross the boundary between single-input and shared loss.
    // Require both halves to be absent and uniquely attributable in the mix.
    let mut totals = BTreeMap::<(usize, u64), u64>::new();
    for count in counts {
        for (&key, &frames) in &count.trailing_empty {
            *totals.entry(key).or_default() += frames;
        }
    }
    for ((index, prior), frames) in totals {
        if prior.checked_mul(2) == Some(frames) {
            writeln!(
                out,
                "{name} gap {index} lost {frames} mix frames with runnable wait below one prior packet duration. EMPTY marks only the last {prior} frames."
            )?;
        }
    }
    Ok(())
}

// Count raw timestamp gaps once, even when the mixer splits a gap across runs.
// Wait counters cover adjacent dequeue intervals and do not identify an xrun.
#[derive(Default)]
struct AdjacentWaits {
    prior_only: usize,
    return_only: usize,
    both: usize,
    neither: usize,
}

impl AdjacentWaits {
    fn observe(&mut self, frames: u64, prior: Option<u64>, returning: Option<u64>) {
        let (Some(before), Some(after)) = (prior, returning) else {
            return;
        };
        if frames == 0 {
            return;
        }
        let long = |ns: u64| {
            u128::from(ns) * u128::from(studio_media::SAMPLE_RATE)
                >= u128::from(frames) * 1_000_000_000
        };
        match (long(before), long(after)) {
            (true, false) => self.prior_only += 1,
            (false, true) => self.return_only += 1,
            (true, true) => self.both += 1,
            (false, false) => self.neither += 1,
        }
    }

    fn write(&self, out: &mut impl Write, name: &str, total: usize) -> io::Result<()> {
        let measured = self.prior_only + self.return_only + self.both + self.neither;
        if measured > 0 {
            writeln!(
                out,
                "{name} paired capture waits at {measured} of {total} raw timestamp gaps. Runnable wait reached one packet period before the gap only at {}, on return only at {}, in both intervals at {}, in neither at {}.",
                self.prior_only, self.return_only, self.both, self.neither
            )?;
        }
        Ok(())
    }
}

fn write_adjacent(out: &mut impl Write, name: &str, trace: &[super::Interval]) -> io::Result<()> {
    let mut waits = AdjacentWaits::default();
    for gap in trace {
        let frames = gap.prior_frames;
        if let Some(edge) = &gap.predecessor
            && edge.offset == 0
            && edge.frames == frames
            && edge.cycle_step == i128::from(frames)
            && edge.driver == Some(frames)
        {
            waits.observe(
                frames,
                edge.wait_ns,
                gap.scheduler.map(|s| s.runnable_wait_ns),
            );
        }
    }
    waits.write(out, name, trace.len())
}

// These are simultaneous holes inside both retained input windows at
// read time. Later input and raw packet timestamps cannot reclassify them.
fn write_buffered_holes(
    out: &mut impl Write,
    ranges: Option<&[Range<u64>]>,
    origin: u64,
    expected: u64,
) -> io::Result<()> {
    let Some(ranges) = ranges.filter(|spans| {
        spans
            .iter()
            .all(|span| span.start >= origin && !span.is_empty() && span.end - origin <= expected)
    }) else {
        return writeln!(out, "Simultaneous buffer hole trace: unavailable");
    };
    writeln!(
        out,
        "Simultaneous buffer hole trace: {} intervals",
        ranges.len()
    )?;
    for (index, span) in ranges.iter().enumerate() {
        writeln!(
            out,
            "Simultaneous buffer hole: {index} starts {} for {} mix frames",
            span.start - origin,
            span.end - span.start
        )?;
    }
    Ok(())
}

fn write_other_reads(
    out: &mut impl Write,
    spans: Option<&[studio_core::audio::SharedRead]>,
    origin: u64,
    expected: u64,
) -> io::Result<()> {
    use studio_core::audio::GapState;
    let label = |state| match state {
        GapState::Expired => "expired",
        GapState::Hole => "hole",
        GapState::Underrun => "underrun",
    };
    let Some(spans) = spans.filter(|rows| {
        rows.iter().all(|row| {
            row.range.start >= origin && !row.range.is_empty() && row.range.end - origin <= expected
        })
    }) else {
        return writeln!(out, "Shared reads outside joint holes: unavailable");
    };
    writeln!(
        out,
        "Shared reads outside joint holes: {} intervals",
        spans.len()
    )?;
    for (i, row) in spans.iter().enumerate() {
        let [system, mic] = row.states.map(label);
        writeln!(
            out,
            "Shared read state: {i} starts {} for {} mix frames, system {system}, microphone {mic}",
            row.range.start - origin,
            row.range.end - row.range.start
        )?;
    }
    Ok(())
}

pub(in crate::audio_probe) fn recording_waits(
    out: &mut impl Write,
    report: &AudioReport,
) -> io::Result<()> {
    let both = report.levels.control.both_missing_frames();
    let mut packets = [PacketLosses::default(), PacketLosses::default()];
    let mut shared_empty = [None, None];
    let mut losses = [None, None];
    if both > 0
        && let Some(origin) = report.levels.origin
    {
        write_buffered_holes(
            out,
            report.levels.shared.shared_hole_ranges(),
            origin,
            report.expected,
        )?;
        write_other_reads(
            out,
            report.levels.shared.shared_reads_outside_holes(),
            origin,
            report.expected,
        )?;
    }
    for (i, name) in ["System audio", "Microphone"].into_iter().enumerate() {
        let Some(missing) = report.expected.checked_sub(report.levels.received[i]) else {
            continue;
        };
        let source = &report.stats[i];
        if source.rejected > 0 {
            let overlap = || {
                let losses = report.levels.input_masks.as_ref()?[i]
                    .trace()
                    .filter(|(_, omitted)| *omitted == 0)?
                    .0;
                let (positions, lost) = source.dispatch.graph.rejections.mix_overlap(
                    report.levels.origin?,
                    report.expected,
                    source.rejected,
                    source.rejected_frames,
                    missing,
                    losses,
                )?;
                Some((positions, lost, losses))
            };
            if let Some((positions, lost, losses)) = overlap() {
                writeln!(
                    out,
                    "{name} rejected packets covered {positions} distinct frame positions within the recording. Of these, {lost} were missing from this input in the mix."
                )?;
                let graph = &source.dispatch.graph;
                if let Some(origin) = report.levels.origin {
                    graph.rejections.write_repeat_mix(
                        out,
                        name,
                        graph.trace.as_deref().unwrap_or_default(),
                        source.dispatch.rejected_repeat_after_gap,
                        origin..origin + report.expected,
                        losses,
                    )?;
                }
            } else {
                writeln!(
                    out,
                    "{name} rejected packet overlap unavailable (incomplete trace)."
                )?;
            }
        }
        if missing == 0 {
            continue;
        }
        let gaps = source.stamps.gaps;
        if let Some(pairs) = &source.dispatch.graph.ready_pairs {
            pairs.write_comparison(out, name, source.stamps.packets, gaps)?;
        }
        let Some(InputSummary {
            mut counts,
            pending,
            ranges,
        }) = input(report, i, missing, both)
        else {
            writeln!(
                out,
                "{name} capture wait overlap unavailable (incomplete trace)."
            )?;
            let raw = &source.dispatch.graph.raw_wait;
            raw.write_fallback(out, name, gaps)?;
            raw.write_last_pause(out, name, gaps, report.levels.origin, report.expected)?;
            continue;
        };
        if let Some(pending) = pending {
            pending.write(out, name)?;
        }
        losses[i] = Some(ranges);
        packets[i] = std::mem::take(&mut counts[1].packets);
        if let Some(trace) = &source.dispatch.graph.trace {
            write_adjacent(out, name, trace)?;
        }
        write_empty(out, name, &counts)?;
        shared_empty[i] = Some(std::mem::take(&mut counts[1].empty));
        write_repeated(out, name, &counts)?;
        for (kind, c) in ["single-input", "shared"].into_iter().zip(counts) {
            c.write(out, name, kind)?;
            if let Some(peak) = &c.worker
                && let Some(trace) = &report.stats[i].dispatch.graph.trace
                && let Some(poll) = trace[peak.index].native_poll.as_ref()
            {
                write_poll(out, name, kind, peak.index, poll)?;
            }
        }
    }
    if both > 0
        && let [Some(system), Some(mic)] = shared_empty
    {
        system.write_shared(out, &mic, both)?;
    }
    packets[0].write_pairs(out, &packets[1])?;
    if let [Some(system), Some(mic)] = losses
        && let Some(end) = report
            .levels
            .origin
            .and_then(|t| t.checked_add(report.expected))
    {
        packets[0].write_recovery(out, &packets[1], end, [system, mic])?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::slice::from_ref;

    fn jump(range: Range<u64>, wait: Option<u64>) -> Jump {
        Jump {
            range,
            worker_span: None,
            packet_return: None,
            stream_paused: false,
            empty: EmptySpan::Untraced,
            prior: 512,
            worker_cpu: None,
            event: None,
            intervening: None,
            earlier: None,
            peer_wait_ns: None,
            ready_wait_ns: None,
            timing: wait.map(|runnable_wait_ns| DispatchTiming {
                elapsed: std::time::Duration::from_millis(10),
                runtime_ns: 1000,
                runnable_wait_ns,
                timeslices: 1,
            }),
        }
    }

    #[test]
    fn recovery_uses_both_loss_maps_and_three_full_prior_lengths() {
        let mut system = PacketLosses::default();
        let mut mic = PacketLosses::default();
        let starts = [0, 1024, 2048, 3072, 4096, 5120, 6144];
        for (index, start) in starts.into_iter().enumerate() {
            let mut loss = Jump {
                prior: 128,
                packet_return: (index != 3).then_some(start + 256),
                ..jump(start..start + 128, None)
            };
            system.add(&loss, 128);
            if index == 4 {
                loss.packet_return = Some(start + 257);
            }
            mic.add(&loss, if index == 5 { 127 } else { 128 });
        }
        let mut out = Vec::new();
        system
            .write_recovery(
                &mut out,
                &mic,
                6144 + 511,
                [&[0..128, 512..513, 1152..1153], &[2559..2560]],
            )
            .unwrap();
        assert_eq!(
            String::from_utf8(out).unwrap(),
            "After shared one-packet gaps with matching graph timestamps, both inputs covered the next three packet lengths in 1 of 4 cases. Further loss in 2. Insufficient recording time in 1.\n"
        );
    }

    #[test]
    fn shared_loss_spacing_requires_both_clocks_and_full_coverage() {
        for (coverage, shift, expected) in [(128, 0, true), (127, 0, false), (128, 1, false)] {
            let mut system = PacketLosses::default();
            let mut mic = PacketLosses::default();
            for start in [200, 9800, 19400, 29000] {
                let tick = 90_000 + start;
                let mut loss = Jump {
                    prior: 128,
                    packet_return: Some(tick),
                    ..jump(start..start + 128, None)
                };
                system.add(&loss, 128);
                loss.packet_return = Some(tick + shift);
                mic.add(&loss, coverage);
            }
            let mut out = Vec::new();
            system.write_pairs(&mut out, &mic).unwrap();
            let text = String::from_utf8(out).unwrap();
            let found = text.contains("4 losses of 128 frames, 9600 frames apart");
            assert_eq!(found, expected);
        }
    }

    #[test]
    fn shared_packet_clock_requires_driver_and_monotonic_advance() {
        assert_eq!(packet_return(512, 768, Some(256), 128, 128), Some(768));
        assert_eq!(packet_return(512, 767, Some(256), 128, 128), None);
        assert_eq!(packet_return(512, 768, Some(255), 128, 128), None);
        assert_eq!(packet_return(512, 768, None, 128, 128), None);
        assert_eq!(packet_return(768, 512, Some(256), 128, 128), None);
        assert_eq!(packet_return(0, 0, Some(0), 0, 0), None);
        assert_eq!(
            packet_return(0, u64::MAX, Some(u64::MAX), u64::MAX, u64::MAX),
            None
        );
    }

    #[test]
    fn shared_packet_clock_is_independent_of_scheduler_coverage() {
        let mut a = PacketLosses::default();
        let mut b = PacketLosses::default();
        for (start, other) in [(0, Some(768)), (128, Some(1025)), (256, None)] {
            let mut gap = Jump {
                prior: 128,
                packet_return: Some(768 + start * 2),
                ..jump(start..start + 128, None)
            };
            a.add(&gap, 32);
            a.add(&gap, 96);
            gap.packet_return = other;
            b.add(&gap, 128);
        }
        let mut out = Vec::new();
        a.write_pairs(&mut out, &b).unwrap();
        let text = String::from_utf8(out).unwrap();
        assert!(text.contains("Incomplete timing for 384 frames."));
        assert!(text.contains(
            "Graph timestamps matched for 128 shared frames, differed for 128 and could not be verified for 128.\n"
        ));
    }

    #[test]
    fn shared_polls_require_both_endpoints_and_keep_the_peer_subset() {
        let span = |prior, returning| {
            Some(WorkerSpan {
                prior,
                returning,
                sole_peer_pcm: false,
            })
        };
        let peer = Some(WorkerSpan {
            prior: 1,
            returning: 3,
            sole_peer_pcm: true,
        });
        let mut a = PacketLosses::default();
        let mut b = PacketLosses::default();
        for (i, (left, right)) in [
            (span(1, 3), span(1, 3)),
            (peer, span(2, 3)),
            (span(1, 4), span(2, 4)),
            (span(1, 3), span(1, 4)),
            (None, span(1, 3)),
            (peer, span(2, 3)),
            (peer, span(2, 3)),
        ]
        .into_iter()
        .enumerate()
        {
            let start = i as u64 * 256;
            let mut gap = Jump {
                prior: 128,
                packet_return: Some(start + 256),
                worker_span: left,
                ..jump(start..start + 128, None)
            };
            a.add(&gap, 48);
            a.add(&gap, 80);
            gap.worker_span = right;
            if i == 5 {
                gap.packet_return = Some(start + 257);
            }
            b.add(&gap, if i == 6 { 127 } else { 128 });
        }
        for (left, right) in [(&a, &b), (&b, &a)] {
            let mut out = Vec::new();
            left.write_pairs(&mut out, right).unwrap();
            let text = String::from_utf8(out).unwrap();
            assert!(text.contains("shared the prior and returning polls for 128 frames."));
            assert!(text.contains("Only returns shared a poll for 256 frames."));
            assert!(text.contains("Separate returns for 128 frames. Unknown for 128 frames."));
            assert!(text.contains("shared return, 128 had a single intervening poll"));
        }
    }

    #[test]
    fn shared_callbacks_need_both_traces_and_count_each_position_once() {
        let quiet = Earlier::observe(0, None);
        let other = Earlier::observe(1, Some(0));
        let audio = Earlier::observe(2, Some(1));
        assert_eq!(Earlier::observe(1, None), None);
        assert_eq!(Earlier::observe(0, Some(1)), None);
        let mut system = PacketLosses::default();
        let mut mic = PacketLosses::default();
        for (i, (left, right)) in [
            (quiet, quiet),
            (quiet, other),
            (other, audio),
            (audio, audio),
            (audio, None),
            (quiet, quiet),
            (other, other),
        ]
        .into_iter()
        .enumerate()
        {
            let start = i as u64 * 256;
            let mut gap = Jump {
                prior: 128,
                packet_return: Some(start + 256),
                earlier: left,
                ..jump(start..start + 128, Some(0))
            };
            system.add(&gap, 64);
            system.add(&gap, 64);
            gap.earlier = right;
            if i == 5 {
                gap.packet_return = None;
            } else if i == 6 {
                gap.timing = None;
            }
            mic.add(&gap, 128);
        }
        for (left, right) in [(&system, &mic), (&mic, &system)] {
            let mut out = Vec::new();
            left.write_pairs(&mut out, right).unwrap();
            let text = String::from_utf8(out).unwrap();
            assert!(text.contains("neither trace had an intervening poll for 128 frames"));
            assert!(text.contains(
                "no audio callbacks for 128 frames and at least one audio callback for 256 frames"
            ));
            assert!(text.contains("Incomplete callback counts for 128 frames."));
        }
    }

    #[test]
    fn shared_short_waits_check_both_final_polls_at_fractional_periods() {
        let make = |start, wait, wall_ns, to_dequeue_ns| Jump {
            prior: 128,
            packet_return: Some(start + 256),
            event: Some(EventWait {
                wall_ns,
                cpu_ns: None,
                after_ns: 0,
                after_cpu_ns: None,
                to_dequeue_ns,
            }),
            ..jump(start..start + 128, Some(wait))
        };
        let mut system = PacketLosses::default();
        let mut mic = PacketLosses::default();
        for i in 0..8 {
            let start = i * 128;
            let a = make(start, 649_077, 5_417_608, 12_174);
            let mut b = make(start, 2_666_666, 5_333_334, 2_666_666);
            match i {
                0 => {}
                1 => b.event.as_mut().unwrap().wall_ns -= 1,
                2 => b.event.as_mut().unwrap().to_dequeue_ns += 1,
                3 => b.event = None,
                4 => b.timing.as_mut().unwrap().runnable_wait_ns += 1,
                5 => b.packet_return = Some(start + 257),
                6 => b.timing = None,
                _ => {}
            }
            system.add(&a, 64);
            system.add(&a, 64);
            mic.add(&b, if i == 7 { 127 } else { 128 });
        }
        for (left, right) in [(&system, &mic), (&mic, &system)] {
            let mut out = Vec::new();
            left.write_pairs(&mut out, right).unwrap();
            let text = String::from_utf8(out).unwrap();
            assert!(text.contains("for 896 shared frames in total"));
            assert!(text.contains(
                "for 128 of 384 measured shared frames. Incomplete poll timing for 128 frames."
            ));
        }
    }

    #[test]
    fn shared_packet_waits_require_complete_unique_ranges_and_both_timings() {
        let make = |start, wait| Jump {
            prior: 128,
            ..jump(start..start + 128, wait)
        };
        let short = Some(2_666_666);
        let long = Some(2_666_667);
        let report = |a: &[Jump], b: &[Jump], end| {
            let shared = |jumps| {
                let spans = 0..end;
                let [_, both] = classify(
                    from_ref(&spans),
                    from_ref(&spans),
                    jumps,
                    0..end,
                    [0, end],
                )
                .unwrap();
                both.packets
            };
            let mut out = Vec::new();
            shared(a).write_pairs(&mut out, &shared(b)).unwrap();
            String::from_utf8(out).unwrap()
        };
        let a = [make(0, long), make(128, short), make(256, Some(0)), make(384, None)];
        let b = [make(0, long), make(128, long), make(256, short), make(384, short)];
        assert_eq!(
            report(&a, &b, 512),
            "Both inputs lost one full packet at the same mix position for 512 shared frames in total. Capture runnable wait reached one packet period on both traces for 128 frames, on one for 128, on neither for 128. Incomplete timing for 128 frames.\nGraph timestamps matched for 0 shared frames, differed for 0 and could not be verified for 512.\n"
        );
        assert!(report(&a, &b, 127).is_empty());
        assert!(report(&a, &[make(1, long)], 256).is_empty());
        assert!(report(&a, &[make(0, short), make(127, short)], 128).is_empty());
        let mut changed = make(0, long);
        changed.prior = 127;
        assert!(report(&a, &[changed], 128).is_empty());
    }

    #[test]
    fn shared_packet_double_gap_requires_complete_short_waits_and_one_trailing_chunk() {
        let make = |start, end| Jump {
            prior: 128,
            packet_return: end,
            empty: EmptySpan::Positioned {
                first: start + 128,
                frames: 128,
                chunks: 1,
            },
            ..jump(start..start + 256, Some(2_666_666))
        };
        let report = |a: &Jump, b: &Jump, covered| {
            let mut left = PacketLosses::default();
            let mut right = PacketLosses::default();
            left.add(a, 128);
            left.add(a, 128);
            right.add(b, covered);
            let mut out = Vec::new();
            left.write_pairs(&mut out, &right).unwrap();
            String::from_utf8(out).unwrap()
        };
        let clock = packet_return(512, 896, Some(384), 128, 256);
        assert_eq!(clock, Some(896));
        assert_eq!(packet_return(512, 896, Some(256), 128, 256), None);
        let a = make(0, clock);
        let line = report(&a, &a, 256);
        assert_eq!(line.lines().count(), 1);
        assert!(line.contains("covered 256 frames. Graph timestamps matched for 256,"));
        assert!(report(&a, &make(0, Some(897)), 256).contains("differed for 256"));
        assert!(report(&a, &make(0, None), 256).contains("could not be verified for 256"));
        assert!(report(&a, &a, 255).is_empty());
        assert!(report(&a, &make(1, clock), 256).is_empty());

        let mut b = make(0, clock);
        b.timing.as_mut().unwrap().runnable_wait_ns += 1;
        assert!(report(&a, &b, 256).is_empty());
        b.timing = None;
        assert!(report(&a, &b, 256).is_empty());
        b.timing = a.timing;
        b.empty = EmptySpan::Positioned {
            first: 128,
            frames: 128,
            chunks: 2,
        };
        assert!(report(&a, &b, 256).is_empty());
        b.empty = EmptySpan::Positioned {
            first: 0,
            frames: 128,
            chunks: 1,
        };
        assert!(report(&a, &b, 256).is_empty());
        b.prior = 256;
        assert!(report(&a, &b, 256).is_empty());
    }

    #[test]
    fn trailing_empty_requires_the_entire_double_loss_and_a_short_wait() {
        let example = || Jump {
            prior: 128,
            empty: EmptySpan::Positioned {
                first: 138,
                frames: 128,
                chunks: 1,
            },
            ..jump(10..266, Some(2_666_666))
        };
        let gap = example();
        let report = |jumps: &[Jump], start| {
            let counts = classify(
                from_ref(&(start..266)),
                from_ref(&(40..180)),
                jumps,
                0..266,
                [126 - start, 140],
            )
            .unwrap();
            let mut out = Vec::new();
            write_empty(&mut out, "System audio", &counts).unwrap();
            String::from_utf8(out).unwrap()
        };
        let one = |gap: &Jump| report(from_ref(gap), 10);
        assert_eq!(
            one(&gap).lines().nth(1),
            Some("System audio gap 0 lost 256 mix frames with runnable wait below one prior packet duration. EMPTY marks only the last 128 frames.")
        );
        assert_eq!(report(from_ref(&gap), 11).lines().count(), 1);
        let overlap = jump(11..12, None);
        assert_eq!(report(&[overlap, gap], 10).lines().count(), 1);

        let mut gap = example();
        gap.timing.as_mut().unwrap().runnable_wait_ns += 1;
        assert_eq!(one(&gap).lines().count(), 1);
        gap.timing = None;
        assert_eq!(one(&gap).lines().count(), 1);
        gap.timing = jump(0..1, Some(0)).timing;
        gap.empty = EmptySpan::Positioned {
            first: 10,
            frames: 128,
            chunks: 1,
        };
        assert_eq!(one(&gap).lines().count(), 1);
    }

    #[test]
    fn empty_coverage_excludes_reused_positions_and_unpositioned_declarations() {
        let mut jumps = [
            jump(0..10, None),
            jump(5..7, Some(0)),
            jump(10..12, None),
            jump(12..14, None),
        ];
        jumps[0].empty = EmptySpan::Positioned {
            first: 3,
            frames: 6,
            chunks: 1,
        };
        jumps[2].empty = EmptySpan::None;
        jumps[3].empty = EmptySpan::Disjoint;
        let counts = classify(&[2..15], &[4..8], &jumps, 2..15, [9, 4]).unwrap();
        // Covered at 3, 4, 7, 8. Unknown at 5, 6, 12, 13, 14.
        assert_eq!(counts[0].empty.frames(true), 2);
        assert_eq!(counts[1].empty.frames(true), 2);
        let mut out = Vec::new();
        write_empty(&mut out, "Microphone", &counts).unwrap();
        assert_eq!(
            String::from_utf8(out).unwrap(),
            "Microphone EMPTY declarations for 13 missing mix frames. Covered 4, outside 4, unknown 5.\n"
        );
    }

    #[test]
    fn pending_reads_count_unique_packet_gaps_even_without_scheduler_samples() {
        use studio_core::audio::{GapState::*, SharedRead};
        let row = |range, states| SharedRead { range, states };
        let reads = [
            row(100..110, [Underrun, Hole]),
            row(110..120, [Underrun, Underrun]),
            row(120..130, [Expired, Underrun]),
        ];
        let jumps = [
            jump(100..115, None),
            jump(108..110, Some(0)),
            jump(115..123, Some(10_666_667)),
            jump(125..130, Some(10_666_666)),
        ];
        let system = PendingReads::measure(&reads, 0, &jumps, 100..130).unwrap();
        let mic = PendingReads::measure(&reads, 1, &jumps, 100..130).unwrap();
        assert_eq!(
            (system.frames, system.matched, system.long, system.timed),
            (20, 18, 5, 5)
        );
        assert_eq!(
            (mic.frames, mic.matched, mic.long, mic.timed),
            (20, 18, 8, 13)
        );
        assert!(PendingReads::measure(&reads, 1, &jumps, 100..129).is_none());
        assert!(PendingReads::measure(&reads[..1], 1, &jumps, 100..130).is_none());
        let mut out = Vec::new();
        system.write(&mut out, "System audio").unwrap();
        assert_eq!(
            String::from_utf8(out).unwrap(),
            "System audio pending during shared loss: 18 of 20 mix frames also fall inside a unique packet timestamp gap. Capture runnable wait reached one packet period for 5 of 5 frames with timing.\n"
        );
    }

    #[test]
    fn shared_read_states_use_relative_positions_and_keep_input_order() {
        use studio_core::audio::{GapState::*, SharedRead};
        fn render(rows: Option<&[SharedRead]>) -> String {
            let mut out = Vec::new();
            write_other_reads(&mut out, rows, 100, 480).unwrap();
            String::from_utf8(out).unwrap()
        }
        let mut rows = [
            SharedRead {
                range: 102..130,
                states: [Hole, Expired],
            },
            SharedRead {
                range: 130..580,
                states: [Underrun, Hole],
            },
        ];
        assert_eq!(
            render(Some(&rows)),
            concat!(
                "Shared reads outside joint holes: 2 intervals\n",
                "Shared read state: 0 starts 2 for 28 mix frames, system hole, microphone expired\n",
                "Shared read state: 1 starts 30 for 450 mix frames, system underrun, microphone hole\n"
            )
        );
        assert_eq!(
            render(Some(&[])),
            "Shared reads outside joint holes: 0 intervals\n"
        );
        rows[1].range.end += 1;
        assert_eq!(
            render(Some(&rows)),
            "Shared reads outside joint holes: unavailable\n"
        );
        assert_eq!(render(Some(&rows)), render(None));
    }

    #[test]
    fn simultaneous_buffer_holes_use_relative_positions_and_reject_incomplete_reads() {
        fn render(ranges: Option<&[Range<u64>]>) -> String {
            let mut out = Vec::new();
            write_buffered_holes(&mut out, ranges, 100, 480).unwrap();
            String::from_utf8(out).unwrap()
        }
        assert_eq!(
            render(Some(&[120..130, 300..580])),
            "Simultaneous buffer hole trace: 2 intervals\nSimultaneous buffer hole: 0 starts 20 for 10 mix frames\nSimultaneous buffer hole: 1 starts 200 for 280 mix frames\n"
        );
        assert_eq!(
            render(Some(&[])),
            "Simultaneous buffer hole trace: 0 intervals\n"
        );
        assert_eq!(
            render(None),
            "Simultaneous buffer hole trace: unavailable\n"
        );
        assert_eq!(render(Some(&[99..110, 200..230])), render(None));
        assert_eq!(render(Some(&[110..120, 200..581])), render(None));
    }

    #[test]
    fn shared_empty_uses_joint_positions_even_without_scheduler_measurements() {
        let report = |system: &[Jump], mic: &[Jump]| {
            let shared = |jumps| {
                let span = 10..266;
                let [_, both] =
                    classify(from_ref(&span), from_ref(&span), jumps, 10..266, [0, 256]).unwrap();
                both.empty
            };
            let mut out = Vec::new();
            shared(system)
                .write_shared(&mut out, &shared(mic), 256)
                .unwrap();
            String::from_utf8(out).unwrap()
        };
        let marked = |first| Jump {
            empty: EmptySpan::Positioned {
                first,
                frames: 128,
                chunks: 1,
            },
            ..jump(10..266, None)
        };
        let both = [marked(138)];
        assert_eq!(
            report(&both, &both),
            "PipeWire EMPTY coverage of 256 shared missing mix frames. Both inputs 128, system only 0, microphone only 0, neither 128, unknown 0.\n"
        );
        assert!(report(&both, &[marked(74)]).ends_with(
            "Both inputs 64, system only 64, microphone only 64, neither 64, unknown 0.\n"
        ));
        let mic = [
            Jump {
                empty: EmptySpan::None,
                ..jump(10..200, None)
            },
            jump(50..60, None),
            jump(200..266, None),
        ];
        assert!(report(&both, &mic).ends_with(
            "Both inputs 0, system only 62, microphone only 0, neither 118, unknown 76.\n"
        ));
        assert!(report(&both, &[]).ends_with("unknown 256.\n"));
    }

    #[test]
    fn peak_poll_keeps_zero_wait_separate_from_unavailable_callback() {
        let ns = Duration::from_nanos;
        let mut poll = NativePollTiming {
            poll_request_ms: 10,
            intervening_polls: 2,
            intervening_time: None,
            intervening_work: None,
            previous_publication: None,
            before_final_poll: ns(31),
            until_dequeue: ns(15),
            until_first_process: Some(ns(12)),
            first_process_cpu: None,
            input_after_first: Some(ns(2)),
            phases: Some(studio_platform::linux::audio::NativePollPhases {
                wall_ns: [4, 0, 8],
                cpu_ns: None,
                wait_cpu_ns: None,
            }),
        };
        assert_eq!(final_event_ns(&poll), Some((0, 11)));
        let describe = |poll: &NativePollTiming| {
            let mut out = Vec::new();
            write_poll(&mut out, "Microphone", "shared", 3, poll).unwrap();
            String::from_utf8(out).unwrap()
        };
        assert_eq!(
            describe(&poll),
            "Microphone shared loss at gap 3 from dispatch to dequeue. Before final poll 31 ns (2 intervening polls), until first audio callback 12 ns (including 0 ns in event wait), then 3 ns to dequeue.\n"
        );
        assert_eq!(
            EventWait::read(&poll),
            Some(EventWait {
                wall_ns: 0,
                cpu_ns: None,
                after_ns: 8,
                after_cpu_ns: None,
                to_dequeue_ns: 11,
            })
        );
        let mut phases = poll.phases.unwrap();
        phases.wall_ns = [1, 10, 1];
        phases.wait_cpu_ns = Some(0);
        poll.phases = Some(phases);
        assert_eq!(final_event_ns(&poll), Some((10, 4)));
        assert_eq!(EventWait::read(&poll).unwrap().cpu_ns, Some(0));
        assert_eq!(EventWait::read(&poll).unwrap().after_cpu_ns, None);
        phases.wait_cpu_ns = Some(11);
        poll.phases = Some(phases);
        assert_eq!(EventWait::read(&poll).unwrap().cpu_ns, None);
        phases.cpu_ns = Some([0, 3, 1]);
        phases.wait_cpu_ns = Some(3);
        poll.phases = Some(phases);
        assert_eq!(EventWait::read(&poll).unwrap().cpu_ns, Some(3));
        assert_eq!(EventWait::read(&poll).unwrap().after_cpu_ns, Some(1));
        poll.until_first_process = Some(ns(15));
        assert_eq!(final_event_ns(&poll), None);
        assert_eq!(EventWait::read(&poll), None);
        assert!(describe(&poll).ends_with("callback 15 ns, then 0 ns to dequeue.\n"));
        for first in [None, Some(ns(16))] {
            poll.until_first_process = first;
            assert!(describe(&poll).ends_with("final poll to dequeue 15 ns.\n"));
        }
    }

    #[test]
    fn worker_bounds_prefer_first_tie_and_count_unique_positions_without_schedstat() {
        let ns = Duration::from_nanos;
        let measured = |range, cpu, a, b| Jump {
            worker_cpu: Some((ns(cpu), [ns(a), ns(b)])),
            ..jump(range, None)
        };
        let jumps = [
            measured(7..10, 5, 25, 30),
            measured(0..4, 3, 23, 50),
            measured(1..3, 1, 90, 92),
            measured(4..6, 9, 8, 10),
        ];
        let [only, shared] = classify(&[0..11], &[4..7], &jumps, 0..11, [8, 3]).unwrap();
        assert_eq!((only.unknown, only.ambiguous, only.unmatched), (5, 2, 1));
        let mut text = Vec::new();
        only.write(&mut text, "Microphone", "single-input").unwrap();
        shared.write(&mut text, "Microphone", "shared").unwrap();
        let report = String::from_utf8(text).unwrap();
        assert!(report.contains(
            "worker CPU timing covered 5 of 8 single-input missing frames. Largest lower bound at gap 0 with 20 to 25 ns off CPU and 5 ns on CPU."
        ));
        assert!(report.contains(
            "worker CPU timing covered 2 of 3 shared missing frames. Largest lower bound at gap 3 with 0 to 1 ns off CPU and 9 ns on CPU."
        ));
    }

    #[test]
    fn splits_exclusive_from_shared_loss_and_preserves_fractional_periods() {
        let jumps = [
            jump(90..140, Some(10_666_666)),
            jump(140..200, Some(10_666_667)),
        ];
        let [only, both] = classify(
            &[100..150, 170..210],
            &[120..150, 180..190],
            &jumps,
            100..210,
            [50, 40],
        )
        .unwrap();
        assert_eq!(
            only,
            Counts {
                shorter: 20,
                long: 20,
                unmatched: 10,
                ..Counts::default()
            }
        );
        assert_eq!(
            both,
            Counts {
                shorter: 20,
                long: 20,
                ..Counts::default()
            }
        );
    }

    #[test]
    fn nested_clock_resets_do_not_double_count_or_impute_a_zero_wait() {
        let jumps = [
            jump(5..8, Some(u64::MAX)),
            jump(0..10, None),
            jump(10..12, Some(0)),
        ];
        let [only, both] = classify(&[0..12, 17..18], &[], &jumps, 0..18, [13, 0]).unwrap();
        assert_eq!(
            only,
            Counts {
                shorter: 2,
                zero: 2,
                ambiguous: 3,
                unknown: 7,
                unmatched: 1,
                ..Counts::default()
            }
        );
        assert_eq!(both.total(), 0);
    }

    #[test]
    fn zero_wait_is_a_subset_of_shorter_for_each_kind_of_loss() {
        let mut invalid = jump(14..16, Some(0));
        invalid.prior = 0;
        let jumps = [
            jump(0..10, Some(0)),
            jump(1..3, Some(0)),
            jump(10..14, Some(1)),
            invalid,
            jump(16..18, None),
        ];
        let [only, both] =
            classify(&[0..18, 19..21], &[5..11, 16..17], &jumps, 0..21, [13, 7]).unwrap();
        assert_eq!(
            (only.zero, only.shorter, only.unknown, only.ambiguous),
            (3, 6, 3, 2)
        );
        assert_eq!((both.zero, both.shorter, both.unknown), (5, 6, 1));
        let mut out = Vec::new();
        only.write(&mut out, "System audio", "single-input")
            .unwrap();
        both.write(&mut out, "System audio", "shared").unwrap();
        let text = String::from_utf8(out).unwrap();
        assert_eq!(text.matches("capture wait overlap").count(), 2);
        assert!(text.contains("zero runnable wait covered 3 of 6 single-input missing frames"));
        assert!(text.contains("zero runnable wait covered 5 of 6 shared missing frames"));
        assert_eq!(text.matches("Check PipeWire xrun counters").count(), 2);
    }

    #[test]
    fn positive_and_unavailable_waits_do_not_trigger_zero_advice() {
        let mut out = Vec::new();
        for wait in [None, Some(1), Some(u64::MAX)] {
            let mut counts = Counts::default();
            counts.add(&[jump(0..3, wait)], 0, 3);
            counts.write(&mut out, "Microphone", "shared").unwrap();
        }
        let text = String::from_utf8(out).unwrap();
        assert_eq!(text.lines().count(), 3);
        assert!(!text.contains("zero runnable wait"));
    }

    fn timed(range: Range<u64>, elapsed: u64, wait: u64) -> Jump {
        let mut j = jump(range, Some(wait));
        j.timing.as_mut().unwrap().elapsed = std::time::Duration::from_nanos(elapsed);
        j
    }

    #[test]
    fn ready_wait_separates_runnable_delay_and_excludes_unmeasured_positions() {
        let make = |range, wait, ready_wait_ns, wall_ns| Jump {
            prior: 128,
            ready_wait_ns,
            event: Some(EventWait {
                wall_ns,
                to_dequeue_ns: 0,
                cpu_ns: None,
                after_ns: 0,
                after_cpu_ns: None,
            }),
            ..jump(range, wait)
        };
        let long = Some(2_666_667);
        let short = Some(2_666_666);
        let jumps = [
            make(0..8, long, Some(2_666_667), 2_666_666),
            make(6..10, short, Some(2_666_667), 0),
            make(10..11, long, Some(2_666_666), 0),
            make(11..12, short, None, 0),
            make(12..13, long, Some(2_666_667), 2_666_667),
            make(13..14, None, Some(2_666_667), 0),
        ];
        let [only, both] = classify(
            from_ref(&(0..14)),
            from_ref(&(4..6)),
            &jumps,
            0..14,
            [12, 2],
        )
        .unwrap();
        let mut text = Vec::new();
        only.write(&mut text, "Microphone", "single-input").unwrap();
        assert!(String::from_utf8(text).unwrap().contains(
            "for 7 single-input missing frames. The earlier wait reached one packet period for 6 of them, including 4 with runnable wait at least one period."
        ));
        assert_eq!(both.ready_frames, 2);
        assert_eq!(both.ready_period, 2);
        assert_eq!(both.ready_long_runnable, 2);
    }

    #[test]
    fn peer_wait_counts_only_unique_loss_with_both_short_waits() {
        let mut jumps = [
            jump(0..8, Some(2_613_226)),
            jump(8..10, Some(0)),
            jump(10..12, Some(2_666_667)),
            jump(12..14, Some(0)),
            jump(14..16, Some(0)),
            jump(16..18, Some(0)),
            jump(6..8, Some(0)),
        ];
        for jump in &mut jumps {
            jump.prior = 128;
            jump.peer_wait_ns = Some(2_666_667);
            jump.event = Some(EventWait {
                wall_ns: 2_966,
                to_dequeue_ns: 0,
                cpu_ns: None,
                after_ns: 0,
                after_cpu_ns: None,
            });
        }
        jumps[1].peer_wait_ns = Some(2_666_666);
        jumps[1].event.as_mut().unwrap().wall_ns = 0;
        jumps[3].event.as_mut().unwrap().wall_ns = 2_666_667;
        jumps[4].event = None;
        jumps[5].peer_wait_ns = None;
        let [only, both] = classify(&[0..18], &[4..6], &jumps, 0..18, [16, 2]).unwrap();
        assert_eq!((only.peer_frames, only.peer_period), (6, 4));
        assert_eq!((both.peer_frames, both.peer_period), (2, 2));
        let mut out = Vec::new();
        only.write(&mut out, "System audio", "single-input")
            .unwrap();
        let text = String::from_utf8(out).unwrap();
        assert!(text.contains(
            "6 single-input missing frames with short runnable and final event waits. The earlier event wait reached one packet period for 4 of them."
        ));
    }

    #[test]
    fn intervening_time_counts_short_wait_positions_even_without_event_hooks() {
        let mut jumps = [
            jump(0..6, Some(0)),
            jump(6..8, Some(1)),
            jump(8..10, Some(10_666_667)),
            jump(10..13, Some(0)),
            jump(13..15, Some(1)),
            jump(15..17, None),
        ];
        for (index, ns) in [(0, 10_666_667), (1, 10_666_666), (2, 99_000_000), (3, 0)] {
            jumps[index].intervening = Some(Duration::from_nanos(ns));
        }
        jumps[5].intervening = Some(Duration::from_secs(1));
        let [only, shared] = classify(&[0..17], &[3..7], &jumps, 0..17, [13, 4]).unwrap();
        let mut out = Vec::new();
        only.write(&mut out, "System audio", "single-input")
            .unwrap();
        shared.write(&mut out, "System audio", "shared").unwrap();
        let text = String::from_utf8(out).unwrap();
        assert!(text.contains(
            "intervening polls measured for 7 of 9 single-input missing frames with short runnable wait. Combined poll time reached one packet period in 3 of them."
        ));
        assert!(text.contains(
            "intervening polls measured for 4 of 4 shared missing frames with short runnable wait. Combined poll time reached one packet period in 3 of them."
        ));
        assert!(!text.contains("final event wait measured"));
    }

    #[test]
    fn long_wait_uses_both_sides_of_the_final_event_and_only_unique_loss() {
        let make = |range, wait, wall_ns, to_dequeue_ns| Jump {
            prior: 128,
            event: Some(EventWait {
                wall_ns,
                cpu_ns: None,
                after_ns: 0,
                after_cpu_ns: None,
                to_dequeue_ns,
            }),
            ..jump(range, Some(wait))
        };
        let period = 2_666_667;
        let mut jumps = [
            make(0..8, period, 2_666_667, 2_666_666),
            make(8..10, period, 2_666_667, 2_666_667),
            make(10..12, period, 2_666_666, 0),
            make(12..15, period, 2_666_667, 0),
            make(15..17, period - 1, 2_666_667, 0),
            jump(2..4, None),
        ];
        jumps[3].event = None;
        let [only, shared] = classify(
            from_ref(&(0..17)),
            from_ref(&(5..15)),
            &jumps,
            0..17,
            [7, 10],
        )
        .unwrap();
        assert_eq!(only.ambiguous, 2);
        assert_eq!(only.shorter, 2);
        assert_eq!(only.long_event_quick_dequeue, 3);
        let mut out = Vec::new();
        shared.write(&mut out, "Microphone", "shared").unwrap();
        assert!(String::from_utf8(out).unwrap().contains(
            "Microphone long runnable wait covered 10 shared missing frames. For 3 of 7 measured frames the final event wait lasted at least one packet period and dequeue followed in less than one period."
        ));
    }

    #[test]
    fn short_wait_peak_counts_positions_and_keeps_the_earliest_tie() {
        let mut jumps = [
            jump(6..12, Some(0)),
            jump(0..4, Some(10_666_666)),
            jump(4..6, Some(10_666_667)),
            jump(12..14, Some(10)),
            jump(14..16, None),
        ];
        for (index, wall_ns) in [(0, 90), (1, 90), (2, 200), (4, 300)] {
            jumps[index].event = Some(EventWait {
                wall_ns,
                cpu_ns: (index != 0).then_some(0),
                to_dequeue_ns: 0,
                after_ns: 0,
                after_cpu_ns: None,
            });
        }
        let [only, both] = classify(&[0..6, 6..16], &[2..4, 4..6], &jumps, 0..16, [12, 4]).unwrap();
        assert_eq!((only.shorter, only.event_frames), (10, 8));
        assert_eq!((both.shorter, both.event_frames), (2, 2));
        let mut out = Vec::new();
        only.write(&mut out, "Microphone", "single-input").unwrap();
        both.write(&mut out, "Microphone", "shared").unwrap();
        let text = String::from_utf8(out).unwrap();
        assert!(text.contains(
            "8 of 10 single-input missing frames with short runnable wait. Longest at gap 0 lasted 90 ns, thread CPU unavailable."
        ));
        assert!(text.contains(
            "2 of 2 shared missing frames with short runnable wait. Longest at gap 1 lasted 90 ns, thread CPU 0 ns."
        ));
    }

    #[test]
    fn time_after_wait_separates_cpu_coverage_and_single_input_loss() {
        let mut jumps = [
            jump(0..128, Some(0)),
            jump(128..256, Some(0)),
            jump(256..384, Some(0)),
            jump(384..512, Some(0)),
            jump(512..640, Some(2_666_667)),
        ];
        let phases = [
            (3_565_304, Some(3_565_109)),
            (2_666_667, None),
            (2_666_667, Some(2_666_666)),
            (2_666_666, Some(2_666_666)),
            (5_000_000, Some(5_000_000)),
        ];
        for (jump, (after_ns, after_cpu_ns)) in jumps.iter_mut().zip(phases) {
            jump.prior = 128;
            jump.event = Some(EventWait {
                wall_ns: 2_650_154,
                cpu_ns: Some(10_748),
                after_ns,
                after_cpu_ns,
                to_dequeue_ns: after_ns.into(),
            });
        }
        let [only, both] = classify(&[0..640], &[128..640], &jumps, 0..640, [128, 512]).unwrap();
        let mut out = Vec::new();
        only.write(&mut out, "System audio", "single-input")
            .unwrap();
        both.write(&mut out, "System audio", "shared").unwrap();
        let text = String::from_utf8(out).unwrap();
        assert!(text.contains(
            "first audio callback reached one packet period for 128 of 128 single-input missing frames with short runnable wait. Thread CPU reached one period for 128 of 128 measured in that subset."
        ));
        assert!(text.contains(
            "first audio callback reached one packet period for 256 of 384 shared missing frames with short runnable wait. Thread CPU reached one period for 0 of 128 measured in that subset."
        ));
    }

    #[test]
    fn longest_delayed_dispatch_keeps_earliest_trace_index_per_loss_class() {
        let jumps = [
            timed(10..14, 30_000_000, 6),
            timed(0..4, 30_000_000, 1),
            timed(4..8, 21_333_334, 0),
            timed(8..10, 21_333_333, 2),
            timed(14..16, 55_000_000, 10_666_667),
            timed(16..18, 70_000_000, 1),
            timed(16..18, 71_000_000, 1),
        ];
        let [only, both] =
            classify(&[0..8, 8..18], &[4..8, 8..10], &jumps, 0..18, [12, 6]).unwrap();
        assert_eq!(only.delayed, Some((0, jumps[0].timing.unwrap())));
        assert_eq!(both.delayed, Some((2, jumps[2].timing.unwrap())));
        assert_eq!(
            (only.long, only.shorter, only.ambiguous, both.zero),
            (2, 8, 2, 4)
        );
        let mut out = Vec::new();
        only.write(&mut out, "Microphone", "single-input").unwrap();
        both.write(&mut out, "Microphone", "shared").unwrap();
        let text = String::from_utf8(out).unwrap();
        assert!(text.contains(
            "single-input loss occurred at gap 0, elapsed 30000000 ns, CPU 1000 ns, runnable wait 6 ns"
        ));
        assert!(text.contains("shared loss occurred at gap 2, elapsed 21333334 ns"));
        assert!(text.contains("zero runnable wait covered 4 of 6 shared"));
    }

    #[test]
    fn no_peak_below_two_fractional_periods_or_without_a_unique_short_wait() {
        for jump in [
            timed(0..4, 21_333_333, 100),
            timed(0..4, 60_000_000, 10_666_667),
            jump(0..4, None),
            timed(4..8, 70_000_000, 0),
        ] {
            let mut counts = Counts::default();
            counts.add(&[jump], 0, 4);
            assert_eq!(counts.delayed, None);
        }
    }

    #[test]
    fn stream_pause_counts_unique_positions_even_without_timing() {

        let mut paused = jump(2..12, None);
        paused.stream_paused = true;
        let jumps = [paused, jump(4..7, Some(0)), jump(12..14, Some(0))];
        let [only, both] = classify(
            from_ref(&(0..14)),
            from_ref(&(6..10)),
            &jumps,
            0..14,
            [10, 4],
        )
        .unwrap();
        // Single input has 2..4 and 10..12. Shared has 7..10.
        assert_eq!((only.paused[&0], both.paused[&0]), (4, 3));
        assert_eq!((only.ambiguous, both.ambiguous), (2, 1));
        assert_eq!((only.unknown, both.unknown), (4, 3));
        let mut out = Vec::new();
        only.write(&mut out, "System audio", "single-input")
            .unwrap();
        both.write(&mut out, "System audio", "shared").unwrap();
        let text = String::from_utf8(out).unwrap();
        assert!(text.contains("pauses marked gaps covering 4 of 10 single-input missing frames"));
        assert!(text.contains("pauses marked gaps covering 3 of 4 shared missing frames"));
    }

    #[test]
    fn compares_waits_on_both_sides_of_raw_gaps_without_rounding_up() {
        let mut waits = AdjacentWaits::default();
        let mut out = Vec::new();
        let long = Some(2_666_667);
        let short = Some(2_666_666);
        waits.observe(128, None, long);
        waits.observe(128, long, None);
        waits.observe(0, short, short);
        waits.write(&mut out, "Microphone", 3).unwrap();
        assert!(out.is_empty());
        waits.observe(128, long, short);
        waits.observe(128, long, Some(0));
        waits.observe(128, Some(0), long);
        waits.observe(128, long, long);
        waits.observe(128, short, short);
        waits.observe(u64::MAX, Some(u64::MAX), Some(0));
        waits.write(&mut out, "Microphone", 9).unwrap();
        assert_eq!(
            String::from_utf8(out).unwrap(),
            "Microphone paired capture waits at 6 of 9 raw timestamp gaps. Runnable wait reached one packet period before the gap only at 2, on return only at 1, in both intervals at 1, in neither at 2.\n"
        );
    }

    #[test]
    fn repeated_pause_summary_merges_classes_and_breaks_ties_by_trace_index() {
        let mut jumps = [jump(20..30, None), jump(10..20, None), jump(0..10, None)];
        let mut out = Vec::new();
        let missing = [0..8, 10..24, 26..30];
        let shared = [2..6, 10..15, 21..23];
        jumps[0].stream_paused = true;
        let counts = classify(&missing, &shared, &jumps, 0..30, [15, 11]).unwrap();
        write_repeated(&mut out, "Microphone", &counts).unwrap();
        assert!(out.is_empty());
        jumps[2].stream_paused = true;
        let counts = classify(&missing, &shared, &jumps, 0..30, [15, 11]).unwrap();
        write_repeated(&mut out, "Microphone", &counts).unwrap();
        assert_eq!(
            String::from_utf8(out).unwrap(),
            "Microphone pause markers on 2 distinct timestamp gaps. Largest mix loss 8 frames at gap 0.\n"
        );
    }

    #[test]
    fn measured_zero_wait_does_not_imply_a_stream_pause() {
        let mut counts = Counts::default();
        counts.add(&[timed(0..128, 55_000_000, 0)], 0, 128);
        let mut out = Vec::new();
        counts.write(&mut out, "Microphone", "shared").unwrap();
        let text = String::from_utf8(out).unwrap();
        assert!(text.contains("longest dispatch interval"));
        assert!(!text.contains("PipeWire stream pauses"));
    }

    #[test]
    fn missing_attribution_reports_only_checked_input_totals() {
        let mut report = AudioReport {
            expected: 480,
            rates: Default::default(),
            levels: Default::default(),
            stats: Default::default(),
            skips: Default::default(),
            gaps: Default::default(),
            late: Default::default(),
        };
        report.levels.received = [352, 480];
        report.levels.origin = Some(0);
        report.levels.shared = studio_core::audio::SharedGaps::traced();
        for source in &mut report.stats {
            source.stamps.gaps = 66;
            source.stamps.packets = 71;
            let graph = &mut source.dispatch.graph;
            graph.enable_trace();
            let pairs = graph.ready_pairs.as_mut().unwrap();
            for wait in [None, Some(0), Some(2_666_666)] {
                pairs.observe(0, 128, None, wait);
            }
            pairs.observe(-1, 128, None, Some(8_000_000));
            for _ in 0..64 {
                pairs.observe(128, 128, None, None);
                graph.raw_wait.observe(128, 128, None, None, None);
            }
            for wait in [2_666_667, 0] {
                pairs.observe(128, 128, None, Some(wait));
                let timing = timed(0..128, 6_000_000, wait).timing;
                let end = (wait == 0).then_some(480);
                graph.raw_wait.observe(128, 128, timing, end, None);
            }
        }
        let mut out = Vec::new();
        recording_waits(&mut out, &report).unwrap();
        let text = String::from_utf8(out).unwrap();
        assert!(text.contains(
            "System audio runnable wait reached the prior packet duration at 1 of 2 measured raw gaps and 0 of 2 measured contiguous pairs. Unmeasured gaps 64, contiguous pairs 1."
        ));
        assert!(text.contains("System audio capture wait overlap unavailable"));
        assert!(text.contains("had 66 raw timestamp gaps across the recording"));
        assert!(text.contains("was shorter at 1, and was unavailable at 64"));
        assert!(text.contains("Check CPU contention"));
        assert!(text.contains("despite short runnable wait at 1 of 66"));
        assert!(text.contains("returning packet at 1 of 66 raw timestamp gaps"));
        assert!(text.contains("last pause-marked raw gap 65 starts 352 frames"));
        assert!(!text.contains("Microphone"));
        assert!(!text.contains("missing frames"));

        report.stats[0].stamps.gaps += 1;
        let mut out = Vec::new();
        recording_waits(&mut out, &report).unwrap();
        assert_eq!(
            out,
            b"System audio capture wait overlap unavailable (incomplete trace).\n"
        );
    }

    #[test]
    fn rejects_inconsistent_counts_clocks_and_shared_positions() {
        let spans = [2..6, 7..11];
        assert!(classify(&spans, &[], &[], 2..11, [7, 0]).is_none());
        assert!(classify(&spans, &[], &[], 3..11, [8, 0]).is_none());
        assert!(classify(&spans, &[5..8, 8..9], &[], 2..11, [5, 3]).is_none());
        assert!(classify(&[2..6, 5..7], &[], &[], 2..11, [5, 0]).is_none());
    }
}
