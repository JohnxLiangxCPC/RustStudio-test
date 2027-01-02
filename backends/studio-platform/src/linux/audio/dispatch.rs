//! Keep the native event loop running while the mixer handles video or output.
use super::event_wait::{NativePollPhases, WaitHook};
use super::{
    AudioLatency, Batch, BatchTransfer, DispatchOverflow, Endpoint, InputRequest, MicrophonePin,
    Packet, PendingPacket, Streams,
};
use crate::schedstat::Reader;
use std::{
    collections::VecDeque,
    io,
    ops::Range,
    sync::{
        Arc, Condvar, Mutex,
        atomic::{AtomicBool, AtomicU64, Ordering},
        mpsc,
    },
    thread::{self, JoinHandle},
    time::{Duration, Instant},
};

/// Compute the remaining wait after acquiring the queue lock.
fn wait_budget(now: Instant, deadline: Option<Instant>) -> Duration {
    const MAX: Duration = Duration::from_millis(10);
    deadline.map_or(MAX, |due| due.saturating_duration_since(now).min(MAX))
}

type Pair = [Batch; 2];

struct Immediate<'a> {
    windows: [Range<u64>; 2],
    needed: [bool; 2],
    restart: [Range<u64>; 2],
    staggered: bool,
    empty_check: Option<&'a mut Option<[Instant; 3]>>,
}

impl Immediate<'_> {
    /// Fail closed unless both endpoints have a validated forward reset.
    /// The peer is still in the future and must stay in its original queue.
    fn deferred_peer(&self, pair: &Pair) -> Option<usize> {
        let end = self.restart[0].end;
        if !self.staggered
            || self.needed != [true; 2]
            || self.restart.iter().any(|r| r.is_empty() || r.end != end)
        {
            return None;
        }
        let system = pair[0].unmarked_sequence(&self.windows[0], Endpoint::System)?;
        let mic = pair[1].unmarked_sequence(&self.windows[1], Endpoint::Microphone)?;
        if self.restart[0].contains(&system) && mic >= end {
            Some(1)
        } else if self.restart[1].contains(&mic) && system >= end {
            Some(0)
        } else {
            None
        }
    }
}

/// One post-poll reading on the worker that owns both native streams.
#[derive(Clone, Copy)]
pub struct DispatchSample {
    poll_request_ms: u32,
    dispatched: i32,
    poll_start: Instant,
    iteration_end: Instant,
    // Existing thread clock read, bracketed by iteration_end and sample_start.
    poll_end_cpu: Option<Duration>,
    sample_start: Instant,
    #[cfg(feature = "linux-pipewire-verify")]
    sample_cpu_limit: Option<Duration>,
    first_process: Option<Instant>,
    first_process_cpu: Option<Duration>,
    phases: Option<NativePollPhases>,
    input_process: Option<Instant>,
    #[cfg(feature = "linux-pipewire-verify")]
    input_process_cpu: Option<Duration>,
    #[cfg(feature = "linux-pipewire-verify")]
    first_cpu_span: Option<Duration>,
    #[cfg(feature = "linux-pipewire-verify")]
    input_cpu_span: Option<Duration>,
    #[cfg(feature = "linux-pipewire-verify")]
    first_work: Option<super::FirstCallback>,
    poll_number: u64,
    // Wall time from poll start through the scheduler read, accumulated
    // before this iteration. Valid even when the history ring is disabled.
    prior_poll_ns: u64,
    previous_publication: Option<Publication>,
    earlier: EarlierPolls,
    at: Instant,
    counters: [u64; 3],
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct DispatchTiming {
    pub elapsed: Duration,
    pub runtime_ns: u64,
    pub runnable_wait_ns: u64,
    pub timeslices: u64,
}

impl DispatchTiming {
    fn between(
        (start, [old_cpu, old_wait, old_slices]): (Instant, [u64; 3]),
        (end, [cpu, wait, slices]): (Instant, [u64; 3]),
    ) -> Option<Self> {
        let elapsed = end.checked_duration_since(start)?;
        if elapsed.is_zero() {
            return None;
        }
        Some(Self {
            elapsed,
            runtime_ns: cpu.checked_sub(old_cpu)?,
            runnable_wait_ns: wait.checked_sub(old_wait)?,
            timeslices: slices.checked_sub(old_slices)?,
        })
    }
}

type WorkerSample = (Instant, [u64; 3]);

fn worker_sample() -> Option<WorkerSample> {
    // Open and close on this thread at stream start, timeline reset and
    // stop. Untraced workers never sample on ordinary polling iterations.
    let counters = Reader::current()?.sample()?;
    Some((Instant::now(), counters))
}

/// Reference into the bounded history without retaining a full sample per gap edge.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct DispatchKey {
    poll_number: u64,
    at: Instant,
}

impl DispatchKey {
    /// One-based traced iterations on the same worker since its last reset.
    /// Never compare numbers across recordings or across timeline resets.
    pub fn poll_span(self, prior: Self, intervening: u64) -> Option<[u64; 2]> {
        if prior.poll_number == 0 || self.poll_number == u64::MAX || self.at <= prior.at {
            return None;
        }
        let step = self.poll_number.checked_sub(prior.poll_number)?;
        (step.checked_sub(1)? == intervening).then_some([prior.poll_number, self.poll_number])
    }
}

/// Disjoint wall times outside polls, from the previous packet dispatch to
/// the start of the final poll.
#[derive(Clone, Copy, Default, Debug, PartialEq, Eq)]
pub struct BetweenPolls {
    pub transfer_and_unlock: Duration,
    /// Peer-only transfers start at the scheduler sample, including
    /// preparation and lock acquisition.
    pub peer_through_unlock: Duration,
    pub peer_publications: usize,
    pub notify: Duration,
    pub notifications: usize,
    /// From unlock or completed notification to the next poll start.
    pub resume: Duration,
    /// From an intermediate sample without PCM to the next poll start.
    pub empty_resume: Duration,
}

/// Complete iterations without a packet on this input. An audio callback
/// on either stream takes precedence over a zero descriptor count.
#[derive(Clone, Copy, Default, Debug, PartialEq, Eq)]
pub struct EarlierPolls {
    count: u64,
    pub with_callback: u64,
    pub timeouts: u64,
    /// No callback, native iteration returned EINTR. Other errors fail the poll.
    pub interrupted: u64,
    /// Only positive iterate results with no audio callback on either input.
    /// These elapsed and CPU totals exclude EINTR even in mixed intervals.
    pub ready_polls: u64,
    pub ready_ns: u64,
    pub ready_cpu_ns: u64,
    pub max_ready: i32,
    ready_wait_ns: u32,
    pub cpu_ns: u64,
    /// Whole iterations that entered an audio callback on either route.
    pub callback_poll_cpu_ns: u64,
    /// Whole iterations with no audio callback and no ready descriptors.
    pub timeout_cpu_ns: u64,
    /// Elapsed through the post-poll scheduler read, matching intervening_time.
    pub callback_poll_ns: u64,
    pub timeout_ns: u64,
    // Keep all three values from one iteration, never independent maxima.
    #[cfg(feature = "linux-pipewire-verify")]
    longest_timeout_ns: u64,
    #[cfg(feature = "linux-pipewire-verify")]
    longest_timeout_cpu_ns: u64,
    #[cfg(feature = "linux-pipewire-verify")]
    longest_timeout_wait_ns: Option<u32>,
    /// Sum of the prefixes ending at the first callback of each callback poll.
    pub before_callback_ns: u64,
    // [before SPA wait, inside wait] for callback, timeout and other polls.
    // An incomplete hook pair invalidates only the optional split.
    spa: [[u32; 2]; 3],
    // Missing CPU invalidates just this poll class. Wall measurements remain usable.
    #[cfg(feature = "linux-pipewire-verify")]
    wait_cpu: [u32; 3],
    /// Total wall time bracketing the first callback CPU clock, across
    /// callback-bearing intervening polls only. No extra clock reads.
    #[cfg(feature = "linux-pipewire-verify")]
    pub callback_clock_ns: Option<u32>,
    /// Zero-based callback poll index and the first local entry in that
    /// poll, in nanoseconds before the final poll. Only the last local
    /// iteration is retained, even if later polls served the peer.
    #[cfg(any(feature = "linux-pipewire-verify", feature = "linux-wait-trace"))]
    pub last_route_entry: Option<(u8, u32)>,
    skips: [super::CallbackSkips; 8],
    #[cfg(feature = "linux-wait-trace")]
    callback_waits: [u32; 8],
    #[cfg(feature = "linux-wait-trace")]
    first_was_ready: bool,
}

impl EarlierPolls {
    /// Only complete wait intervals. Missing hooks on EINTR do not matter.
    pub fn ready_wait_ns(&self) -> Option<u32> {
        (self.max_ready > 0 && self.ready_wait_ns != u32::MAX).then_some(self.ready_wait_ns)
    }

    /// First longest timeout by elapsed time and its own CPU and SPA wait.
    #[cfg(feature = "linux-pipewire-verify")]
    pub fn longest_timeout(&self) -> Option<(u64, u64, Option<u32>)> {
        (self.timeouts != 0 && self.longest_timeout_cpu_ns <= self.longest_timeout_ns).then_some((
            self.longest_timeout_ns,
            self.longest_timeout_cpu_ns,
            self.longest_timeout_wait_ns,
        ))
    }

    /// One entry per callback-bearing poll, never an incomplete prefix.
    pub fn callback_skips(&self) -> Option<&[super::CallbackSkips]> {
        let count = usize::try_from(self.with_callback).ok()?;
        self.skips.get(..count).filter(|items| !items.is_empty())
    }

    #[cfg(any(feature = "linux-pipewire-verify", feature = "linux-wait-trace"))]
    fn finish_route(&mut self, entry: Option<(u64, Instant)>, start: Instant) {
        self.last_route_entry = self.callback_skips().and_then(|entries| {
            let (index, at) = entry?;
            let index = u8::try_from(index).ok()?;
            entries.get(usize::from(index))?;
            let ns = u32::try_from(start.checked_duration_since(at)?.as_nanos()).ok()?;
            Some((index, ns))
        });
    }

    /// The only two intervening iterations were a callback and a
    /// positive native return with no audio callback. No extra clock read.
    #[cfg(feature = "linux-wait-trace")]
    pub fn ready_before_callback(&self) -> Option<bool> {
        (self.count == 2 && self.ready_polls == 1 && self.with_callback == 1)
            .then_some(self.first_was_ready)
    }

    /// SPA event waits in the same order as callback_skips. Never return
    /// a partial sequence or treat an unmeasured poll as a zero wait.
    #[cfg(feature = "linux-wait-trace")]
    pub fn callback_waits_ns(&self) -> Option<&[u32]> {
        let count = self.callback_skips()?.len();
        let waits = self.callback_waits.get(..count)?;
        let total = self.spa_wall_ns()?[0][1];
        (waits.iter().copied().try_fold(0u32, u32::checked_add) == Some(total)).then_some(waits)
    }

    fn record_skips(&mut self, skips: super::CallbackSkips) {
        if let Ok(index) = usize::try_from(self.with_callback)
            && let Some(slot) = self.skips.get_mut(index)
        {
            *slot = skips;
        }
    }

    /// One pair per class, with zero for an absent class. A missing hook
    /// must never look like a measured zero or a partial sum.
    pub fn spa_wall_ns(self) -> Option<[[u32; 2]; 3]> {
        (self.count > 0 && !self.spa.iter().flatten().any(|&v| v == u32::MAX)).then_some(self.spa)
    }

    /// CPU time between the SPA hooks, in the same class order as spa_wall_ns.
    /// A zero total for a class with no polls has no observations.
    #[cfg(feature = "linux-pipewire-verify")]
    pub fn spa_wait_cpu_ns(&self) -> [Option<u32>; 3] {
        self.wait_cpu.map(|ns| (ns != u32::MAX).then_some(ns))
    }

    // Called just before add() on a callback-bearing poll. The read must
    // fit after the SPA wait on this iteration, even if the total would fit.
    #[cfg(feature = "linux-pipewire-verify")]
    fn note_callback_clock(&mut self, span: Option<Duration>, phases: Option<NativePollPhases>) {
        let previous = if self.with_callback == 0 {
            Some(0)
        } else {
            self.callback_clock_ns
        };
        self.callback_clock_ns = (|| {
            let ns = u32::try_from(span?.as_nanos()).ok()?;
            (ns <= phases?.wall_ns[2]).then_some(())?;
            previous?.checked_add(ns)
        })();
    }

    fn add(
        &mut self,
        callback: Option<(Duration, super::CallbackSkips)>,
        dispatched: i32,
        cpu: Option<Duration>,
        wall_ns: u64,
        phases: Option<NativePollPhases>,
    ) {
        let class = match (callback, dispatched) {
            (Some(_), _) => 0,
            (None, 0) => 1,
            _ => 2,
        };
        let totals = &mut self.spa[class];
        if let Some(phases) = phases {
            for (sum, elapsed) in totals.iter_mut().zip(phases.wall_ns) {
                *sum = sum.saturating_add(elapsed);
            }
        } else {
            *totals = [u32::MAX; 2];
        }
        self.count = self.count.saturating_add(1);
        // A missing clock poisons only this input's current interval.
        let ns = cpu
            .and_then(|t| u64::try_from(t.as_nanos()).ok())
            .unwrap_or(u64::MAX);
        self.cpu_ns = self.cpu_ns.saturating_add(ns);
        #[cfg(feature = "linux-pipewire-verify")]
        {
            // Validate the residual per poll so a later idle iteration
            // cannot hide two clock reads that straddled an edge.
            let measured = phases.and_then(|phase| {
                let wait = phase.wait_cpu_ns?;
                let wall = phase.wall_ns[1];
                let outside_cpu = ns.checked_sub(u64::from(wait))?;
                let outside_wall = wall_ns.checked_sub(u64::from(wall))?;
                (wait <= wall && outside_cpu <= outside_wall).then_some(wait)
            });
            self.wait_cpu[class] =
                self.wait_cpu[class].saturating_add(measured.unwrap_or(u32::MAX));
        }
        if let Some((delay, skips)) = callback {
            self.record_skips(skips);
            #[cfg(feature = "linux-wait-trace")]
            if let Ok(i) = usize::try_from(self.with_callback)
                && let Some(slot) = self.callback_waits.get_mut(i)
            {
                *slot = phases.map_or(u32::MAX, |p| p.wall_ns[1]);
            }
            let prefix = u64::try_from(delay.as_nanos())
                .ok()
                .filter(|&n| n <= wall_ns)
                .unwrap_or(u64::MAX);
            self.before_callback_ns = self.before_callback_ns.saturating_add(prefix);
            self.callback_poll_ns = self.callback_poll_ns.saturating_add(wall_ns);
            self.with_callback = self.with_callback.saturating_add(1);
            self.callback_poll_cpu_ns = self.callback_poll_cpu_ns.saturating_add(ns);
        } else if dispatched == 0 {
            #[cfg(feature = "linux-pipewire-verify")]
            if self.timeouts == 0 || wall_ns > self.longest_timeout_ns {
                self.longest_timeout_ns = wall_ns;
                self.longest_timeout_cpu_ns = ns;
                self.longest_timeout_wait_ns = phases.map(|p| p.wall_ns[1]);
            }
            self.timeout_ns = self.timeout_ns.saturating_add(wall_ns);
            self.timeouts = self.timeouts.saturating_add(1);
            self.timeout_cpu_ns = self.timeout_cpu_ns.saturating_add(ns);
        } else if dispatched < 0 {
            self.interrupted = self.interrupted.saturating_add(1);
        } else {
            #[cfg(feature = "linux-wait-trace")]
            if self.count == 1 {
                self.first_was_ready = true;
            }
            self.ready_polls = self.ready_polls.saturating_add(1);
            self.max_ready = self.max_ready.max(dispatched);
            self.ready_ns = self.ready_ns.saturating_add(wall_ns);
            self.ready_cpu_ns = self.ready_cpu_ns.saturating_add(ns);
            let wait = phases.map_or(u32::MAX, |p| p.wall_ns[1]);
            self.ready_wait_ns = self.ready_wait_ns.saturating_add(wait);
        }
    }

    fn checked(self, count: u64, elapsed: Option<Duration>) -> Option<Self> {
        let total = u64::try_from(elapsed?.as_nanos()).ok()?;
        let other_ns = total
            .checked_sub(self.callback_poll_ns)?
            .checked_sub(self.timeout_ns)?;
        let other_cpu = self
            .cpu_ns
            .checked_sub(self.callback_poll_cpu_ns)?
            .checked_sub(self.timeout_cpu_ns)?;
        let other = count
            .checked_sub(self.with_callback)?
            .checked_sub(self.timeouts)?;
        let interrupted_ns = other_ns.checked_sub(self.ready_ns)?;
        let interrupted_cpu = other_cpu.checked_sub(self.ready_cpu_ns)?;
        (self.count == count
            && other.checked_sub(self.interrupted) == Some(self.ready_polls)
            && (self.max_ready > 0) == (self.ready_polls > 0)
            && self.ready_cpu_ns <= self.ready_ns
            && interrupted_cpu <= interrupted_ns
            && (self.interrupted != 0 || interrupted_ns == 0)
            && self.cpu_ns != u64::MAX
            && self.before_callback_ns != u64::MAX
            && self.before_callback_ns <= self.callback_poll_ns
            && self.callback_poll_cpu_ns <= self.callback_poll_ns
            && self.timeout_cpu_ns <= self.timeout_ns
            && (self.max_ready > 0 || self.ready_ns == 0))
            .then_some(self)
    }
}

/// Clock reads enclose the notification itself. The first read is inside
/// the unlock-to-notified interval and the second is inside return-to-poll.
#[cfg(feature = "linux-pipewire-verify")]
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct NotificationProbe {
    pub before: Duration,
    pub after: Duration,
    pub cpu: Option<Duration>,
}

#[cfg(feature = "linux-pipewire-verify")]
fn probe_notification(unlocked: Instant, wake: impl FnOnce()) -> (Instant, NotificationProbe) {
    let start = crate::schedstat::thread_cpu();
    let calling = Instant::now();
    wake();
    let notified = Instant::now();
    let end = crate::schedstat::thread_cpu();
    let finished = Instant::now();
    (
        notified,
        NotificationProbe {
            before: calling.duration_since(unlocked),
            after: finished.duration_since(notified),
            cpu: start.zip(end).and_then(|(a, b)| b.checked_sub(a)),
        },
    )
}

/// Worker wall times after acquiring the queue, for adjacent polls only.
/// The notification cost ends when notify_one returns, independently of
/// when the consumer gets to run.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct PublicationTiming {
    pub transfer_and_unlock: Duration,
    pub notify: Option<Duration>,
    #[cfg(feature = "linux-pipewire-verify")]
    pub notify_probe: Option<NotificationProbe>,
    pub return_to_poll: Duration,
    /// Both inputs share this dispatch. System first, then microphone.
    pub transfers: [BatchTransfer; 2],
}

#[derive(Clone, Copy)]
struct Publication {
    transfers: [BatchTransfer; 2],
    unlocked: Instant,
    notified: Option<Instant>,
    #[cfg(feature = "linux-pipewire-verify")]
    notify_probe: Option<NotificationProbe>,
}

impl Publication {
    fn timing(self, dispatch: Instant, next_poll: Instant) -> Option<PublicationTiming> {
        Some(PublicationTiming {
            transfers: self.transfers,
            #[cfg(feature = "linux-pipewire-verify")]
            notify_probe: self.notify_probe,
            transfer_and_unlock: self.unlocked.checked_duration_since(dispatch)?,
            notify: match self.notified {
                Some(at) => Some(at.checked_duration_since(self.unlocked)?),
                None => None,
            },
            return_to_poll: next_poll
                .checked_duration_since(self.notified.unwrap_or(self.unlocked))?,
        })
    }
}

/// Time from the previous queue dispatch to the next native dequeue.
/// The final poll can include waiting and callbacks for either input.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct NativePollTiming {
    /// Finite timeout passed to iterate. The worker can resume later.
    pub poll_request_ms: u32,
    pub intervening_polls: u64,
    /// Combined start-to-sample time of intervening iterations only.
    pub intervening_time: Option<Duration>,
    /// CPU through native poll return, excluding post-poll diagnostics.
    pub intervening_work: Option<EarlierPolls>,
    pub before_final_poll: Duration,
    pub previous_publication: Option<PublicationTiming>,
    pub until_dequeue: Duration,
    /// First audio process callback on either stream in the final poll.
    pub until_first_process: Option<Duration>,
    /// Polling thread CPU up to the first callback across both streams.
    /// Missing or inconsistent counters remain unknown.
    pub first_process_cpu: Option<Duration>,
    pub phases: Option<NativePollPhases>,
    /// Delay from the shared first entry to this input's first process
    /// callback. Neither callback is required to have dequeued a packet.
    pub input_after_first: Option<Duration>,
}

impl DispatchSample {
    pub fn history_key(&self) -> DispatchKey {
        DispatchKey {
            poll_number: self.poll_number,
            at: self.at,
        }
    }

    #[cfg(test)]
    fn mock(at: Instant, counters: [u64; 3]) -> Self {
        Self {
            at,
            counters,
            poll_request_ms: 10,
            dispatched: 0,
            poll_start: at,
            iteration_end: at,
            poll_end_cpu: None,
            sample_start: at,
            #[cfg(feature = "linux-pipewire-verify")]
            sample_cpu_limit: None,
            first_process: None,
            first_process_cpu: None,
            phases: None,
            input_process: None,
            #[cfg(feature = "linux-pipewire-verify")]
            input_process_cpu: None,
            #[cfg(feature = "linux-pipewire-verify")]
            first_cpu_span: None,
            #[cfg(feature = "linux-pipewire-verify")]
            input_cpu_span: None,
            #[cfg(feature = "linux-pipewire-verify")]
            first_work: None,
            poll_number: 0,
            prior_poll_ns: 0,
            previous_publication: None,
            earlier: EarlierPolls::default(),
        }
    }

    /// Use only two distinct polls on this worker. An intervening poll may
    /// have delivered the other input, so its duration is not idle time.
    pub fn poll_since(
        self,
        prior: Self,
        prior_dispatch: Instant,
        dequeued: Instant,
    ) -> Option<NativePollTiming> {
        if prior.at > prior_dispatch || dequeued > self.at || self.poll_number == u64::MAX {
            return None;
        }
        let first = self
            .first_process
            .filter(|&entry| self.poll_start <= entry && entry <= dequeued);
        let intervening_polls = self
            .poll_number
            .checked_sub(prior.poll_number)?
            .checked_sub(1)?;
        let before_final_poll = self.poll_start.checked_duration_since(prior_dispatch)?;
        let intervening_time = if intervening_polls == 0 {
            Some(Duration::ZERO)
        } else if self.prior_poll_ns == u64::MAX {
            None
        } else {
            self.prior_poll_ns
                .checked_sub(prior.prior_poll_ns)
                .map(Duration::from_nanos)
                .and_then(|total| {
                    total.checked_sub(prior.at.checked_duration_since(prior.poll_start)?)
                })
                .filter(|&time| time <= before_final_poll)
        };
        let until_first_process = first.map(|entry| entry.duration_since(self.poll_start));
        Some(NativePollTiming {
            poll_request_ms: self.poll_request_ms,
            intervening_polls,
            intervening_time,
            intervening_work: self.earlier.checked(intervening_polls, intervening_time),
            before_final_poll,
            previous_publication: self
                .previous_publication
                .filter(|_| intervening_polls == 0)
                .and_then(|p| p.timing(prior_dispatch, self.poll_start)),
            until_dequeue: dequeued.checked_duration_since(self.poll_start)?,
            until_first_process,
            phases: first.and(self.phases),
            first_process_cpu: self
                .first_process_cpu
                .filter(|&cpu| until_first_process.is_some_and(|wall| cpu <= wall)),
            input_after_first: self
                .input_process
                .filter(|&entry| entry <= dequeued)
                .and_then(|entry| entry.checked_duration_since(first?)),
        })
    }

    /// Thread CPU between the shared first callback and this input's first
    /// callback. Both existing CPU samples precede their wall clock sample.
    /// Reject inconsistent deltas instead of clamping or inferring a zero.
    #[cfg(feature = "linux-pipewire-verify")]
    #[doc(hidden)]
    pub fn input_after_first_cpu(self) -> Option<Duration> {
        let first = self.first_process?;
        let input = self.input_process?;
        let wall = input.checked_duration_since(first)?;
        let before = self.first_process_cpu?;
        if input > self.at || before > first.checked_duration_since(self.poll_start)? {
            return None;
        }
        self.input_process_cpu?
            .checked_sub(before)
            .filter(|cpu| *cpu <= wall)
    }

    /// Raw difference and clock read spans for the private verifier. The
    /// CPU readings precede both callback timestamps. Do not treat the raw
    /// delta as CPU within that wall interval, even if it fits numerically.
    #[cfg(feature = "linux-pipewire-verify")]
    #[doc(hidden)]
    pub fn callback_cpu_window(self) -> Option<[Duration; 3]> {
        let first = self.first_process?;
        let input = self.input_process?;
        let elapsed = input.checked_duration_since(first)?;
        if elapsed.is_zero()
            || input > self.at
            || self.input_cpu_span? > elapsed
            || self.first_cpu_span? > first.checked_duration_since(self.poll_start)?
        {
            return None;
        }
        Some([
            self.input_process_cpu?
                .checked_sub(self.first_process_cpu?)?,
            self.first_cpu_span?,
            self.input_cpu_span?,
        ])
    }

    /// Observe the other stream's first callback only if it finished before
    /// this stream began reading its CPU clock on the same loop iteration.
    #[cfg(feature = "linux-pipewire-verify")]
    #[doc(hidden)]
    pub fn preceding_callback(self) -> Option<(super::FirstCallback, Duration, Duration)> {
        let elapsed = self
            .input_process?
            .checked_duration_since(self.first_process?)?;
        if elapsed.is_zero() {
            return None;
        }
        let work = self.first_work?;
        let clock = self.input_cpu_span?;
        let gap = elapsed
            .checked_sub(clock)?
            .checked_sub(Duration::from_nanos(work.elapsed_ns))?;
        Some((work, gap, clock))
    }

    /// Elapsed time around the scheduler read and, on verification builds,
    /// CPU consumed by this worker over an enclosing interval. The latter
    /// includes clock overhead and may exceed elapsed time. Missing CPU
    /// readings never imply that the worker was off CPU for the entire read.
    pub fn scheduler_read(&self) -> Option<(Duration, Option<Duration>)> {
        let elapsed = self.at.checked_duration_since(self.sample_start)?;
        #[cfg(feature = "linux-pipewire-verify")]
        let limit = self.sample_cpu_limit;
        #[cfg(not(feature = "linux-pipewire-verify"))]
        let limit = None;
        Some((elapsed, limit))
    }

    /// Offset of the post-poll scheduler reading within this packet's
    /// return-to-dispatch interval. No extrapolation across clock inversions.
    pub fn sampled_after_return(&self, returned: Instant, dispatch: Instant) -> Option<Duration> {
        dispatch.checked_duration_since(self.at)?;
        self.at.checked_duration_since(returned)
    }

    /// Split buffer return to scheduler observation into the rest of the
    /// native iteration, stream checks and CPU clock bookkeeping, and the
    /// schedstat read. These are elapsed intervals, not CPU attribution.
    pub fn return_phases(&self, returned: Instant, dispatch: Instant) -> Option<[Duration; 3]> {
        returned.checked_duration_since(self.poll_start)?;
        dispatch.checked_duration_since(self.at)?;
        Some([
            self.iteration_end.checked_duration_since(returned)?,
            self.sample_start
                .checked_duration_since(self.iteration_end)?,
            self.at.checked_duration_since(self.sample_start)?,
        ])
    }

    /// Thread CPU and elapsed time bounds between two pre-schedstat clock reads.
    /// Use only distinct polls of the same worker. Scheduler counters can lag
    /// and have different endpoints, so do not subtract their wait time here.
    pub fn worker_cpu_since(self, prior: Self) -> Option<(Duration, [Duration; 2])> {
        if self.poll_number <= prior.poll_number
            || self.poll_number == u64::MAX
            || prior.iteration_end > prior.sample_start
            || prior.sample_start > prior.at
            || prior.at > self.poll_start
            || self.poll_start > self.iteration_end
            || self.iteration_end > self.sample_start
            || self.sample_start > self.at
        {
            return None;
        }
        let cpu = self.poll_end_cpu?.checked_sub(prior.poll_end_cpu?)?;
        let lower = self.iteration_end.duration_since(prior.sample_start);
        let upper = self.sample_start.duration_since(prior.iteration_end);
        (!upper.is_zero() && cpu <= upper).then_some((cpu, [lower, upper]))
    }

    /// Compare successive packets from one endpoint on the same worker.
    /// Two packets returned by the same poll have no distinct observations.
    pub fn since(self, prior: Self) -> Option<DispatchTiming> {
        DispatchTiming::between((prior.at, prior.counters), (self.at, self.counters))
    }
}

#[test]
fn worker_cpu_uses_both_clock_brackets_and_keeps_zero_distinct() {
    let base = Instant::now();
    let ns = Duration::from_nanos;
    let reading = |index, start, end, cpu| DispatchSample {
        poll_number: index,
        poll_start: base + ns(start),
        iteration_end: base + ns(start + 1),
        sample_start: base + ns(end),
        poll_end_cpu: Some(ns(cpu)),
        ..DispatchSample::mock(base + ns(end + 1), [0; 3])
    };
    let prior = reading(1, 2, 7, 20);
    for delta in [0, 5, 14, 18, 21] {
        let next = reading(4, 20, 24, 20 + delta);
        assert_eq!(
            next.worker_cpu_since(prior),
            Some((ns(delta), [ns(14), ns(21)]))
        );
    }
    let mut next = reading(2, 20, 24, 30);
    for invalid in [
        reading(1, 20, 24, 30),
        reading(u64::MAX, 20, 24, 30),
        reading(2, 6, 24, 30),
        reading(2, 20, 20, 30),
        reading(2, 20, 24, 19),
        reading(2, 20, 24, 42),
    ] {
        assert_eq!(invalid.worker_cpu_since(prior), None);
    }
    next.poll_end_cpu = None;
    assert_eq!(next.worker_cpu_since(prior), None);
}

#[test]
fn scheduler_read_keeps_enclosing_cpu_separate_from_wall_time() {
    let t = Instant::now();
    let mut sample = DispatchSample::mock(t + Duration::from_nanos(30), [0; 3]);
    sample.sample_start = t;
    let elapsed = Duration::from_nanos(30);
    assert_eq!(sample.scheduler_read(), Some((elapsed, None)));
    #[cfg(feature = "linux-pipewire-verify")]
    for ns in [0, 8, 30, 42] {
        sample.sample_cpu_limit = Some(Duration::from_nanos(ns));
        assert_eq!(
            sample.scheduler_read(),
            Some((elapsed, sample.sample_cpu_limit))
        );
    }
    sample.sample_start = sample.at + Duration::from_nanos(1);
    assert_eq!(sample.scheduler_read(), None);
}

#[test]
fn return_phases_partition_one_poll_and_reject_inverted_clocks() {
    let base = Instant::now();
    let at = |n| base + Duration::from_nanos(n);
    let sample = DispatchSample {
        poll_start: at(1),
        iteration_end: at(6),
        sample_start: at(8),
        ..DispatchSample::mock(at(9), [0; 3])
    };
    for (returned, expected) in [(2, [4, 2, 1]), (5, [1, 2, 1]), (6, [0, 2, 1])] {
        let phases = sample.return_phases(at(returned), at(9)).unwrap();
        assert_eq!(phases, expected.map(Duration::from_nanos));
        assert_eq!(
            Some(phases.into_iter().sum()),
            sample.sampled_after_return(at(returned), at(9))
        );
    }
    for (returned, dispatch) in [(0, 9), (7, 9), (2, 8)] {
        assert_eq!(sample.return_phases(at(returned), at(dispatch)), None);
    }
    for start in [5, 10] {
        let inverted = DispatchSample {
            sample_start: at(start),
            ..sample
        };
        assert_eq!(inverted.return_phases(at(2), at(9)), None);
    }
}

#[test]
fn post_poll_sample_must_lie_between_buffer_return_and_dispatch() {
    let returned = Instant::now();
    let at = returned + Duration::from_millis(3);
    let end = at + Duration::from_millis(2);
    let sample = DispatchSample::mock(at, [1, 2, 3]);
    assert_eq!(
        sample.sampled_after_return(returned, end),
        Some(at - returned)
    );
    assert_eq!(sample.sampled_after_return(at, at), Some(Duration::ZERO));
    assert_eq!(sample.sampled_after_return(end, end), None);
    assert_eq!(sample.sampled_after_return(returned, returned), None);
}

#[test]
fn scheduler_deltas_distinguish_missing_batches_resets_and_measured_zero() {
    let at = Instant::now();
    let prior = DispatchSample::mock(at, [10, 20, 30]);
    let sample = |counters| DispatchSample::mock(at + Duration::from_millis(20), counters);
    let next = sample([50, 20, 31]);
    assert_eq!(
        next.since(prior),
        Some(DispatchTiming {
            elapsed: Duration::from_millis(20),
            runtime_ns: 40,
            runnable_wait_ns: 0,
            timeslices: 1,
        })
    );
    assert_eq!(prior.since(prior), None);
    assert_eq!(prior.since(next), None);
    for reset in [[9, 20, 30], [10, 19, 30], [10, 20, 29]] {
        assert_eq!(sample(reset).since(prior), None);
    }
}

#[test]
fn scheduler_observations_survive_a_delayed_queue_drain() {
    let mut dest = Batch::new();
    let mut source = Batch::new();
    let start = Instant::now();
    for i in 0..3 {
        source.append(i, &[0; 8]).unwrap();
        if i > 0 {
            source.mark_scheduler(DispatchSample::mock(
                start + Duration::from_millis(i),
                [10 * i, 2 * i, i],
            ));
        }
        source
            .transfer(
                &mut dest,
                Endpoint::System,
                start + Duration::from_millis(i),
            )
            .unwrap();
    }
    let mut samples = Vec::new();
    dest.drain(Endpoint::System, &mut |packet| {
        samples.push(packet.scheduler)
    });
    assert!(samples[0].is_none());
    let delta = samples[2].unwrap().since(samples[1].unwrap()).unwrap();
    assert_eq!(delta.runnable_wait_ns, 2);
    assert_eq!(delta.timeslices, 1);
}

/// Consecutive native polls with no usable PCM on either stream since the
/// last nonempty batch. Only collected with scheduler tracing enabled.
#[derive(Clone, Copy, Debug, Default)]
pub struct EmptyPolls {
    pub count: u64,
    /// From the nonempty poll to the latest empty poll, when available.
    pub scheduler: Option<DispatchTiming>,
    /// Kept compact because every consumer pass copies this snapshot.
    pub outcomes: EmptyOutcomes,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct EmptyOutcomes {
    callbacks: u16,
    timeouts: u16,
    interrupted: u16,
}

impl EmptyOutcomes {
    fn record(&mut self, callback: bool, dispatched: i32) {
        let target = match (callback, dispatched) {
            (true, _) => &mut self.callbacks,
            (_, 0) => &mut self.timeouts,
            (_, ..0) => &mut self.interrupted,
            _ => return,
        };
        *target = target.saturating_add(1);
    }
}

impl EmptyPolls {
    /// Callback, timeout, EINTR and remaining ready descriptor counts.
    /// Never infer a residual category after an outcome counter saturates.
    pub fn counts(self) -> Option<[u64; 4]> {
        let EmptyOutcomes {
            callbacks,
            timeouts,
            interrupted,
        } = self.outcomes;
        let counts = [callbacks, timeouts, interrupted];
        if counts.contains(&u16::MAX) {
            return None;
        }
        let [a, b, c] = counts.map(u64::from);
        Some([a, b, c, self.count.checked_sub(a + b + c)?])
    }
}

type Interval = (Instant, Instant);
type Readings = [Option<(Instant, DispatchTiming)>; 2];

// Workers publish the latest three intervals together (worker peak, video
// peak and busiest window). The capture thread never waits on the writer.
#[derive(Clone, Default)]
pub struct DispatchWatch(Arc<Mutex<[Option<Interval>; 3]>>);

impl DispatchWatch {
    /// Called after a completed frame. A busy reader can be retried on the
    /// next frame. A stale request can never match different final bounds.
    pub fn publish(&self, intervals: [Option<Interval>; 3]) {
        if let Ok(mut current) = self.0.try_lock() {
            *current = intervals;
        }
    }
}

#[derive(Default)]
struct SavedWindows {
    watch: DispatchWatch,
    completed: [Option<(Interval, Readings)>; 3],
}

/// One complete iteration in an observed sequence of polls.
/// All offsets are relative. The post-poll sample includes the schedstat read.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct IntermediatePoll {
    /// From the preceding packet dispatch or post-poll sample.
    pub before: Duration,
    pub start_to_sample: Duration,
    /// Result of this iteration. A callback takes precedence over a zero return.
    pub dispatched: i32,
    pub poll_request_ms: u32,
    /// SPA split ending at first callback or at the sample for a quiet poll.
    pub phases: Option<NativePollPhases>,
    /// First process callback on either stream, including empty callbacks.
    pub until_first_process: Option<Duration>,
    /// Counters span consecutive post-poll samples, not just the poll itself.
    pub scheduler: DispatchTiming,
}

/// Outcomes since the capture worker first observed the trace request.
/// These counts include empty iterations even without scheduler access.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct PollActivity {
    pub data: u64,
    pub timeout: u64,
    pub interrupted: u64,
    pub other: u64,
}

impl PollActivity {
    fn record(&mut self, data: bool, dispatched: i32) {
        match dispatched {
            _ if data => self.data += 1,
            0 => self.timeout += 1,
            ..0 => self.interrupted += 1,
            _ => self.other += 1,
        }
    }
}

/// Bounded, opt-in history of the capture thread's post-poll counters.
/// A missing or backwards sample ends the comparable run.
pub struct DispatchHistory {
    activity: PollActivity,
    recent: VecDeque<DispatchSample>,
    limit: usize,
    saved: Option<Box<SavedWindows>>,
    #[cfg(feature = "linux-pipewire-verify")]
    probe_notifications: bool,
}

impl DispatchHistory {
    const LIMIT: usize = 512;
    const PROBE_LIMIT: usize = 4096;

    fn new() -> Self {
        Self::with_limit(Self::LIMIT)
    }

    fn with_limit(limit: usize) -> Self {
        Self {
            activity: PollActivity::default(),
            recent: VecDeque::with_capacity(limit),
            limit,
            saved: None,
            #[cfg(feature = "linux-pipewire-verify")]
            probe_notifications: false,
        }
    }

    /// Native iteration outcomes, independent of sample ring eviction.
    pub fn activity(&self) -> PollActivity {
        self.activity
    }

    /// Scheduler changes between the first and last sample of a complete
    /// trace. Never divide a truncated delta by the full iteration count.
    pub fn scheduler_total(&self) -> Option<DispatchTiming> {
        let a = self.activity;
        if self.recent.len() as u64 != a.data + a.timeout + a.interrupted + a.other {
            return None;
        }
        self.recent.back()?.since(*self.recent.front()?)
    }

    fn watch(&mut self, watch: DispatchWatch) {
        self.saved = Some(Box::new(SavedWindows {
            watch,
            completed: [None; 3],
        }));
    }

    fn record(&mut self, sample: Option<DispatchSample>) {
        let Some(next) = sample else {
            self.recent.clear();
            return;
        };
        if self
            .recent
            .back()
            .is_some_and(|prev| next.since(*prev).is_none())
        {
            self.recent.clear();
        }
        if self.recent.len() == self.limit {
            self.recent.pop_front();
        }
        self.recent.push_back(next);
        let Some(saved) = &mut self.saved else { return };
        let Ok(requests) = saved.watch.0.try_lock().map(|current| *current) else {
            return;
        };
        for (slot, request) in saved.completed.iter_mut().zip(requests) {
            let Some(bounds @ (start, end)) = request else {
                continue;
            };
            // Once an enclosing end exists, subsequent samples cannot
            // improve either pair. Store deltas, never a second sample ring.
            if next.at >= end && slot.as_ref().is_none_or(|(old, _)| *old != bounds) {
                *slot = Some((bounds, Self::measure(&self.recent, start, end)));
            }
        }
    }

    fn sample_index(&self, sample: DispatchSample) -> Option<usize> {
        let number = sample
            .poll_number
            .checked_sub(self.recent.front()?.poll_number)?;
        let index = usize::try_from(number).ok()?;
        let observed = self.recent.get(index)?;
        // History is shared across inputs. input_process is endpoint-specific.
        (observed.poll_number == sample.poll_number
            && observed.at == sample.at
            && observed.poll_start == sample.poll_start
            && observed.counters == sample.counters)
            .then_some(index)
    }

    fn offset(&self, key: DispatchKey) -> Option<usize> {
        let n = key
            .poll_number
            .checked_sub(self.recent.front()?.poll_number)?;
        let i = usize::try_from(n).ok()?;
        (self.recent.get(i)?.history_key() == key).then_some(i)
    }

    /// First clock sample after releasing the queue for this transfer.
    /// Strictly before a mixer read proves publication by then. A later
    /// sample can also reflect preemption immediately after unlocking.
    pub fn unlocked_by(
        &self,
        key: DispatchKey,
        dispatch: Instant,
        endpoint: Endpoint,
    ) -> Option<Instant> {
        let next = self.recent.get(self.offset(key)? + 1)?;
        if key.at > dispatch
            || key.poll_number.checked_add(1)? != next.poll_number
            || next.poll_start > next.at
        {
            return None;
        }
        let publication = next.previous_publication?;
        let timing = publication.timing(dispatch, next.poll_start)?;
        let route = usize::from(endpoint == Endpoint::Microphone);
        (timing.transfers[route].incoming_packets > 0).then_some(publication.unlocked)
    }

    /// Reconstruct only complete runs in the original worker, after shutdown.
    /// The first dispatch is the packet's queue timestamp. Later samples
    /// start before the queue lock and must not be labeled as transfer time.
    pub fn between_polls(
        &self,
        [prior, current]: [DispatchKey; 2],
        dispatch: Instant,
        endpoint: Endpoint,
    ) -> Option<BetweenPolls> {
        let (first, last) = (self.offset(prior)?, self.offset(current)?);
        if first >= last || current.poll_number == u64::MAX || prior.at > dispatch {
            return None;
        }
        let route = usize::from(endpoint == Endpoint::Microphone);
        let mut result = BetweenPolls::default();
        for i in first..last {
            let row = &self.recent[i];
            let next = &self.recent[i + 1];
            if row.poll_number.checked_add(1)? != next.poll_number || next.poll_start > next.at {
                return None;
            }
            let start = if i == first { dispatch } else { row.at };
            if let Some(publication) = next.previous_publication {
                let timing = publication.timing(start, next.poll_start)?;
                let local = timing.transfers[route].incoming_packets != 0;
                if i == first {
                    if !local {
                        return None;
                    }
                    result.transfer_and_unlock = timing.transfer_and_unlock;
                } else {
                    if local || timing.transfers[1 - route].incoming_packets == 0 {
                        return None;
                    }
                    result.peer_publications += 1;
                    result.peer_through_unlock += timing.transfer_and_unlock;
                }
                if let Some(duration) = timing.notify {
                    result.notifications += 1;
                    result.notify += duration;
                }
                result.resume += timing.return_to_poll;
            } else if i == first {
                return None;
            } else {
                result.empty_resume += next.poll_start.checked_duration_since(start)?;
            }
        }
        Some(result)
    }

    /// Find the complete native iteration strictly enclosing a mixer read.
    /// The label describes the outcome of the iteration, not the worker's
    /// state at the instant of the read. Exclude post-iteration bookkeeping.
    pub fn intervening_iteration(
        &self,
        keys: [DispatchKey; 2],
        dispatch: Instant,
        endpoint: Endpoint,
        read: Instant,
        dequeue: Instant,
    ) -> Option<(&'static str, [Instant; 2])> {
        let first = self.offset(keys[0])?;
        let last = self.offset(keys[1])?;
        let final_poll = self.recent[last].poll_start;
        if !(dispatch < read && read < final_poll && final_poll <= dequeue && dequeue <= keys[1].at)
        {
            return None;
        }
        // Check *both* endpoints and every publication, including those
        // after the read. A missing local transfer would change the pair.
        self.between_polls(keys, dispatch, endpoint)?;
        for i in first + 1..last {
            let row = &self.recent[i];
            if row.poll_start < read && read < row.iteration_end {
                if row.iteration_end > row.at
                    || row
                        .first_process
                        .is_some_and(|t| t < row.poll_start || t > row.iteration_end)
                {
                    return None;
                }
                let kind = if self.recent[i + 1].previous_publication.is_some() {
                    row.first_process?;
                    "peer_pcm"
                } else if row.first_process.is_some() {
                    "empty_callback"
                } else if row.dispatched == 0 {
                    "timeout"
                } else if row.dispatched < 0 {
                    "interrupted"
                } else {
                    "other"
                };
                return Some((kind, [row.poll_start, row.iteration_end]));
            }
        }
        None
    }

    /// Resolve a packet's publication from the immediately following poll
    /// after shutdown. That poll need not have delivered PCM on either input.
    pub fn publication_after(
        &self,
        sample: DispatchSample,
        dispatch: Instant,
    ) -> Option<PublicationTiming> {
        let next = self.recent.get(self.sample_index(sample)? + 1)?;
        if sample.at > dispatch
            || next.poll_number == u64::MAX
            || next.poll_number != sample.poll_number.checked_add(1)?
            || next.poll_start > next.at
        {
            return None;
        }
        next.previous_publication?.timing(dispatch, next.poll_start)
    }

    /// Resolve intermediate polls after shutdown only. Require both original
    /// samples and the whole ordered interval in the bounded history. Never
    /// substitute a partial suffix when older records have been evicted.
    pub fn intermediate_polls(
        &self,
        prior: DispatchSample,
        prior_dispatch: Instant,
        current: DispatchSample,
    ) -> Option<Vec<IntermediatePoll>> {
        if prior.at > prior_dispatch || current.poll_number == u64::MAX {
            return None;
        }
        let left = self.sample_index(prior)?;
        let right = self.sample_index(current)?;
        let last = right.checked_sub(1)?;
        let result = self.polls_after(left, last, prior_dispatch)?;
        let previous = self.recent[last];
        let start = if last == left {
            prior_dispatch
        } else {
            previous.at
        };
        (start <= current.poll_start
            && current.poll_start <= current.at
            && current.poll_number == previous.poll_number.checked_add(1)?)
        .then_some(result)
    }

    /// Recover every interval between the two inside scheduler samples.
    /// Saved counters can outlive the ring. In that case omit the breakdown
    /// rather than reporting the phases of a shorter, more recent window.
    pub fn window_polls(&self, start: Instant, end: Instant) -> Option<Vec<IntermediatePoll>> {
        let (at, timing) = self.windows(start, end)[0]?;
        let left = self.recent.iter().position(|row| row.at == at)?;
        let until = at.checked_add(timing.elapsed)?;
        let right = self.recent.iter().position(|row| row.at == until)?;
        if self.recent[right].since(self.recent[left])? != timing {
            return None;
        }
        self.polls_after(left, right, at)
    }

    fn polls_after(
        &self,
        left: usize,
        last: usize,
        mut start: Instant,
    ) -> Option<Vec<IntermediatePoll>> {
        let count = last.checked_sub(left)?;
        let mut result = Vec::with_capacity(count);
        let mut previous = self.recent[left];
        for &row in self.recent.range(left + 1..last + 1) {
            if row.poll_number == u64::MAX
                || row.poll_number != previous.poll_number.checked_add(1)?
            {
                return None;
            }
            let until_first_process = match row.first_process {
                Some(entry) if entry <= row.at => {
                    Some(entry.checked_duration_since(row.poll_start)?)
                }
                Some(_) => return None,
                None => None,
            };
            result.push(IntermediatePoll {
                before: row.poll_start.checked_duration_since(start)?,
                start_to_sample: row.at.checked_duration_since(row.poll_start)?,
                dispatched: row.dispatched,
                poll_request_ms: row.poll_request_ms,
                phases: row.phases,
                until_first_process,
                scheduler: row.since(previous)?,
            });
            previous = row;
            start = row.at;
        }
        Some(result)
    }

    /// Widest fully interior pair and narrowest enclosing pair, in that
    /// order. Never extrapolate over a missing endpoint or a truncated start.
    pub fn windows(&self, start: Instant, end: Instant) -> Readings {
        if let Some(saved) = &self.saved {
            for &(bounds, readings) in saved.completed.iter().flatten() {
                if bounds == (start, end) {
                    return readings;
                }
            }
        }
        Self::measure(&self.recent, start, end)
    }

    fn measure(recent: &VecDeque<DispatchSample>, start: Instant, end: Instant) -> Readings {
        if end <= start {
            return [None; 2];
        }
        let before = |at| recent.iter().rev().find(|s| s.at <= at);
        let after = |at| recent.iter().find(|s| s.at >= at);
        let pair = |left: Option<&DispatchSample>, right: Option<&DispatchSample>| {
            let first = *left?;
            Some((first.at, right?.since(first)?))
        };
        [
            pair(after(start), before(end)),
            pair(before(start), after(end)),
        ]
    }
}

/// Relative wall times at the first rejected transfer, before teardown.
/// An exchange that leaves this endpoint queued does not advance its clocks.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct DispatchOverflowTiming {
    pub overflow: DispatchOverflow,
    pub oldest: Duration,
    pub newest: Duration,
    /// Last queue exchange, including empty polls.
    pub since_poll: Option<Duration>,
    /// Last exchange including this queue that returned packets from either input.
    pub since_take: Option<Duration>,
}

impl std::fmt::Display for DispatchOverflowTiming {
    fn fmt(&self, out: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let endpoint = match self.overflow.endpoint {
            Endpoint::System => "system",
            Endpoint::Microphone => "microphone",
        };
        write!(
            out,
            "Audio dispatch timing: {endpoint}, oldest {} ns, newest {} ns",
            self.oldest.as_nanos(),
            self.newest.as_nanos()
        )?;
        for (label, value) in [("poll", self.since_poll), ("take", self.since_take)] {
            write!(out, ", last {label} ")?;
            match value {
                Some(age) => write!(out, "{} ns", age.as_nanos())?,
                None => write!(out, "unavailable")?,
            }
        }
        Ok(())
    }
}

#[derive(Default)]
struct Consumer {
    poll: Option<Instant>,
    take: Option<Instant>,
}

impl Consumer {
    fn overflow(
        &self,
        overflow: DispatchOverflow,
        batch: &Batch,
        now: Instant,
    ) -> Option<DispatchOverflowTiming> {
        let (first, last) = batch.dispatch_range()?;
        Some(DispatchOverflowTiming {
            overflow,
            oldest: now.checked_duration_since(first)?,
            newest: now.checked_duration_since(last)?,
            since_poll: self.poll.and_then(|t| now.checked_duration_since(t)),
            since_take: self.take.and_then(|t| now.checked_duration_since(t)),
        })
    }
}

/// The first nonempty transfer while the consumer had released the mutex.
/// A later batch can add more packets before the consumer resumes.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum FirstBatch {
    System,
    Microphone,
    Both,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum WaitOutcome {
    #[default]
    Untraced,
    /// Packets were already ready or the playout deadline had passed.
    Skipped,
    /// No data was available when the consumer regained the mutex.
    Empty,
    Published {
        first: FirstBatch,
        /// System and microphone packet counts before any later appends.
        first_packets: [u16; 2],
        /// From the start of the wait to the first transfer under the mutex.
        before: Duration,
        transfer: Duration,
        /// Includes unlocking, notification, scheduling and lock reacquisition.
        resume: Duration,
    },
}

#[derive(Default)]
enum WaitTrace {
    #[default]
    Disabled,
    Idle,
    Waiting,
    Published {
        first: FirstBatch,
        first_packets: [u16; 2],
        dispatch: Instant,
        published: Instant,
    },
}

impl WaitTrace {
    fn begin(&mut self, budget: Duration) {
        if matches!(self, Self::Idle) && !budget.is_zero() {
            *self = Self::Waiting;
        }
    }

    fn publish(&mut self, pair: &Pair, dispatch: Instant) {
        if !matches!(self, Self::Waiting) {
            return;
        }
        let first_packets = pair.each_ref().map(Batch::packet_count);
        let first = match first_packets {
            [0, 0] => return,
            [_, 0] => FirstBatch::System,
            [0, _] => FirstBatch::Microphone,
            _ => FirstBatch::Both,
        };
        *self = Self::Published {
            first,
            first_packets,
            dispatch,
            published: Instant::now(),
        };
    }

    fn finish(&mut self, locked: Instant, ready: Instant) -> WaitOutcome {
        let result = match *self {
            Self::Disabled => return WaitOutcome::Untraced,
            Self::Idle => return WaitOutcome::Skipped,
            Self::Waiting => WaitOutcome::Empty,
            Self::Published {
                first,
                first_packets,
                dispatch,
                published,
            } => WaitOutcome::Published {
                first,
                first_packets,
                before: dispatch.duration_since(locked),
                transfer: published.duration_since(dispatch),
                resume: ready.duration_since(published),
            },
        };
        *self = Self::Idle;
        result
    }
}

struct Queue {
    // The sole consumer arms this under the same mutex as its wait predicate.
    // A timeout disarms it before releasing the mutex, as does the first batch.
    wake_consumer: bool,
    wait_trace: WaitTrace,
    consumer: [Consumer; 2],
    overflow: Option<DispatchOverflowTiming>,
    history: Option<DispatchHistory>,
    last_data: Option<DispatchSample>,
    empty: EmptyPolls,
    pair: Pair,
}

impl Queue {
    fn reset(&mut self) {
        for batch in &mut self.pair {
            batch.clear();
        }
        self.wake_consumer = false;
        self.wait_trace = WaitTrace::Disabled;
        self.consumer = Default::default();
        self.overflow = None;
        self.history = None;
        self.last_data = None;
        self.empty = EmptyPolls::default();
    }

    fn begin_wait(&mut self, budget: Duration) {
        self.wake_consumer = !budget.is_zero();
        self.wait_trace.begin(budget);
    }

    fn finish_wait(&mut self, locked: Instant, ready: Instant) -> WaitOutcome {
        self.wake_consumer = false;
        self.wait_trace.finish(locked, ready)
    }

    fn exchange(&mut self, local: &mut Pair, ready: Instant) {
        let took = self.pair.iter().any(|batch| !batch.is_empty());
        for consumer in &mut self.consumer {
            consumer.poll = Some(ready);
            if took {
                consumer.take = Some(ready);
            }
        }
        std::mem::swap(&mut self.pair, local);
    }

    fn exchange_one(&mut self, local: &mut Pair, ready: Instant, index: usize) {
        debug_assert!(!self.pair[index].is_empty());
        self.consumer[index].poll = Some(ready);
        self.consumer[index].take = Some(ready);
        std::mem::swap(&mut self.pair[index], &mut local[index]);
    }

    fn empty_poll(&mut self, sample: Option<DispatchSample>, callback: bool, dispatched: i32) {
        self.empty.outcomes.record(callback, dispatched);
        self.empty.count = self.empty.count.saturating_add(1);
        self.empty.scheduler = sample.and_then(|end| end.since(self.last_data?));
    }

    // Read the counts under the same lock as publish, before either batch
    // moves. Discarded preview packets must leave no publication evidence.
    fn transfers(&self, incoming: &[&mut Batch; 2]) -> [BatchTransfer; 2] {
        std::array::from_fn(|i| BatchTransfer::snapshot(&self.pair[i], incoming[i]))
    }

    fn publish(
        &mut self,
        batches: [&mut Batch; 2],
        sample: Option<DispatchSample>,
    ) -> io::Result<bool> {
        self.last_data = sample;
        self.empty = EmptyPolls::default();
        let dispatch = Instant::now();
        for (((source, dest), endpoint), consumer) in batches
            .into_iter()
            .zip(&mut self.pair)
            .zip([Endpoint::System, Endpoint::Microphone])
            .zip(&self.consumer)
        {
            if let Err(error) = source.transfer(dest, endpoint, dispatch) {
                self.overflow = consumer.overflow(error, dest, dispatch);
                return Err(io::Error::other(error));
            }
        }
        self.wait_trace.publish(&self.pair, dispatch);
        // A discarded preview batch or a poll without PCM must not use
        // the notification reserved for the next real transfer.
        Ok(self.pair.iter().any(|batch| !batch.is_empty())
            && std::mem::take(&mut self.wake_consumer))
    }
}

// The owner closes the sole writer after publishing stop. A hangup wakes
// iterate even if it arrives before the wait starts. The callback never
// locks the queue and the descriptor dies with the loop registration.
fn attach_stop(
    main: &pipewire::main_loop::MainLoopRc,
    reader: io::PipeReader,
) -> pipewire::loop_::IoSource<'_, io::PipeReader> {
    use pipewire::spa::support::system::IoFlags;
    main.loop_()
        .add_io(reader, IoFlags::IN | IoFlags::HUP, |_| {})
}

#[cfg(feature = "linux-pipewire-verify")]
#[derive(Default)]
struct WorkerPause {
    duration: std::sync::OnceLock<Duration>,
    window: std::sync::OnceLock<[u64; 2]>,
}

#[cfg(feature = "linux-pipewire-verify")]
impl WorkerPause {
    fn request(&self, ms: u8) -> io::Result<()> {
        if !matches!(ms, 16 | 32 | 45 | 64) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "expected 16, 32, 45 or 64 ms",
            ));
        }
        self.duration
            .set(Duration::from_millis(ms.into()))
            .map_err(|_| io::Error::other("worker pause already requested"))
    }

    fn between_polls(&self) {
        if let Some(&duration) = self.duration.get() {
            self.window.get_or_init(|| {
                let start = super::GraphTime::monotonic_ns();
                thread::sleep(duration);
                [start, super::GraphTime::monotonic_ns()]
            });
        }
    }
}

#[cfg(feature = "linux-pipewire-verify")]
#[test]
fn worker_pause_is_bounded_and_consumed_only_once() {
    let pause = WorkerPause::default();
    assert!(WorkerPause::default().request(45).is_ok());
    for ms in [0, 1, 17, 44, 46, 65, 255] {
        assert_eq!(
            pause.request(ms).unwrap_err().kind(),
            io::ErrorKind::InvalidInput
        );
    }
    pause.between_polls();
    assert!(pause.window.get().is_none());
    pause.request(16).unwrap();
    assert!(pause.request(64).is_err());
    assert!(pause.window.get().is_none());
    pause.between_polls();
    let &[start, end] = pause.window.get().unwrap();
    assert!(end - start >= 16_000_000);
    pause.between_polls();
    assert_eq!(pause.window.get(), Some(&[start, end]));
    assert!(pause.request(32).is_err());
}

struct Pending {
    #[cfg(feature = "linux-pipewire-verify")]
    pause: WorkerPause,
    // Set under the queue lock. A poll snapshots this before entering PipeWire.
    reset_ns: AtomicU64,
    queue: Mutex<Queue>,
    ready: Condvar,
    stop: AtomicBool,
    trace_scheduler: AtomicBool,
    cpus_at_open: std::sync::OnceLock<u32>,
    cpus_at_stop: std::sync::OnceLock<u32>,
    dispatch_stopped_at: std::sync::OnceLock<Instant>,
    worker_timing: std::sync::OnceLock<DispatchTiming>,
    recording_timing: std::sync::OnceLock<DispatchTiming>,
}

/// The native streams may take time to close. Stop delivery and wake the
/// consumer before their destructors run, including on a polling failure.
struct EndDispatch<'a> {
    pending: &'a Pending,
    opened: Option<WorkerSample>,
    recording: Option<(u64, WorkerSample)>,
}

impl<'a> EndDispatch<'a> {
    fn new(pending: &'a Pending) -> Self {
        Self {
            pending,
            opened: worker_sample(),
            recording: None,
        }
    }

    fn publish(&self, end: WorkerSample) {
        if let Some(start) = self.opened
            && let Some(timing) = DispatchTiming::between(start, end)
        {
            let _ = self.pending.worker_timing.set(timing);
        }
        // A reset can race shutdown. Don't report an earlier take if
        // the worker did not observe the most recent reset.
        if let Some((boundary, start)) = self.recording
            && boundary == self.pending.reset_ns.load(Ordering::Acquire)
            && let Some(timing) = DispatchTiming::between(start, end)
        {
            let _ = self.pending.recording_timing.set(timing);
        }
    }
}

impl Drop for EndDispatch<'_> {
    fn drop(&mut self) {
        let pending = self.pending;
        // Mark worker exit before queue synchronization and native teardown.
        // The consumer may have requested a stop or still be draining a batch.
        let _ = pending.dispatch_stopped_at.set(Instant::now());
        pending.stop.store(true, Ordering::Release);
        // Serialize with the consumer's predicate check and entry into wait.
        drop(pending.queue.lock());
        pending.ready.notify_one();
        // Only the audio thread can sample its own final mask here. Keep
        // the count, never CPU identities. Failure must not affect shutdown.
        if let Ok(mask) = rustix::thread::sched_getaffinity(None) {
            let _ = pending.cpus_at_stop.set(mask.count());
        }
        if let Some(end) = worker_sample() {
            self.publish(end);
        }
    }
}

impl Pending {
    fn new() -> Self {
        Self {
            #[cfg(feature = "linux-pipewire-verify")]
            pause: WorkerPause::default(),
            reset_ns: AtomicU64::new(0),
            queue: Mutex::new(Queue {
                wake_consumer: false,
                wait_trace: WaitTrace::default(),
                consumer: Default::default(),
                overflow: None,
                history: None,
                pair: [Batch::new(), Batch::new()],
                last_data: None,
                empty: EmptyPolls::default(),
            }),
            ready: Condvar::new(),
            stop: AtomicBool::new(false),
            trace_scheduler: AtomicBool::new(false),
            cpus_at_open: Default::default(),
            cpus_at_stop: Default::default(),
            dispatch_stopped_at: Default::default(),
            worker_timing: Default::default(),
            recording_timing: Default::default(),
        }
    }

    fn reset_timeline(&self) {
        if let Ok(mut queue) = self.queue.lock() {
            queue.reset();
            let previous = self.reset_ns.load(Ordering::Relaxed);
            let now = super::GraphTime::monotonic_ns();
            self.reset_ns
                .store(now.max(previous.saturating_add(1)), Ordering::Release);
        }
    }

    // Match the exact native poll, even if it produced no PCM. Exclude
    // stale diagnostics and notifications along with the pending packets.
    fn queue_for_poll(
        &self,
        reset_ns: u64,
    ) -> io::Result<Option<std::sync::MutexGuard<'_, Queue>>> {
        let queue = self
            .queue
            .lock()
            .map_err(|_| io::Error::other("audio queue failed"))?;
        Ok((self.reset_ns.load(Ordering::Relaxed) == reset_ns).then_some(queue))
    }

    fn waiting(&self, queue: &Queue) -> bool {
        !self.stop.load(Ordering::Acquire) && queue.pair.iter().all(Batch::is_empty)
    }

    fn run(
        &self,
        started: mpsc::SyncSender<()>,
        pin: Option<Arc<MicrophonePin>>,
        requests: [InputRequest; 2],
        interrupt: Option<io::PipeReader>,
        timeout: Duration,
    ) -> io::Result<()> {
        let poll_request_ms = u32::try_from(timeout.as_millis())
            .expect("internal PipeWire timeouts fit in milliseconds");
        let mut streams = Streams::open(pin, requests)?;
        // Apply after PipeWire has created its helpers, before the first poll.
        if requests[0].short_slice {
            super::slice::apply()?;
        }
        let main = streams.main.clone();
        let _wake = interrupt.map(|reader| attach_stop(&main, reader));
        let mut end_dispatch = EndDispatch::new(self);
        // Sample only this thread, before acknowledging readiness. A failed
        // query leaves the field absent and must never prevent capture.
        if let Ok(mask) = rustix::thread::sched_getaffinity(None) {
            let _ = self.cpus_at_open.set(mask.count());
        }
        if started.send(()).is_err() {
            return Ok(());
        }
        let scheduler = std::cell::LazyCell::new(Reader::current);
        // In the private comparison both arms expose the same worker to
        // the external observer. Never read counters on an untraced poll.
        #[cfg(any(test, feature = "linux-pipewire-verify"))]
        let expose_reader = std::env::var_os("PIPEWIRE_REMOTE").as_deref()
            == Some("ruststudio-audio-test".as_ref())
            && std::env::var_os("RUSTSTUDIO_PRIVATE_OBSERVE_WORKER").as_deref()
                == Some("1".as_ref());
        let mut wait_hook = None;
        let mut poll_number = 0u64;
        let mut poll_ns = 0u64;
        let mut earlier = [EarlierPolls::default(); 2];
        #[cfg(any(feature = "linux-pipewire-verify", feature = "linux-wait-trace"))]
        let mut last_route = [None; 2];
        let mut publication = None;
        let mut reset_ns = 0;
        while !self.stop.load(Ordering::Acquire) {
            // No buffer lease, queue guard or callback is live here.
            #[cfg(feature = "linux-pipewire-verify")]
            self.pause.between_polls();
            let boundary = self.reset_ns.load(Ordering::Acquire);
            if boundary != reset_ns {
                // Drop any untransferred data from a poll that straddled
                // Start, including skipped-buffer metadata on a silent input.
                for input in &streams.inputs {
                    input.state.batch.borrow_mut().reset_timeline(boundary);
                }
                earlier = [EarlierPolls::default(); 2];
                #[cfg(any(feature = "linux-pipewire-verify", feature = "linux-wait-trace"))]
                {
                    last_route = [None; 2];
                }
                #[cfg(any(test, feature = "linux-pipewire-verify"))]
                if expose_reader {
                    // This reset discards preview audio at Record.
                    std::cell::LazyCell::force(&scheduler);
                }
                publication = None;
                poll_number = 0;
                poll_ns = 0;
                reset_ns = boundary;
                end_dispatch.recording = worker_sample().map(|start| (boundary, start));
            }
            let tracing = self.trace_scheduler.load(Ordering::Relaxed);
            WaitHook::begin(&mut wait_hook, &main, tracing);
            let poll_start = tracing.then(|| (Instant::now(), crate::schedstat::thread_cpu()));
            let super::PollResult {
                has_data,
                dispatched,
                iteration_end,
            } = streams.poll(tracing, timeout)?;
            // Consume this even on empty polls and failed scheduler reads.
            // Only the immediately preceding publication can match this poll.
            let previous_publication = publication.take();
            if !has_data && !tracing {
                continue;
            }
            // The native callbacks have returned all PipeWire leases.
            let [system, mic] = &streams.inputs;
            // No procfs access in a PipeWire callback, under the queue lock,
            // or during ordinary capture. One read covers both endpoints.
            let mut callback = false;
            let sample = if let (Some((poll_start, cpu_start)), Some(iteration_end)) =
                (poll_start, iteration_end)
            {
                // An iteration may return PCM on only one input. Exclude both
                // packet-bearing endpoints of each input's interval.
                let poll_end_cpu = cpu_start.and_then(|_| crate::schedstat::thread_cpu());
                let cpu = cpu_start.and_then(|start| poll_end_cpu?.checked_sub(start));
                // Count empty iterations and failed schedstat reads as well.
                poll_number = poll_number.saturating_add(1);
                let sample_start = Instant::now();
                let counters = scheduler.as_ref().and_then(Reader::sample);
                let at = Instant::now();
                // Reuse the existing pre-read CPU clock. Keep the added clock
                // outside the elapsed interval and out of ordinary builds.
                #[cfg(feature = "linux-pipewire-verify")]
                let sample_cpu_limit = if has_data && counters.is_some() {
                    poll_end_cpu
                        .and_then(|start| crate::schedstat::thread_cpu()?.checked_sub(start))
                } else {
                    None
                };
                let prior_poll_ns = poll_ns;
                let wall_ns = u64::try_from((at - poll_start).as_nanos()).unwrap_or(u64::MAX);
                poll_ns = poll_ns.saturating_add(wall_ns);
                let first = streams
                    .inputs
                    .iter()
                    .filter_map(|input| input.state.trace.first.get())
                    .min_by_key(|entry| entry.at);
                // Keep the callback even without a successful schedstat read.
                callback = first.is_some();
                let delay = first.map(|entry| {
                    entry
                        .at
                        .checked_duration_since(poll_start)
                        .unwrap_or(Duration::MAX)
                });
                let (end, end_cpu) = first.map_or((at, None), |entry| (entry.at, entry.cpu));
                let phases = wait_hook
                    .as_ref()
                    .and_then(|hook| hook.phases(poll_start, cpu_start, end, end_cpu));
                #[cfg(feature = "linux-pipewire-verify")]
                let first_cpu_span = first.and_then(|e| e.at.checked_duration_since(e.before_cpu));
                #[cfg(any(feature = "linux-pipewire-verify", feature = "linux-wait-trace"))]
                if callback {
                    // Timeouts do not consume route indices. A peer-only
                    // callback does, but cannot move the local entry.
                    for ((input, totals), prior) in
                        streams.inputs.iter().zip(&mut earlier).zip(&mut last_route)
                    {
                        if input.state.batch.borrow().is_empty() {
                            if let Some(entry) = input.state.trace.first.get() {
                                *prior = Some((totals.with_callback, entry.at));
                            }
                        } else {
                            totals.finish_route(prior.take(), poll_start);
                        }
                    }
                }
                for (input, totals) in streams.inputs.iter().zip(&mut earlier) {
                    if input.state.batch.borrow().is_empty() {
                        // With no local PCM, any data obtained in this
                        // iteration necessarily belongs to the other input.
                        let event = delay.map(|time| {
                            (time, input.state.trace.skips.get().with_peer_pcm(has_data))
                        });
                        #[cfg(feature = "linux-pipewire-verify")]
                        if event.is_some() {
                            totals.note_callback_clock(first_cpu_span, phases);
                        }
                        totals.add(event, dispatched, cpu, wall_ns, phases);
                    }
                }
                counters.map(|counters| DispatchSample {
                    poll_request_ms,
                    dispatched,
                    poll_start,
                    iteration_end,
                    poll_end_cpu,
                    sample_start,
                    #[cfg(feature = "linux-pipewire-verify")]
                    sample_cpu_limit,
                    input_process: None,
                    #[cfg(feature = "linux-pipewire-verify")]
                    input_process_cpu: None,
                    #[cfg(feature = "linux-pipewire-verify")]
                    first_cpu_span,
                    #[cfg(feature = "linux-pipewire-verify")]
                    input_cpu_span: None,
                    #[cfg(feature = "linux-pipewire-verify")]
                    first_work: first.and_then(|e| e.work),
                    phases,
                    first_process: first.map(|entry| entry.at),
                    first_process_cpu: first.and_then(|entry| entry.cpu?.checked_sub(cpu_start?)),
                    poll_number,
                    prior_poll_ns,
                    previous_publication,
                    earlier: EarlierPolls::default(),
                    at,
                    counters,
                })
            } else {
                None
            };
            if has_data && tracing {
                for (input, totals) in streams.inputs.iter().zip(&mut earlier) {
                    let mut batch = input.state.batch.borrow_mut();
                    if !batch.is_empty() {
                        let earlier = std::mem::take(totals);
                        if let Some(sample) = sample {
                            let entry = input.state.trace.first.get();
                            batch.mark_scheduler(DispatchSample {
                                input_process: entry.map(|e| e.at),
                                #[cfg(feature = "linux-pipewire-verify")]
                                input_process_cpu: entry
                                    .and_then(|e| e.cpu?.checked_sub(poll_start?.1?)),
                                #[cfg(feature = "linux-pipewire-verify")]
                                input_cpu_span: entry
                                    .and_then(|e| e.at.checked_duration_since(e.before_cpu)),
                                earlier,
                                ..sample
                            });
                        }
                    }
                }
            }
            let Some(mut queue) = self.queue_for_poll(reset_ns)? else {
                continue;
            };
            if let Some(history) = &mut queue.history {
                if tracing {
                    history.activity.record(has_data, dispatched);
                }
                history.record(sample);
            }
            if !has_data {
                // Never wake a waiting consumer just to deliver diagnostics.
                queue.empty_poll(sample, callback, dispatched);
                continue;
            }
            let batches: [&mut Batch; 2] = [
                &mut system.state.batch.borrow_mut(),
                &mut mic.state.batch.borrow_mut(),
            ];
            let transfers = sample.map(|_| queue.transfers(&batches));
            let notify = queue.publish(batches, sample).inspect_err(|_| {
                // EndDispatch still notifies unconditionally on worker exit.
                // Reject a partial transfer before the mutex is released.
                self.stop.store(true, Ordering::Release);
            })?;
            #[cfg(feature = "linux-pipewire-verify")]
            let probe = notify
                && queue
                    .history
                    .as_ref()
                    .is_some_and(|h| h.probe_notifications);
            drop(queue);
            // No additional clock reads in the queue lock or in untraced capture.
            let unlocked = transfers.map(|counts| (counts, Instant::now()));
            #[cfg(feature = "linux-pipewire-verify")]
            if probe && let Some((transfers, unlocked)) = unlocked {
                let (notified, measurement) =
                    probe_notification(unlocked, || self.ready.notify_one());
                publication = Some(Publication {
                    transfers,
                    unlocked,
                    notified: Some(notified),
                    notify_probe: Some(measurement),
                });
                continue;
            }
            if notify {
                self.ready.notify_one();
            }
            publication = unlocked.map(|(transfers, unlocked)| Publication {
                transfers,
                unlocked,
                notified: notify.then(Instant::now),
                #[cfg(feature = "linux-pipewire-verify")]
                notify_probe: None,
            });
        }
        Ok(())
    }
}

/// Monotonic wall times for a single consumer pass. These are not CPU times.
#[derive(Clone, Copy, Debug, Default)]
pub struct PollTiming {
    /// Start of the lock interval for traced waits. Only report relative times.
    pub started: Option<Instant>,
    pub lock: Duration,
    /// Requested timeout, zero when packets are ready or the deadline passed.
    pub budget: Duration,
    /// Includes waking and reacquiring the lock, so it can exceed the budget.
    pub wait: Duration,
    /// Optional partition of exactly this wait, independent of the drain.
    pub outcome: WaitOutcome,
    /// Queue exchange, worker check and both endpoints' packet callbacks.
    pub drain: Duration,
    /// Snapshot under the same lock as the queue exchange.
    pub empty: EmptyPolls,
    /// The later input remained queued during a staggered pre-mix exchange.
    pub deferred: Option<Endpoint>,
}

/// First condition preventing a pre-mix queue exchange, checked under the
/// original lock attempt. Other conditions may also have prevented it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum RefreshSkip {
    Busy,
    NoNeededPackets,
    Marked(Endpoint),
    Timestamp(Endpoint),
    Limit(Endpoint),
}

#[derive(Clone, Copy, Debug)]
pub enum RefreshResult {
    Exchanged(PollTiming),
    Skipped(RefreshSkip),
}

impl RefreshResult {
    fn timing(self) -> Option<PollTiming> {
        match self {
            Self::Exchanged(timing) => Some(timing),
            Self::Skipped(_) => None,
        }
    }
}

/// The private profiler needs the exact pair of graph clock observations.
/// Neither ordinary diagnostics nor Debug should expose those coordinates.
#[doc(hidden)]
pub struct QueueRejection {
    message: String,
    pub cycles: Option<[u64; 2]>,
    pub peer: String,
    pub peer_cycles: Option<[u64; 2]>,
}

impl std::fmt::Display for QueueRejection {
    fn fmt(&self, out: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        out.write_str(&self.message)
    }
}

impl std::fmt::Debug for QueueRejection {
    fn fmt(&self, out: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        std::fmt::Display::fmt(self, out)
    }
}

impl std::error::Error for QueueRejection {}

/// One worker owns both streams for the lifetime of an active session.
pub struct DualInput {
    pending: Arc<Pending>,
    local: Pair,
    worker: Option<JoinHandle<io::Result<()>>>,
    interrupt: Option<io::PipeWriter>,
}

impl DualInput {
    /// A late failure during shutdown is still diagnostic only. The caller
    /// must use the original poll error to decide whether media can be saved.
    pub fn overflow_timing(&self) -> Option<DispatchOverflowTiming> {
        if self.worker.is_some() {
            return None;
        }
        self.pending.queue.lock().ok()?.overflow
    }

    /// Trace the first publication during each consumer wait until reset.
    /// This adds a worker clock read only for the first delivered batch.
    pub fn trace_waits(&mut self) {
        if let Ok(mut queue) = self.pending.queue.lock() {
            queue.wait_trace = WaitTrace::Idle;
        }
    }

    /// Enable optional scheduler observations on subsequent native batches.
    pub fn trace_scheduler(&self) {
        self.pending.trace_scheduler.store(true, Ordering::Relaxed);
    }

    /// Stop sampling before a private preview hands the endpoints to a recording.
    /// Reset the timeline separately to discard the in-flight poll and history.
    pub fn stop_scheduler_trace(&self) {
        self.pending.trace_scheduler.store(false, Ordering::Relaxed);
    }

    /// Retain the same scheduler reads for an interrupted recording.
    /// Allocate on the consumer, outside the worker's queue lock.
    pub fn trace_scheduler_history(&self) {
        self.set_history(DispatchHistory::new());
    }

    /// Retain up to 4096 poll samples for a short diagnostic probe, including
    /// empty polls. Recording and failure traces keep their 512-sample limit.
    pub fn trace_scheduler_probe(&self) {
        self.set_history(DispatchHistory::with_limit(DispatchHistory::PROBE_LIMIT));
    }

    /// Enable extra CPU reads around notifications on a private test graph.
    #[cfg(feature = "linux-pipewire-verify")]
    pub fn trace_notification_probe(&self) {
        let mut history = DispatchHistory::with_limit(DispatchHistory::PROBE_LIMIT);
        history.probe_notifications = true;
        self.set_history(history);
    }

    /// Retain completed scheduler readings across ring eviction for this attempt only.
    pub fn trace_scheduler_windows(&self, watch: DispatchWatch) {
        let mut history = DispatchHistory::new();
        history.watch(watch);
        self.set_history(history);
    }

    fn set_history(&self, history: DispatchHistory) {
        if let Ok(mut queue) = self.pending.queue.lock() {
            queue.history = Some(history);
        }
        self.trace_scheduler();
    }

    /// Extract only after dispatch has ended, never during live capture.
    pub fn take_scheduler_history(&mut self) -> Option<DispatchHistory> {
        if self.worker.is_some() {
            return None;
        }
        self.pending.queue.lock().ok()?.history.take()
    }

    pub fn open() -> io::Result<Self> {
        Self::open_with_latency(None, AudioLatency::default())
    }

    /// Select the first directly linked microphone and require that source
    /// on every subsequent open with this pin.
    pub fn open_fixed_microphone(pin: Arc<MicrophonePin>) -> io::Result<Self> {
        Self::open_with_latency(Some(pin), AudioLatency::default())
    }

    /// Request the same latency on both capture nodes without changing
    /// the graph quantum or the video stream.
    pub fn open_with_latency(
        pin: Option<Arc<MicrophonePin>>,
        latency: AudioLatency,
    ) -> io::Result<Self> {
        Self::open_with_period_policy(pin, latency, false)
    }

    /// When requested, ask PipeWire to retain the current graph period while
    /// either input is active. This can delay other clients' latency changes.
    /// The server still chooses the actual period.
    pub fn open_with_period_policy(
        pin: Option<Arc<MicrophonePin>>,
        latency: AudioLatency,
        lock_quantum: bool,
    ) -> io::Result<Self> {
        Self::open_with_capture_policy(pin, latency, lock_quantum, false)
    }

    /// The optional short CPU slice applies only to the thread that polls both inputs.
    /// Leave the PipeWire graph period and any helper threads independent of it.
    pub fn open_with_capture_policy(
        pin: Option<Arc<MicrophonePin>>,
        latency: AudioLatency,
        lock_quantum: bool,
        short_slice: bool,
    ) -> io::Result<Self> {
        Self::start(
            pin,
            InputRequest {
                latency,
                lock_quantum,
                short_slice,
                #[cfg(feature = "linux-pipewire-verify")]
                buffers: None,
                #[cfg(feature = "linux-pipewire-verify")]
                planar: false,
                #[cfg(feature = "linux-pipewire-verify")]
                bracket: false,
            },
            None,
            super::POLL_TIMEOUT,
        )
    }

    /// Compare the system clock on either side of dequeue in a private graph.
    #[cfg(feature = "linux-pipewire-verify")]
    #[doc(hidden)]
    pub fn open_clock_probe() -> io::Result<Self> {
        let requests = [
            InputRequest {
                bracket: true,
                ..InputRequest::default()
            },
            InputRequest::default(),
        ];
        Self::start_pair(None, requests, None, super::POLL_TIMEOUT)
    }

    /// Request separate native float planes on the private 48 kHz stereo graph.
    #[cfg(feature = "linux-pipewire-verify")]
    #[doc(hidden)]
    pub fn open_planar_probe() -> io::Result<Self> {
        Self::start(
            None,
            InputRequest {
                planar: true,
                ..InputRequest::default()
            },
            None,
            super::POLL_TIMEOUT,
        )
    }

    /// Mirror one monitor through two different native layouts on the same poll loop.
    #[cfg(feature = "linux-pipewire-verify")]
    #[doc(hidden)]
    pub fn open_layout_mirror(planar: Endpoint) -> io::Result<Self> {
        let requests = [Endpoint::System, Endpoint::Microphone].map(|endpoint| InputRequest {
            planar: endpoint == planar,
            ..InputRequest::default()
        });
        Self::start_pair(None, requests, None, super::POLL_TIMEOUT)
    }

    /// Request a fixed native pool on both private inputs. The caller must
    /// check actual registrations since the graph can ignore this parameter.
    #[cfg(feature = "linux-pipewire-verify")]
    #[doc(hidden)]
    pub fn open_pool_probe(buffers: u8) -> io::Result<Self> {
        if !matches!(buffers, 2 | 4 | 8) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "expected 2, 4 or 8 audio buffers",
            ));
        }
        Self::start(
            None,
            InputRequest {
                buffers: Some(buffers),
                ..InputRequest::default()
            },
            None,
            super::POLL_TIMEOUT,
        )
    }

    /// One bounded suspension of the private polling thread, outside a poll.
    #[cfg(feature = "linux-pipewire-verify")]
    #[doc(hidden)]
    pub fn request_worker_pause(&self, ms: u8) -> io::Result<()> {
        self.pending.pause.request(ms)
    }

    /// Monotonic nanoseconds measured by the worker, after it resumes.
    #[cfg(feature = "linux-pipewire-verify")]
    #[doc(hidden)]
    pub fn worker_pause_window(&self) -> Option<[u64; 2]> {
        self.pending.pause.window.get().copied()
    }

    /// Diagnostic alternative for paired trials on an isolated graph.
    #[doc(hidden)]
    pub fn open_interruptible_probe() -> io::Result<Self> {
        // Bound the fallback even if the native loop misses a hangup.
        Self::start(
            None,
            InputRequest::default(),
            Some(io::pipe()?),
            Duration::from_millis(100),
        )
    }

    /// Compare fixed waits around a 512-frame period at 48 kHz, including
    /// a half-period control. Leave graph latency and consumer budget alone.
    #[cfg(feature = "linux-pipewire-verify")]
    #[doc(hidden)]
    pub fn open_period_probe(timeout_ms: u64) -> io::Result<Self> {
        if !matches!(timeout_ms, 5 | 10 | 12) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "expected a 5, 10 or 12 ms poll",
            ));
        }
        Self::start(
            None,
            InputRequest::default(),
            None,
            Duration::from_millis(timeout_ms),
        )
    }

    fn start(
        pin: Option<Arc<MicrophonePin>>,
        request: InputRequest,
        interrupt: Option<(io::PipeReader, io::PipeWriter)>,
        timeout: Duration,
    ) -> io::Result<Self> {
        Self::start_pair(pin, [request; 2], interrupt, timeout)
    }

    fn start_pair(
        pin: Option<Arc<MicrophonePin>>,
        requests: [InputRequest; 2],
        interrupt: Option<(io::PipeReader, io::PipeWriter)>,
        timeout: Duration,
    ) -> io::Result<Self> {
        let (reader, writer) = interrupt.unzip();
        let pending = Arc::new(Pending::new());
        let shared = pending.clone();
        let (tx, rx) = mpsc::sync_channel(1);
        let worker = thread::Builder::new()
            .name("pipewire-audio".into())
            .spawn(move || shared.run(tx, pin, requests, reader, timeout))?;
        let mut input = Self {
            pending,
            local: [Batch::new(), Batch::new()],
            worker: Some(worker),
            interrupt: writer,
        };
        if rx.recv().is_err() {
            return Err(input.failure());
        }
        Ok(input)
    }

    /// Discard both queued preview packets and any dispatch already in progress.
    pub fn reset_timeline(&mut self) {
        self.pending.reset_timeline();
    }

    /// Worker affinity width when the streams opened, before the first poll.
    pub fn worker_cpus_at_open(&self) -> Option<u32> {
        self.pending.cpus_at_open.get().copied().filter(|&n| n > 0)
    }

    /// When native dispatch ended, independent of scheduler accounting.
    /// Query after shutdown, including when joining returned an error.
    pub fn dispatch_stopped_at(&self) -> Option<Instant> {
        self.pending.dispatch_stopped_at.get().copied()
    }

    /// Dispatch lifetime including preview, excluding stream setup and teardown.
    /// A zero wait counter is also possible when kernel accounting is disabled.
    pub fn worker_timing(&self) -> Option<DispatchTiming> {
        self.pending.worker_timing.get().copied()
    }

    /// From the worker's last observed timeline reset through dispatch stop.
    /// None without a reset or usable counter readings at both boundaries.
    pub fn recording_timing(&self) -> Option<DispatchTiming> {
        self.pending.recording_timing.get().copied()
    }

    /// Final worker affinity width, without inferring its history or CPU quota.
    pub fn worker_cpus_at_stop(&self) -> Option<u32> {
        self.pending.cpus_at_stop.get().copied().filter(|&n| n > 0)
    }

    /// Stop native dispatch and surface a concurrent failure before a new
    /// recording is allowed to reopen the default audio devices.
    pub fn shutdown(&mut self) -> io::Result<()> {
        self.pending.stop.store(true, Ordering::Release);
        drop(self.interrupt.take());
        if let Some(worker) = self.worker.take() {
            worker
                .join()
                .map_err(|_| io::Error::other("PipeWire audio worker panicked"))??;
        }
        Ok(())
    }

    /// Stop once and inspect undelivered packet metadata in system, microphone
    /// order. A prior join (including one that surfaced a poll failure) has
    /// no snapshot. Never treat a partially failed transfer as clean input.
    pub fn shutdown_with_pending(&mut self) -> io::Result<Option<[Vec<PendingPacket>; 2]>> {
        let active = self.worker.is_some();
        self.shutdown()?;
        if !active {
            return Ok(None);
        }
        // After join the worker no longer owns Pending. Build the bounded
        // vectors without holding the queue lock or exchanging any PCM.
        Ok(Arc::get_mut(&mut self.pending)
            .and_then(|pending| pending.queue.get_mut().ok())
            .map(|queue| queue.pair.each_ref().map(Batch::pending_packets)))
    }

    fn failure(&mut self) -> io::Error {
        match self.worker.take().map(JoinHandle::join) {
            Some(Ok(Err(error))) => error,
            Some(Err(_)) => io::Error::other("PipeWire audio worker panicked"),
            _ => io::Error::other("PipeWire audio worker stopped"),
        }
    }

    /// Report a worker that already exited, even if the mixer has enough
    /// buffered audio. Do not poll or wait for a worker still in teardown.
    pub fn check_worker_exit(&mut self) -> io::Result<()> {
        if self.worker.as_ref().is_none_or(JoinHandle::is_finished) {
            return Err(self.failure());
        }
        Ok(())
    }

    /// Wait up to one mix interval. Do not hold the queue lock during mixing.
    pub fn poll(&mut self, consume: impl FnMut(Packet<'_>)) -> io::Result<()> {
        self.poll_until(None, consume)
    }

    /// Limit the wait for new audio to the time left before playout.
    /// Even at an expired deadline, drain queued packets and check failures.
    pub fn poll_until(
        &mut self,
        deadline: Option<Instant>,
        consume: impl FnMut(Packet<'_>),
    ) -> io::Result<()> {
        self.poll_timed_until(deadline, consume).map(|_| ())
    }

    /// As in poll_until, also return the split of the consumer's wall time.
    pub fn poll_timed_until(
        &mut self,
        deadline: Option<Instant>,
        consume: impl FnMut(Packet<'_>),
    ) -> io::Result<PollTiming> {
        self.poll_inner(deadline, None, consume)?
            .timing()
            .ok_or_else(|| io::Error::other("unexpected skipped audio poll"))
    }

    /// Snapshot contiguous system and microphone frame counts for an isolated
    /// consumer trial. A busy queue returns None. No exchange or notification
    /// occurs and the snapshot cannot guarantee a subsequent poll will succeed.
    #[doc(hidden)]
    pub fn probe_queued_extension(&self, windows: [Range<u64>; 2]) -> io::Result<Option<[u64; 2]>> {
        self.probe_queued_extension_since(windows, &[None, None])
    }

    /// As above, retaining the preceding packet for a mismatch on the first
    /// queued packet. Never allocate or format messages under the queue lock.
    #[doc(hidden)]
    pub fn probe_queued_extension_since(
        &self,
        windows: [Range<u64>; 2],
        anchors: &[Option<super::QueueAnchor>; 2],
    ) -> io::Result<Option<[u64; 2]>> {
        use std::sync::TryLockError;
        let queue = match self.pending.queue.try_lock() {
            Ok(queue) => queue,
            Err(TryLockError::WouldBlock) => return Ok(None),
            Err(TryLockError::Poisoned(_)) => return Err(io::Error::other("audio queue failed")),
        };
        // Only the private probe inspects the other queue after the first
        // failure. Never release and reacquire between inputs.
        let endpoints = [Endpoint::System, Endpoint::Microphone];
        let results =
            [0, 1].map(|i| queue.pair[i].check_extension(windows[i].clone(), endpoints[i]));
        if let [Ok(system), Ok(microphone)] = results {
            return Ok(Some([system, microphone]));
        }
        let packets = [0, 1].map(|i| {
            let (reason, index) = results[i].err()?;
            match reason {
                RefreshSkip::Marked(_) | RefreshSkip::Timestamp(_) => queue.pair[i]
                    .rejected_packet(index, endpoints[i], windows[i].start, anchors[i].as_ref()),
                _ => None,
            }
        });
        drop(queue);
        let describe = |i: usize| {
            let mut message = match results[i] {
                Ok(frames) => format!("contiguous {:?} frames={frames}", endpoints[i]),
                Err((reason, _)) => format!("private queue rejected: {reason:?}"),
            };
            if let Some(packet) = &packets[i] {
                use std::fmt::Write;
                write!(message, " {packet}").unwrap();
            }
            (message, packets[i].as_ref().and_then(|p| p.cycles))
        };
        let first = usize::from(results[0].is_ok());
        let (message, cycles) = describe(first);
        let (peer, peer_cycles) = describe(1 - first);
        Err(io::Error::other(QueueRejection {
            message,
            cycles,
            peer,
            peer_cycles,
        }))
    }

    /// Attempt one immediate exchange just before mixing. Require at least
    /// one needed input and only accept complete batches continuing from
    /// each window's start and ending within it. A skipped exchange leaves
    /// both queues, notifications and consumer counters untouched. Report
    /// a worker that already exited before considering any skip reason.
    pub fn try_poll_contiguous(
        &mut self,
        windows: [Range<u64>; 2],
        needed: [bool; 2],
        consume: impl FnMut(Packet<'_>),
    ) -> io::Result<Option<PollTiming>> {
        Ok(self
            .try_poll_contiguous_detailed(windows, needed, consume)?
            .timing())
    }

    /// As in try_poll_contiguous, also identify the first gate that failed.
    /// No second lock attempt or inspection after release is needed.
    pub fn try_poll_contiguous_detailed(
        &mut self,
        windows: [Range<u64>; 2],
        needed: [bool; 2],
        consume: impl FnMut(Packet<'_>),
    ) -> io::Result<RefreshResult> {
        self.try_poll_mix_detailed(windows, needed, [0..0, 0..0], consume)
    }

    /// Like the contiguous poll, but a needed route may start with a valid
    /// packet after an unmarked jump or sized EMPTY. Each range is part of
    /// the pending read where the caller guarantees a forward clock reset.
    /// The original exclusive upper limits and whole-pair checks still apply.
    pub fn try_poll_mix_detailed(
        &mut self,
        windows: [Range<u64>; 2],
        needed: [bool; 2],
        restart: [Range<u64>; 2],
        consume: impl FnMut(Packet<'_>),
    ) -> io::Result<RefreshResult> {
        self.poll_inner(
            None,
            Some(Immediate {
                windows,
                needed,
                restart,
                staggered: false,
                empty_check: None,
            }),
            consume,
        )
    }

    /// As in try_poll_mix_detailed, also allow independent delivery when
    /// both inputs restart unmarked, one within this read and one later.
    /// Nonempty restart ranges must end at the same exclusive read boundary.
    pub fn try_poll_staggered_detailed(
        &mut self,
        windows: [Range<u64>; 2],
        needed: [bool; 2],
        restart: [Range<u64>; 2],
        consume: impl FnMut(Packet<'_>),
    ) -> io::Result<RefreshResult> {
        self.try_poll_staggered_observed(windows, needed, restart, false, consume)
            .map(|(result, _)| result)
    }

    /// Optionally bracket the single no-needed-packets decision. The three
    /// instants are poll start, the empty observation under the original
    /// guard, and the first reading after dropping it. They describe only
    /// the requested inputs. The worker may publish before the last reading.
    pub fn try_poll_staggered_observed(
        &mut self,
        windows: [Range<u64>; 2],
        needed: [bool; 2],
        restart: [Range<u64>; 2],
        trace_empty: bool,
        consume: impl FnMut(Packet<'_>),
    ) -> io::Result<(RefreshResult, Option<[Instant; 3]>)> {
        let mut empty = None;
        let result = self.poll_inner(
            None,
            Some(Immediate {
                windows,
                needed,
                restart,
                staggered: true,
                empty_check: trace_empty.then_some(&mut empty),
            }),
            consume,
        )?;
        Ok((result, empty))
    }

    fn poll_inner(
        &mut self,
        deadline: Option<Instant>,
        immediate: Option<Immediate<'_>>,
        mut consume: impl FnMut(Packet<'_>),
    ) -> io::Result<RefreshResult> {
        use RefreshResult::{Exchanged, Skipped};
        // A completed worker has a terminal result even when neither queue
        // is eligible. Never wait for native teardown on the skip path.
        if immediate.is_some() {
            self.check_worker_exit()?;
        }
        let pending = &self.pending;
        let queue_error = || io::Error::other("audio queue failed");
        let start = Instant::now();
        let mut deferred = None;
        let mut queue = if let Some(plan) = immediate {
            let needed = plan.needed;
            use std::sync::TryLockError;
            let guard = match pending.queue.try_lock() {
                Ok(guard) => guard,
                Err(TryLockError::WouldBlock) => return Ok(Skipped(RefreshSkip::Busy)),
                Err(TryLockError::Poisoned(_)) => return Err(queue_error()),
            };
            if !guard
                .pair
                .iter()
                .zip(needed)
                .any(|(batch, need)| need && !batch.is_empty())
            {
                if let Some(check) = plan.empty_check {
                    let observed = Instant::now();
                    drop(guard);
                    *check = Some([start, observed, Instant::now()]);
                }
                return Ok(Skipped(RefreshSkip::NoNeededPackets));
            }
            for (i, window) in plan.windows.iter().enumerate() {
                let endpoint = [Endpoint::System, Endpoint::Microphone][i];
                let allowed = if needed[i] {
                    plan.restart[i].clone()
                } else {
                    0..0
                };
                if let Err((reason, _)) =
                    guard.pair[i].check_mix_extension(window.clone(), endpoint, allowed)
                {
                    if matches!(reason, RefreshSkip::Timestamp(_))
                        && let Some(peer) = plan.deferred_peer(&guard.pair)
                    {
                        deferred = Some(peer);
                        break;
                    }
                    return Ok(Skipped(reason));
                }
            }
            guard
        } else {
            pending.queue.lock().map_err(|_| queue_error())?
        };
        let locked = Instant::now();
        let budget = if pending.waiting(&queue) {
            wait_budget(locked, deadline)
        } else {
            Duration::ZERO
        };
        queue.begin_wait(budget);
        let ready = if budget.is_zero() {
            locked
        } else {
            (queue, _) = pending
                .ready
                .wait_timeout_while(queue, budget, |q| pending.waiting(q))
                .map_err(|_| queue_error())?;
            Instant::now()
        };
        let empty = queue.empty;
        let outcome = queue.finish_wait(locked, ready);
        if let Some(peer) = deferred {
            queue.exchange_one(&mut self.local, ready, 1 - peer);
        } else {
            queue.exchange(&mut self.local, ready);
        }
        drop(queue);
        if pending.stop.load(Ordering::Acquire)
            || self.worker.as_ref().is_none_or(JoinHandle::is_finished)
        {
            return Err(self.failure());
        }
        self.local[0].drain(Endpoint::System, &mut consume);
        self.local[1].drain(Endpoint::Microphone, &mut consume);
        Ok(Exchanged(PollTiming {
            started: (outcome != WaitOutcome::Untraced).then_some(start),
            lock: locked.duration_since(start),
            budget,
            wait: ready.duration_since(locked),
            outcome,
            drain: ready.elapsed(),
            empty,
            deferred: deferred.map(|i| [Endpoint::System, Endpoint::Microphone][i]),
        }))
    }
}

impl Drop for DualInput {
    fn drop(&mut self) {
        let _ = self.shutdown();
    }
}

#[test]
fn repeated_clocks_and_delayed_delivery_preserve_exact_interleaved_channel_pairs() {
    // Private four-channel trial 18 had adjacent monitor blocks 22528
    // and 23040 in the same packet, with a forward gap then a repeated PTS.
    // Test both aligned and already skewed input at the Rust copy boundary.
    let pending = Pending::new();
    let mut native = [Batch::new(), Batch::new()];
    let mut local = [Batch::new(), Batch::new()];
    for frames in [256, 512] {
        for skew in [-frames, 0, frames] {
            let timestamps = [0, 2 * frames, 2 * frames, 3 * frames];
            let labels = |source: usize, packet: usize, i: i32| {
                let first = 22528 + 65536 * source as i32 + (packet as i32 - 1) * frames + i;
                let right = first + if source == 0 && packet == 1 { skew } else { 0 };
                [
                    (first + 1) as f32 / 2097152.0,
                    -((right + 1) as f32) / 2097152.0,
                ]
            };
            let mut queue = pending.queue.lock().unwrap();
            for (packet, stamp) in timestamps.iter().enumerate() {
                for (source, batch) in native.iter_mut().enumerate() {
                    let mut bytes = vec![0]; // Deliberately unaligned chunk offset.
                    for i in 0..frames {
                        for value in labels(source, packet, i) {
                            bytes.extend(value.to_le_bytes());
                        }
                    }
                    batch.append(*stamp as u64, &bytes[1..]).unwrap();
                    bytes.fill(0); // Reuse of the original PipeWire lease.
                }
                // Swap the first batch, append a second multi-packet batch
                // behind it, then append the last packet before the take.
                if packet != 1 {
                    let [system, mic] = &mut native;
                    queue.publish([system, mic], None).unwrap();
                }
            }
            queue.exchange(&mut local, Instant::now());
            drop(queue);
            for (source, endpoint) in [Endpoint::System, Endpoint::Microphone]
                .into_iter()
                .enumerate()
            {
                let mut packet = 0;
                local[source].drain(endpoint, &mut |p| {
                    assert_eq!(p.first_sample, timestamps[packet] as u64);
                    assert_eq!(p.samples.len(), frames as usize);
                    for (i, sample) in p.samples.iter().enumerate() {
                        assert_eq!(*sample, labels(source, packet, i as i32));
                    }
                    packet += 1;
                });
                assert_eq!(packet, timestamps.len());
            }
        }
    }
}

#[test]
fn overflow_distinguishes_empty_polls_from_the_last_take_and_survives_late_exchange() {
    let pending = Pending::new();
    let mut queue = pending.queue.lock().unwrap();
    let mut local = [Batch::new(), Batch::new()];
    let mut native = Batch::new();
    let now = Instant::now();
    let ms = Duration::from_millis;
    // Only the system side was drained. The following poll had no data.
    queue.pair[0].append(0, &[0; 8]).unwrap();
    queue.exchange(&mut local, now);
    local[0].clear();
    queue.exchange(&mut local, now + ms(5));
    for (first, elapsed) in [(0, 10), (4800, 110)] {
        native.append(first, &vec![0; 4800 * 8]).unwrap();
        native
            .transfer(&mut queue.pair[1], Endpoint::Microphone, now + ms(elapsed))
            .unwrap();
    }
    let overflow = DispatchOverflow {
        endpoint: Endpoint::Microphone,
        queued_frames: 9600,
        queued_packets: 2,
        incoming_frames: 1,
        incoming_packets: 1,
    };
    let report = queue.consumer[1]
        .overflow(overflow, &queue.pair[1], now + ms(210))
        .unwrap();
    assert_eq!(report.oldest, ms(200));
    assert_eq!(report.newest, ms(100));
    assert_eq!(report.since_poll, Some(ms(205)));
    assert_eq!(report.since_take, Some(ms(210)));
    assert_eq!(
        report.to_string(),
        concat!(
            "Audio dispatch timing: microphone, oldest 200000000 ns, newest 100000000 ns, ",
            "last poll 205000000 ns, last take 210000000 ns"
        )
    );
    queue.overflow = Some(report);
    queue.exchange(&mut local, now + ms(400));
    assert_eq!(queue.overflow, Some(report));
    queue.reset();
    assert!(queue.overflow.is_none());
    assert!(queue.consumer.iter().all(|c| c.take.is_none()));
    assert!(queue.consumer.iter().all(|c| c.poll.is_none()));
}

#[test]
fn first_overflow_preserves_the_typed_error_without_inventing_a_consumer() {
    for (index, endpoint) in [(0, Endpoint::System), (1, Endpoint::Microphone)] {
        let pending = Arc::new(Pending::new());
        let mut queue = pending.queue.lock().unwrap();
        let mut native = [Batch::new(), Batch::new()];
        native[index].append(0, &vec![0; 9600 * 8]).unwrap();
        queue.publish(native.each_mut(), None).unwrap();
        native[index].append(9600, &[0; 8]).unwrap();
        let error = queue.publish(native.each_mut(), None).unwrap_err();
        let cause = error
            .get_ref()
            .unwrap()
            .downcast_ref::<DispatchOverflow>()
            .unwrap();
        assert_eq!(cause.endpoint, endpoint);
        let expected = *cause;
        drop(queue);
        let mut input = DualInput {
            pending,
            local: [Batch::new(), Batch::new()],
            interrupt: None,
            worker: Some(thread::spawn(move || Err(error))),
        };
        assert!(input.overflow_timing().is_none());
        assert!(input.shutdown().is_err());
        let report = input.overflow_timing().unwrap();
        assert_eq!(report.overflow, expected);
        assert_eq!(report.oldest, report.newest);
        assert_eq!((report.since_poll, report.since_take), (None, None));
        assert!(
            report
                .to_string()
                .ends_with("last poll unavailable, last take unavailable")
        );
    }
}

#[test]
fn split_a_slow_wait_only_at_the_first_publication() {
    let start = Instant::now();
    let us = Duration::from_micros;
    let mut trace = WaitTrace::Published {
        first: FirstBatch::Both,
        first_packets: [2, 1],
        dispatch: start + us(5_000),
        published: start + us(5_010),
    };
    assert_eq!(
        trace.finish(start, start + us(80_488)),
        WaitOutcome::Published {
            first: FirstBatch::Both,
            first_packets: [2, 1],
            before: us(5_000),
            transfer: us(10),
            resume: us(75_478),
        }
    );
    trace.begin(us(8_755));
    assert_eq!(trace.finish(start, start + us(80_488)), WaitOutcome::Empty);
    trace.begin(Duration::ZERO);
    assert_eq!(trace.finish(start, start), WaitOutcome::Skipped);
}

#[test]
fn publication_counts_capture_each_route_before_exchange_append_or_no_input() {
    let pending = Pending::new();
    let mut queue = pending.queue.lock().unwrap();
    let mut native = [Batch::new(), Batch::new()];
    native[0].append(0, &[0; 16]).unwrap();
    native[0].append(2, &[0; 24]).unwrap();
    let initial = queue.transfers(&native.each_mut());
    assert_eq!(
        initial,
        [
            BatchTransfer {
                incoming_packets: 2,
                incoming_frames: 5,
                ..Default::default()
            },
            BatchTransfer::default()
        ]
    );
    queue.publish(native.each_mut(), None).unwrap();
    native[0].append(5, &[0; 32]).unwrap();
    native[1].append(5, &[0; 8]).unwrap();
    let mixed = queue.transfers(&native.each_mut());
    assert_eq!(
        mixed[0],
        BatchTransfer {
            queued_packets: 2,
            queued_frames: 5,
            incoming_packets: 1,
            incoming_frames: 4,
        }
    );
    assert_eq!(
        mixed[1],
        BatchTransfer {
            incoming_packets: 1,
            incoming_frames: 1,
            ..Default::default()
        }
    );
    queue.publish(native.each_mut(), None).unwrap();
    native[1].append(6, &[0; 16]).unwrap();
    assert_eq!(
        queue.transfers(&native.each_mut())[0],
        BatchTransfer {
            queued_packets: 3,
            queued_frames: 9,
            ..Default::default()
        }
    );
    queue.reset();
    for batch in &mut native {
        batch.clear();
    }
    assert_eq!(
        queue.transfers(&native.each_mut()),
        [BatchTransfer::default(); 2]
    );
}

#[test]
fn notify_only_the_first_real_publication_during_a_consumer_wait() {
    for traced in [false, true] {
        let pending = Pending::new();
        let mut queue = pending.queue.lock().unwrap();
        if traced {
            queue.wait_trace = WaitTrace::Idle;
        }
        let mut local = [Batch::new(), Batch::new()];
        let mut native = [Batch::new(), Batch::new()];
        let now = Instant::now();
        let budget = Duration::from_millis(10);
        for (duration, expired, notify) in [
            (Duration::ZERO, false, false),
            (budget, true, false),
            (budget, false, true),
        ] {
            queue.begin_wait(duration);
            if expired {
                queue.finish_wait(now, now + duration);
            }
            assert!(!queue.publish(native.each_mut(), None).unwrap());
            native[1].append(0, &[0; 8]).unwrap();
            assert_eq!(queue.publish(native.each_mut(), None).unwrap(), notify);
            native[0].append(1, &[0; 8]).unwrap();
            assert!(!queue.publish(native.each_mut(), None).unwrap());
            if !expired {
                queue.finish_wait(now, Instant::now());
            }
            queue.exchange(&mut local, Instant::now());
            for batch in &mut local {
                assert!(!batch.is_empty());
                batch.clear();
            }
        }
        queue.reset();
        queue.begin_wait(budget);
        native[0].append(0, &[0; 8]).unwrap();
        assert!(queue.publish(native.each_mut(), None).unwrap());
    }
}

#[test]
fn subsequent_batches_never_change_the_waiting_consumers_first_input() {
    for (active, expected) in [
        ([true, false], FirstBatch::System),
        ([false, true], FirstBatch::Microphone),
        ([true, true], FirstBatch::Both),
    ] {
        let pending = Pending::new();
        let mut queue = pending.queue.lock().unwrap();
        let start = Instant::now();
        let budget = Duration::from_millis(10);
        queue.begin_wait(budget);
        assert_eq!(queue.finish_wait(start, start), WaitOutcome::Untraced);
        queue.wait_trace = WaitTrace::Idle;
        queue.begin_wait(budget);
        let mut native = [Batch::new(), Batch::new()];
        for (batch, enabled) in native.iter_mut().zip(active) {
            if enabled {
                batch.append(0, &[0; 8]).unwrap();
            }
        }
        queue.publish(native.each_mut(), None).unwrap();
        let first_done = Instant::now();
        for batch in &mut native {
            batch.append(1, &[0; 8]).unwrap();
        }
        queue.publish(native.each_mut(), None).unwrap();
        let ready = Instant::now();
        let WaitOutcome::Published {
            first,
            first_packets,
            before,
            transfer,
            resume,
        } = queue.finish_wait(start, ready)
        else {
            panic!("missing first publication")
        };
        assert_eq!(first, expected);
        assert_eq!(first_packets, active.map(u16::from));
        assert!(before + transfer <= first_done - start);
        assert_eq!(before + transfer + resume, ready - start);
        assert!(queue.pair.iter().all(|batch| !batch.is_empty()));
        queue.reset();
        assert_eq!(queue.finish_wait(start, ready), WaitOutcome::Untraced);
        queue.wait_trace = WaitTrace::Idle;
        queue.begin_wait(budget);
        assert_eq!(queue.finish_wait(start, Instant::now()), WaitOutcome::Empty);
    }
}

#[test]
fn empty_native_poll_at_reset_must_not_consume_the_first_fresh_batch() {
    let pending = Pending::new();
    let previous = pending.reset_ns.load(Ordering::Acquire);
    pending.reset_timeline();
    let reset = pending.reset_ns.load(Ordering::Acquire);
    let start = Instant::now();
    {
        let mut queue = pending.queue.lock().unwrap();
        queue.wait_trace = WaitTrace::Idle;
        queue.begin_wait(Duration::from_millis(10));
    }
    // A stale empty poll cannot use the current wait or count in its history.
    assert!(pending.queue_for_poll(previous).unwrap().is_none());
    let mut queue = pending.queue_for_poll(reset).unwrap().unwrap();
    assert_eq!(queue.empty.count, 0);
    queue.empty_poll(None, false, -4);
    let mut native = [Batch::new(), Batch::new()];
    native[1].reset_timeline(reset);
    native[1].append(u64::MAX, &[0; 8]).unwrap();
    assert!(queue.publish(native.each_mut(), None).unwrap());
    assert_eq!(queue.pair[1].packet_count(), 1);
    assert!(matches!(
        queue.finish_wait(start, Instant::now()),
        WaitOutcome::Published {
            first: FirstBatch::Microphone,
            first_packets: [0, 1],
            ..
        }
    ));
}

#[test]
fn wait_stops_at_the_earlier_of_playout_and_one_mix_block() {
    let now = Instant::now();
    let ms = Duration::from_millis;
    assert_eq!(wait_budget(now, None), ms(10));
    assert_eq!(wait_budget(now, Some(now + ms(90))), ms(10));
    assert_eq!(wait_budget(now, Some(now + ms(2))), ms(2));
    assert_eq!(wait_budget(now, Some(now)), Duration::ZERO);
    assert_eq!(wait_budget(now + ms(2), Some(now)), Duration::ZERO);
}

#[test]
fn reset_excludes_both_pending_and_in_flight_preview_packets() {
    let pending = Pending::new();
    let mut native = [Batch::new(), Batch::new()];
    for batch in &mut native {
        batch.append(1, &[0; 8]).unwrap();
    }
    pending
        .queue_for_poll(0)
        .unwrap()
        .unwrap()
        .publish(native.each_mut(), None)
        .unwrap();
    for batch in &mut native {
        batch.append(2, &[0; 8]).unwrap();
    }
    pending.reset_timeline();
    assert!(pending.queue_for_poll(0).unwrap().is_none());
    let reset = pending.reset_ns.load(Ordering::Acquire);
    let mut queue = pending.queue_for_poll(reset).unwrap().unwrap();
    assert!(queue.pair.iter().all(Batch::is_empty));
    for batch in &mut native {
        batch.reset_timeline(reset);
        batch.append(u64::MAX, &[0; 8]).unwrap();
    }
    queue.publish(native.each_mut(), None).unwrap();
    for batch in &mut queue.pair {
        let mut received = Vec::new();
        batch.drain(Endpoint::System, &mut |p| received.push(p.first_sample));
        assert_eq!(received, [u64::MAX]);
    }
    drop(queue);
    pending.reset_timeline();
    assert!(pending.queue_for_poll(reset).unwrap().is_none());
}

#[test]
fn dispatch_stop_is_published_even_without_opening_counters() {
    let pending = Pending::new();
    pending.stop.store(true, Ordering::Release);
    assert!(pending.dispatch_stopped_at.get().is_none());
    let before = Instant::now();
    drop(EndDispatch {
        pending: &pending,
        opened: None,
        recording: None,
    });
    let at = *pending.dispatch_stopped_at.get().unwrap();
    assert!((before..=Instant::now()).contains(&at));
    assert!(pending.worker_timing.get().is_none());
}

#[test]
fn recording_timing_requires_the_latest_reset_and_checked_counters() {
    let t = Instant::now();
    let start = (t + Duration::from_secs(3), [100, 80, 12]);
    let stop = (t + Duration::from_secs(4), [140, 82, 21]);
    for (boundary, baseline, expected) in [
        (1, Some(start), true),
        (2, Some(start), false),
        (1, None, false),
        (1, Some((start.0, [100, 83, 12])), false),
        (1, Some(stop), false),
    ] {
        let pending = Pending::new();
        pending.reset_ns.store(boundary, Ordering::Release);
        let dispatch = EndDispatch {
            pending: &pending,
            opened: Some((t, [1, 2, 3])),
            recording: baseline.map(|s| (1, s)),
        };
        dispatch.publish(stop);
        let total = pending.worker_timing.get().unwrap();
        assert_eq!(total.elapsed, Duration::from_secs(4));
        assert_eq!(total.runnable_wait_ns, 80);
        assert_eq!(
            pending.recording_timing.get().copied(),
            expected.then_some(DispatchTiming {
                elapsed: Duration::from_secs(1),
                runtime_ns: 40,
                runnable_wait_ns: 2,
                timeslices: 9,
            })
        );
    }
}

#[test]
fn failed_dispatch_wakes_an_empty_consumer_before_native_teardown() {
    let pending = Arc::new(Pending::new());
    let queue = pending.queue.lock().unwrap();
    assert!(pending.waiting(&queue));
    let worker = pending.clone();
    let (fail, fail_now) = mpsc::channel();
    let (closed, close) = mpsc::channel();
    let handle = thread::spawn(move || {
        fail_now.recv().unwrap();
        drop(EndDispatch::new(&worker));
        // Simulate a native destructor still waiting for the server.
        close.recv().unwrap();
        Err(io::Error::new(
            io::ErrorKind::BrokenPipe,
            "audio disconnected",
        ))
    });
    let mut fail = Some(fail);
    let (queue, timed) = pending
        .ready
        .wait_timeout_while(queue, Duration::from_secs(3), |q| {
            let waiting = pending.waiting(q);
            if let Some(signal) = fail.take() {
                signal.send(()).unwrap();
            }
            waiting
        })
        .unwrap();
    assert!(!timed.timed_out());
    assert!(!pending.waiting(&queue));
    assert!(!handle.is_finished());
    drop(queue);
    closed.send(()).unwrap();
    let mut input = DualInput {
        pending,
        local: [Batch::new(), Batch::new()],
        interrupt: None,
        worker: Some(handle),
    };
    let error = input.poll(|_| panic!("unexpected audio")).unwrap_err();
    assert_eq!(error.kind(), io::ErrorKind::BrokenPipe);
    assert_eq!(error.to_string(), "audio disconnected");
    input.shutdown().unwrap();
}

#[test]
fn stopped_dispatch_rejects_pending_packets_even_at_an_expired_deadline() {
    let pending = Arc::new(Pending::new());
    for batch in &mut pending.queue.lock().unwrap().pair {
        batch.append(0, &[0; 8]).unwrap();
    }
    let worker = pending.clone();
    let (tx, rx) = mpsc::channel();
    let handle = thread::spawn(move || {
        drop(EndDispatch::new(&worker));
        tx.send(()).unwrap();
        Err(io::Error::other("native poll failed"))
    });
    rx.recv().unwrap();
    assert!(pending.stop.load(Ordering::Acquire));
    let mut input = DualInput {
        pending,
        local: [Batch::new(), Batch::new()],
        interrupt: None,
        worker: Some(handle),
    };
    let error = input
        .poll_until(Some(Instant::now()), |_| panic!("stale packet"))
        .unwrap_err();
    assert_eq!(error.to_string(), "native poll failed");
    assert!(input.worker.is_none());
    input.shutdown().unwrap();
}

#[test]
fn finished_worker_failure_precedes_every_immediate_queue_gate() {
    use super::{AudioFailure, GapReasons};
    use Endpoint::Microphone;
    for skip in [
        Some(RefreshSkip::Busy),
        Some(RefreshSkip::NoNeededPackets),
        Some(RefreshSkip::Marked(Microphone)),
        Some(RefreshSkip::Timestamp(Microphone)),
        Some(RefreshSkip::Limit(Microphone)),
        None,
    ] {
        let pending = Arc::new(Pending::new());
        let worker = pending.clone();
        let handle = thread::spawn(move || {
            drop(EndDispatch::new(&worker));
            Err(io::Error::other(AudioFailure::FixedMicrophone))
        });
        let start = Instant::now();
        while !handle.is_finished() {
            assert!(start.elapsed() < Duration::from_secs(3));
            thread::yield_now();
        }
        let mut input = DualInput {
            pending: pending.clone(),
            local: [Batch::new(), Batch::new()],
            interrupt: None,
            worker: Some(handle),
        };
        let mut queue = pending.queue.lock().unwrap();
        queue.pair[0].append(0, &[0; 8]).unwrap();
        let mic = &mut queue.pair[1];
        if skip == Some(RefreshSkip::Marked(Microphone)) {
            mic.gap.insert(GapReasons::ROUTE);
        }
        let first = u64::from(skip == Some(RefreshSkip::Timestamp(Microphone)));
        let needed = skip != Some(RefreshSkip::NoNeededPackets);
        if needed {
            mic.append(first, &[0; 16]).unwrap();
        }
        let end = if skip == Some(RefreshSkip::Limit(Microphone)) {
            1
        } else {
            2
        };
        let held = (skip == Some(RefreshSkip::Busy)).then_some(queue);
        let error = input
            .try_poll_staggered_observed([0..1, 0..end], [false, true], [0..0, 0..0], true, |_| {
                panic!("stale audio")
            })
            .unwrap_err();
        drop(held);
        assert!(matches!(
            AudioFailure::from_error(&error),
            Some(AudioFailure::FixedMicrophone)
        ));
        assert!(input.worker.is_none());
        let queue = pending.queue.lock().unwrap();
        assert_eq!(queue.pair[0].packet_count(), 1);
        assert_eq!(queue.pair[1].packet_count(), u16::from(needed));
        assert!(queue.consumer.iter().all(|c| c.poll.is_none()));
        drop(queue);
        assert!(input.shutdown_with_pending().unwrap().is_none());
    }
}

#[test]
fn immediate_skip_does_not_join_a_worker_still_in_teardown() {
    let (release, wait) = mpsc::channel();
    let mut input = DualInput {
        pending: Arc::new(Pending::new()),
        local: [Batch::new(), Batch::new()],
        interrupt: None,
        worker: Some(thread::spawn(move || {
            wait.recv_timeout(Duration::from_secs(3)).unwrap();
            Ok(())
        })),
    };
    input.pending.stop.store(true, Ordering::Release);
    // The worker cannot exit until the caller finishes the refresh.
    let result = input
        .try_poll_contiguous_detailed([0..480, 0..480], [true; 2], |_| {
            panic!("unexpected delivery")
        })
        .unwrap();
    assert!(matches!(
        result,
        RefreshResult::Skipped(RefreshSkip::NoNeededPackets)
    ));
    release.send(()).unwrap();
    input.shutdown().unwrap();
}

#[test]
fn private_queue_probe_counts_only_complete_extensions_without_consuming() {
    let input = DualInput {
        pending: Arc::new(Pending::new()),
        local: [Batch::new(), Batch::new()],
        interrupt: None,
        worker: None,
    };
    let probe = || input.probe_queued_extension([10..13, 20..22]);
    assert_eq!(probe().unwrap(), Some([0, 0]));
    {
        let mut queue = input.pending.queue.lock().unwrap();
        queue.pair[0].append(10, &[0; 16]).unwrap();
        queue.pair[0].append(12, &[0; 8]).unwrap();
        queue.pair[1].append(20, &[0; 8]).unwrap();
        assert!(probe().unwrap().is_none());
    }
    assert_eq!(probe().unwrap(), Some([3, 1]));
    assert_eq!(probe().unwrap(), Some([3, 1]));
    let mut queue = input.pending.queue.lock().unwrap();
    assert!(queue.consumer.iter().all(|c| c.poll.is_none()));
    queue.pair[1].append(22, &[0; 8]).unwrap();
    drop(queue);
    let error = probe().unwrap_err();
    let rejection = error
        .get_ref()
        .unwrap()
        .downcast_ref::<QueueRejection>()
        .unwrap();
    assert_eq!(rejection.cycles, Some([20, 22]));
    assert_eq!(rejection.peer, "contiguous System frames=3");
    assert!(rejection.peer_cycles.is_none());
    assert_eq!(format!("{rejection:?}"), rejection.to_string());
    assert!(!rejection.to_string().contains("[20, 22]"));
    let detail = error.to_string();
    assert!(
        detail.contains("Timestamp(Microphone) packet=2 expected=1 actual=2 frames=1 reasons=none")
    );
    assert!(detail.contains("cycle_delta=2 tick_frames=unknown"));
    assert!(detail.ends_with("runnable_ns=unknown"));
    assert_eq!(probe().unwrap_err().to_string(), detail);
    input.pending.queue.lock().unwrap().pair[0]
        .append(15, &[0; 8])
        .unwrap();
    let error = probe().unwrap_err();
    let both = error
        .get_ref()
        .unwrap()
        .downcast_ref::<QueueRejection>()
        .unwrap();
    assert!(
        both.to_string()
            .contains("Timestamp(System) packet=3 expected=3 actual=5")
    );
    assert_eq!(both.cycles, Some([12, 15]));
    assert_eq!(both.peer, detail);
    assert_eq!(both.peer_cycles, Some([20, 22]));
    let queue = input.pending.queue.lock().unwrap();
    assert_eq!(queue.pair.each_ref().map(Batch::packet_count), [3, 2]);
    assert!(queue.consumer.iter().all(|c| c.poll.is_none()));
}

#[test]
fn first_marked_packet_reports_relative_overlap_and_only_matching_scheduler_deltas() {
    let input = DualInput {
        pending: Arc::new(Pending::new()),
        local: [Batch::new(), Batch::new()],
        interrupt: None,
        worker: None,
    };
    let now = Instant::now();
    let mut prior = Batch::new();
    prior.append(100, &[0; 16]).unwrap();
    prior.mark_scheduler(DispatchSample::mock(now, [10, 20, 1]));
    let mut anchors = [None, None];
    prior.drain(Endpoint::System, &mut |p| anchors[0] = Some((&p).into()));
    {
        let mut queue = input.pending.queue.lock().unwrap();
        let batch = &mut queue.pair[0];
        batch.gap.insert(super::GapReasons::HEADER);
        batch.gap.insert(super::GapReasons::EMPTY_SIZED);
        batch.append(101, &[0; 24]).unwrap();
        batch.mark_scheduler(DispatchSample::mock(
            now + Duration::from_millis(5),
            [30, 95, 3],
        ));
    }
    let probe = |base| {
        input
            .probe_queued_extension_since([base..110, 0..10], &anchors)
            .unwrap_err()
            .to_string()
    };
    let detail = probe(102);
    assert!(detail.contains(
        "Marked(System) packet=1 expected=0 actual=-1 frames=3 reasons=header+empty_sized"
    ));
    assert!(detail.contains("cycle_delta=1 tick_frames=unknown"));
    assert!(detail.ends_with("elapsed_ns=5000000 runtime_ns=20 runnable_ns=75"));
    let unmatched = probe(103);
    assert!(unmatched.contains("actual=-2"));
    assert!(unmatched.contains("cycle_delta=unknown tick_frames=unknown dequeue_ns=unknown"));
    assert!(unmatched.ends_with("runnable_ns=unknown"));
}

#[cfg(test)]
fn idle_dual_input() -> DualInput {
    let (mut reader, writer) = io::pipe().unwrap();
    DualInput {
        pending: Arc::new(Pending::new()),
        local: [Batch::new(), Batch::new()],
        interrupt: Some(writer),
        worker: Some(thread::spawn(move || {
            io::Read::read(&mut reader, &mut [0])?;
            Ok(())
        })),
    }
}

#[test]
fn sized_empty_restart_obeys_both_windows_and_leaves_the_gap_intact() {
    use super::GapReasons;
    use Endpoint::{Microphone, System};
    let mut input = idle_dual_input();
    {
        let mut queue = input.pending.queue.lock().unwrap();
        let batch = &mut queue.pair[0];
        batch.gap.insert(GapReasons::EMPTY_SIZED);
        batch.append(81408, &[0; 512 * 8]).unwrap();
        batch.append(81920, &[0; 512 * 8]).unwrap();
        queue.pair[1].append(81408, &[0; 512 * 8]).unwrap();
    }
    let windows = [78336..83136, 81408..86208];
    let both = [true; 2];
    assert!(matches!(
        input
            .try_poll_contiguous_detailed(windows.clone(), both, |_| panic!())
            .unwrap(),
        RefreshResult::Skipped(RefreshSkip::Marked(System))
    ));
    for (end, needed, restart, expected) in [
        (83136, both, 81000..81408, RefreshSkip::Marked(System)),
        (
            83136,
            [false, true],
            81120..81600,
            RefreshSkip::Marked(System),
        ),
        (82431, both, 81120..81600, RefreshSkip::Limit(System)),
    ] {
        let result = input
            .try_poll_mix_detailed(
                [78336..end, windows[1].clone()],
                needed,
                [restart, 0..0],
                |_| panic!(),
            )
            .unwrap();
        assert!(matches!(result, RefreshResult::Skipped(r) if r == expected));
    }
    let mut packets = vec![];
    let result = input
        .try_poll_mix_detailed(windows, both, [81120..81600, 0..0], |p| {
            packets.push((p.endpoint, p.first_sample, p.discontinuity, p.samples.len()));
        })
        .unwrap();
    assert!(matches!(result, RefreshResult::Exchanged(t) if t.budget.is_zero()));
    assert_eq!(
        packets,
        [
            (System, 81408, true, 512),
            (System, 81920, false, 512),
            (Microphone, 81408, false, 512)
        ]
    );
    input.shutdown().unwrap();
}

#[test]
fn every_forward_empty_tail_survives_dispatch_and_clock_correction_exactly_once() {
    verify_forward_tails(true);
}

#[test]
fn every_unmarked_forward_tail_retains_its_original_clock_reset() {
    verify_forward_tails(false);
}

#[cfg(test)]
fn verify_forward_tails(marked: bool) {
    use super::GapReasons;
    use studio_core::audio::{ClockedInput, FRAMES};

    let source: Vec<_> = (0..512)
        .map(|n| {
            let sample = (n + 1) as f32 / 512.;
            [sample, -sample]
        })
        .collect();
    let pcm: Vec<u8> = source
        .iter()
        .flatten()
        .flat_map(|n| n.to_le_bytes())
        .collect();
    let mut input = idle_dual_input();
    let read = 81120..81600;
    for missing in 0..FRAMES {
        // The recorded 3072-frame jump has a 288-frame missing prefix in
        // this read. Sweep every possible split, retaining the same peer.
        let first = read.start + missing as u64;
        let mut system = ClockedInput::default();
        let mut mic = ClockedInput::default();
        system.push(77824, &source, false).unwrap();
        mic.push(read.start - 512, &source, false).unwrap();
        {
            let mut queue = input.pending.queue.lock().unwrap();
            if marked {
                queue.pair[0].gap.insert(GapReasons::EMPTY_SIZED);
            }
            queue.pair[0].append(first, &pcm).unwrap();
            queue.pair[1].append(read.start, &pcm).unwrap();
        }
        let result = input
            .try_poll_mix_detailed(
                [78336..83136, 81120..85920],
                [true; 2],
                [read.clone(), 81217..81600],
                |p| {
                    let target = match p.endpoint {
                        Endpoint::System => &mut system,
                        Endpoint::Microphone => &mut mic,
                    };
                    let reading = target
                        .push(p.first_sample, p.samples, p.discontinuity)
                        .unwrap();
                    assert_eq!(p.discontinuity, marked && p.endpoint == Endpoint::System);
                    assert_eq!(reading.reset, p.endpoint == Endpoint::System);
                },
            )
            .unwrap();
        assert!(matches!(result, RefreshResult::Exchanged(t) if t.budget.is_zero()));
        assert_eq!(system.first_skip(), Some(78336..first));
        assert_eq!(mic.first_skip(), None);
        let mut block = [[0.; 2]; FRAMES];
        assert_eq!(mic.read(read.start, &mut block), FRAMES);
        assert_eq!(block.as_slice(), &source[..FRAMES]);
        let mut played = Vec::new();
        for at in [read.start, read.end, read.end + FRAMES as u64] {
            let count = system.read(at, &mut block);
            if at == read.start {
                assert_eq!(count, FRAMES - missing);
                assert!(block[..missing].iter().all(|frame| *frame == [0.; 2]));
                played.extend_from_slice(&block[missing..]);
            } else {
                played.extend_from_slice(&block[..count]);
                assert!(block[count..].iter().all(|frame| *frame == [0.; 2]));
            }
        }
        assert_eq!(played, source);
        assert_eq!(system.late_frames().total(), 0);
    }
    input.shutdown().unwrap();
}

#[test]
fn empty_observation_is_scoped_to_one_checked_queue_and_lock_attempt() {
    let mut input = idle_dual_input();
    let pending = Arc::clone(&input.pending);
    let attempt = |input: &mut DualInput, trace| {
        input
            .try_poll_staggered_observed(
                [0..4800, 0..4800],
                [true, false],
                [97..480, 0..0],
                trace,
                |_| panic!(),
            )
            .unwrap()
    };
    // A queued microphone says nothing about the missing system input.
    let mut queue = pending.queue.lock().unwrap();
    queue.pair[1].append(0, &[0; 8]).unwrap();
    assert!(matches!(
        attempt(&mut input, true),
        (RefreshResult::Skipped(RefreshSkip::Busy), None)
    ));
    drop(queue);
    assert!(matches!(
        attempt(&mut input, false),
        (RefreshResult::Skipped(RefreshSkip::NoNeededPackets), None)
    ));
    let before = Instant::now();
    let (result, check) = attempt(&mut input, true);
    let after = Instant::now();
    assert!(matches!(
        result,
        RefreshResult::Skipped(RefreshSkip::NoNeededPackets)
    ));
    let [start, observed, released] = check.unwrap();
    assert!(before <= start && start <= observed && observed <= released && released <= after);
    let mut queue = pending.queue.try_lock().unwrap();
    assert!(queue.consumer.iter().all(|c| c.poll.is_none()));
    assert_eq!(queue.pair[1].packet_count(), 1);
    queue.pair[0].append(50, &[0; 8]).unwrap();
    drop(queue);
    assert!(matches!(
        attempt(&mut input, true),
        (
            RefreshResult::Skipped(RefreshSkip::Timestamp(Endpoint::System)),
            None
        )
    ));
    let mut count = 0;
    let (result, check) = input
        .try_poll_staggered_observed(
            [50..4800, 0..4800],
            [true, false],
            [147..480, 0..0],
            true,
            |_| count += 1,
        )
        .unwrap();
    assert!(matches!(result, RefreshResult::Exchanged(_)));
    assert_eq!((count, check), (2, None));
    input.shutdown().unwrap();
}

#[test]
fn staggered_inputs_preserve_both_real_gaps_and_remove_only_late_silence() {
    use studio_core::audio::{ClockedInput, FRAMES};
    // Reproduce packets 296 and 287 of the private graph. Mirror the
    // channels and include both possible boundaries of the following read.
    for early in 0..2 {
        let later = 1 - early;
        for delay in [480, 512, 959] {
            let mut input = idle_dual_input();
            let mut clocks = [ClockedInput::default(), ClockedInput::default()];
            let mut blocks = [[[0.; 2]; FRAMES]; 2];
            let samples = [[[0.25, -0.75]; 512], [[-0.5, 0.5]; 512]];
            let mut stamps = [153600; 2];
            stamps[later] += delay;
            let mut batches = [Batch::new(), Batch::new()];
            for i in 0..2 {
                clocks[i].push(152576, &samples[i], false).unwrap();
                clocks[i].read(152640, &mut blocks[i]);
                clocks[i].read(153120, &mut blocks[i]);
                let bytes: Vec<_> = samples[i]
                    .iter()
                    .flatten()
                    .flat_map(|x| x.to_le_bytes())
                    .collect();
                batches[i].append(stamps[i], &bytes).unwrap();
            }
            let deferred = [Endpoint::System, Endpoint::Microphone][later];
            let pending_dispatch = {
                let mut q = input.pending.queue.lock().unwrap();
                q.publish(batches.each_mut(), None).unwrap();
                q.pair[later].dispatch_range().unwrap()
            };
            let mut delivered = Vec::new();
            for (step, first) in [153600, 154080].into_iter().enumerate() {
                let mut windows = [153088..157888, 153088..157888];
                let mut ranges = [first..first + 480, first..first + 480];
                if step == 1 {
                    windows[early] = 154112..158880;
                    ranges[early].start = 154209;
                }
                let result = input
                    .try_poll_staggered_detailed(windows, [true; 2], ranges, |packet| {
                        let i = usize::from(packet.endpoint == Endpoint::Microphone);
                        assert!(!packet.discontinuity);
                        assert_eq!(packet.samples, &samples[i]);
                        assert!(
                            clocks[i]
                                .push(packet.first_sample, packet.samples, false)
                                .unwrap()
                                .reset
                        );
                        delivered.push(i);
                    })
                    .unwrap();
                let RefreshResult::Exchanged(timing) = result else {
                    panic!("expected exchange")
                };
                assert_eq!(timing.deferred, (step == 0).then_some(deferred));
                assert!(timing.wait.is_zero() && timing.budget.is_zero());
                if step == 0 {
                    let q = input.pending.queue.lock().unwrap();
                    assert_eq!(q.pair[later].dispatch_range(), Some(pending_dispatch));
                    assert!(q.consumer[later].poll.is_none() && q.consumer[later].take.is_none());
                    assert!(q.consumer[early].take.is_some());
                }
                let counts =
                    std::array::from_fn::<_, 2, _>(|i| clocks[i].read(first, &mut blocks[i]));
                if step == 0 {
                    assert_eq!(counts[early], 480);
                    assert_eq!(counts[later], 0);
                    assert_eq!(&blocks[early], &samples[early][..480]);
                    assert_eq!(blocks[later], [[0.; 2]; FRAMES]);
                } else {
                    let offset = (delay - 480) as usize;
                    assert_eq!(counts[early], 32);
                    assert_eq!(counts[later], 480 - offset);
                    assert_eq!(&blocks[early][..32], &samples[early][480..]);
                    assert_eq!(&blocks[later][offset..], &samples[later][..480 - offset]);
                    assert!(blocks[later][..offset].iter().all(|s| *s == [0.; 2]));
                }
            }
            assert_eq!(delivered, [early, later]);
            for i in 0..2 {
                assert_eq!(clocks[i].first_skip(), Some(153088..stamps[i]));
                assert_eq!(clocks[i].late_frames().total(), 0);
            }
            input.shutdown().unwrap();
        }
    }
}

#[test]
fn deferred_queue_retains_dispatch_age_and_order_across_append_and_overflow() {
    for later in 0..2 {
        let earlier = 1 - later;
        let mut input = idle_dual_input();
        let mut batches = [Batch::new(), Batch::new()];
        let endpoint = [Endpoint::System, Endpoint::Microphone][later];
        let previous = Instant::now() - Duration::from_secs(1);
        let original = {
            let mut q = input.pending.queue.lock().unwrap();
            q.consumer[later].poll = Some(previous);
            q.consumer[later].take = Some(previous);
            batches[later].append(154112, &[0; 512 * 8]).unwrap();
            batches[earlier].append(153600, &[0; 512 * 8]).unwrap();
            q.publish(batches.each_mut(), None).unwrap();
            q.pair[later].dispatch_range().unwrap().0
        };
        let result = input
            .try_poll_staggered_detailed(
                [153088..157888, 153088..157888],
                [true; 2],
                [153600..154080, 153600..154080],
                |p| assert_ne!(p.endpoint, endpoint),
            )
            .unwrap();
        assert!(matches!(result, RefreshResult::Exchanged(t) if t.deferred == Some(endpoint)));
        {
            let mut q = input.pending.queue.lock().unwrap();
            assert_eq!(q.consumer[later].poll, Some(previous));
            assert_eq!(q.consumer[later].take, Some(previous));
            batches[later]
                .append(154624, &vec![0; (9600 - 512) * 8])
                .unwrap();
            q.publish(batches.each_mut(), None).unwrap();
            batches[later].append(163712, &[0; 8]).unwrap();
            q.publish(batches.each_mut(), None).unwrap_err();
            let timing = q.overflow.unwrap();
            assert_eq!(timing.overflow.endpoint, endpoint);
            assert_eq!(timing.overflow.queued_frames, 9600);
            assert_eq!(timing.overflow.queued_packets, 2);
            assert_eq!(
                timing.since_poll,
                Some(timing.oldest + (original - previous))
            );
            assert_eq!(timing.since_take, timing.since_poll);
            assert!(timing.oldest >= timing.newest);
            let held = q.pair[later].pending_packets();
            assert_eq!(held[0].dispatch, original);
            assert_eq!((held[0].first_sample, held[0].frames), (154112, 512));
            assert_eq!((held[1].first_sample, held[1].frames), (154624, 9088));
        }
        input.shutdown().unwrap();
    }
}

#[test]
fn staggered_poll_never_advances_an_unverified_batch() {
    use super::GapReasons;
    for case in 0..10 {
        let mut input = idle_dual_input();
        let mut needed = [true; 2];
        let mut ranges = [153600..154080, 153600..154080];
        {
            let mut q = input.pending.queue.lock().unwrap();
            if case == 0 {
                q.pair[0].gap.insert(GapReasons::EMPTY_SIZED);
            }
            if case == 1 {
                q.pair[1].gap.insert(GapReasons::ROUTE);
            }
            let early = match case {
                2 => 153599,
                3 => 154080,
                _ => 153600,
            };
            q.pair[0].append(early, &[0; 8]).unwrap();
            q.pair[1]
                .append(if case == 4 { 157888 } else { 154112 }, &[0; 8])
                .unwrap();
            if case == 5 {
                q.pair[0].append(153602, &[0; 8]).unwrap();
            }
            if case == 6 {
                q.pair[1].append(154114, &[0; 8]).unwrap();
            }
            if case == 7 {
                needed[1] = false;
            }
            if case == 8 {
                ranges[1].end -= 1;
            }
            if case == 9 {
                ranges[0] = 154080..154080;
            }
        }
        let result = input
            .try_poll_staggered_detailed(
                [153088..157888, 153088..157888],
                needed,
                ranges,
                |_| panic!(),
            )
            .unwrap();
        assert!(matches!(result, RefreshResult::Skipped(_)));
        assert!(
            input
                .pending
                .queue
                .lock()
                .unwrap()
                .consumer
                .iter()
                .all(|c| c.poll.is_none())
        );
        let mut count = 0;
        input.poll(|_| count += 1).unwrap();
        assert_eq!(count, if matches!(case, 5 | 6) { 3 } else { 2 });
        input.shutdown().unwrap();
    }
}

#[test]
fn unmarked_jump_cannot_bypass_the_read_end_or_a_second_gap() {
    use Endpoint::{Microphone, System};
    for (first, next, peer, rejected) in [
        (317951, 318463, 317952, System),
        (318048, 318560, 317952, System),
        (318720, 319232, 317952, System),
        (318464, 318977, 317952, System),
        (318464, 318976, 318720, Microphone),
    ] {
        let mut input = idle_dual_input();
        {
            let mut q = input.pending.queue.lock().unwrap();
            q.pair[0].append(first, &[0; 512 * 8]).unwrap();
            q.pair[0].append(next, &[0; 8]).unwrap();
            q.pair[1].append(peer, &[0; 8]).unwrap();
        }
        let result = input
            .try_poll_mix_detailed(
                [317952..322752, 317952..322752],
                [true; 2],
                [318240..318720, 318240..318720],
                |_| panic!(),
            )
            .unwrap();
        assert!(
            matches!(result, RefreshResult::Skipped(RefreshSkip::Timestamp(e)) if e == rejected)
        );
        let mut stamps = vec![];
        input.poll(|p| stamps.push(p.first_sample)).unwrap();
        assert_eq!(stamps, [first, next, peer]);
        input.shutdown().unwrap();
    }
}

#[test]
fn sized_empty_restart_never_admits_a_rewind_extra_marker_or_unsafe_peer() {
    use super::GapReasons;
    use Endpoint::{Microphone, System};
    for (start, additional, second, peer, rejected) in [
        (99, false, false, false, System),
        (100, false, false, false, System),
        (250, true, false, false, System),
        (250, false, true, false, System),
        (250, false, false, true, Microphone),
    ] {
        let mut input = idle_dual_input();
        {
            let mut q = input.pending.queue.lock().unwrap();
            q.pair[0].gap.insert(GapReasons::EMPTY_SIZED);
            if additional {
                q.pair[0].gap.insert(GapReasons::ROUTE);
            }
            q.pair[0].append(start, &[0; 8]).unwrap();
            if second {
                q.pair[0].gap.insert(GapReasons::EMPTY_SIZED);
            }
            q.pair[0].append(start + 1, &[0; 8]).unwrap();
            if peer {
                q.pair[1].gap.insert(GapReasons::HEADER);
            }
            q.pair[1].append(100, &[0; 8]).unwrap();
        }
        let result = input
            .try_poll_mix_detailed(
                [100..1000, 100..1000],
                [true; 2],
                [0..480, 0..480],
                |_| panic!(),
            )
            .unwrap();
        assert!(matches!(result, RefreshResult::Skipped(RefreshSkip::Marked(e)) if e == rejected));
        let mut packets = vec![];
        input
            .poll(|p| packets.push((p.endpoint, p.first_sample)))
            .unwrap();
        assert_eq!(
            packets,
            [(System, start), (System, start + 1), (Microphone, 100)]
        );
        input.shutdown().unwrap();
    }
}

#[test]
fn second_packet_gap_defers_both_routes_even_when_the_first_packet_covers_the_read() {
    use Endpoint::{Microphone, System};
    for gap in [None, Some(System), Some(Microphone)] {
        let mut input = idle_dual_input();
        let mut expected = vec![];
        {
            let mut queue = input.pending.queue.lock().unwrap();
            for (batch, route) in queue.pair.iter_mut().zip([System, Microphone]) {
                for at in [0, if gap == Some(route) { 1024 } else { 512 }] {
                    batch.append(at, &[0; 512 * 8]).unwrap();
                    expected.push((route, at, 512));
                }
            }
        }
        // Only the last 100 system frames are pending. Both batches must
        // still be continuous, including the microphone's second packet.
        let mut packets = vec![];
        let result = input
            .try_poll_contiguous_detailed([0..2048, 0..2048], [true, false], |p| {
                packets.push((p.endpoint, p.first_sample, p.samples.len()));
            })
            .unwrap();
        if let Some(route) = gap {
            assert!(
                matches!(result, RefreshResult::Skipped(RefreshSkip::Timestamp(r)) if r == route)
            );
            assert!(packets.is_empty());
            input
                .poll(|p| packets.push((p.endpoint, p.first_sample, p.samples.len())))
                .unwrap();
        } else {
            assert!(matches!(result, RefreshResult::Exchanged(_)));
        }
        assert_eq!(packets, expected);
        input.shutdown().unwrap();
    }
}

#[test]
fn early_exchange_skips_busy_unneeded_or_discontinuous_batches_without_a_partial_take() {
    let mut input = idle_dual_input();
    let pending = input.pending.clone();
    let mut packets = vec![];
    let mut run = |windows, needed| {
        input
            .try_poll_contiguous_detailed(windows, needed, |p| {
                packets.push((p.first_sample, p.samples.len()));
            })
            .unwrap()
    };
    let skipped = |result| match result {
        RefreshResult::Skipped(reason) => reason,
        RefreshResult::Exchanged(_) => panic!("a blocked queue was taken"),
    };
    let needed = [true, false];
    let windows = [100..103, 200..202];
    assert_eq!(
        skipped(run(windows.clone(), needed)),
        RefreshSkip::NoNeededPackets
    );
    {
        let mut guard = pending.queue.lock().unwrap();
        guard.pair[0].append(100, &[0; 16]).unwrap();
        guard.pair[0].append(102, &[0; 8]).unwrap();
        assert_eq!(skipped(run(windows.clone(), needed)), RefreshSkip::Busy);
    }
    assert_eq!(
        skipped(run(windows.clone(), [false, true])),
        RefreshSkip::NoNeededPackets
    );
    assert_eq!(
        skipped(run([100..102, 200..202], needed)),
        RefreshSkip::Limit(Endpoint::System)
    );
    assert_eq!(
        skipped(run([99..103, 200..202], needed)),
        RefreshSkip::Timestamp(Endpoint::System)
    );
    pending.queue.lock().unwrap().pair[1]
        .append(201, &[0; 8])
        .unwrap();
    assert_eq!(
        skipped(run(windows.clone(), needed)),
        RefreshSkip::Timestamp(Endpoint::Microphone)
    );
    assert!(
        pending
            .queue
            .lock()
            .unwrap()
            .consumer
            .iter()
            .all(|c| c.poll.is_none())
    );
    let timing = run([100..103, 201..202], needed).timing().unwrap();
    assert!(timing.budget.is_zero() && timing.wait.is_zero());
    assert_eq!(packets, [(100, 2), (102, 1), (201, 1)]);
    // Even a contiguous stamp is insufficient if the stream signalled a gap.
    let mut batch = Batch::new();
    batch.gap.insert(super::GapReasons::HEADER);
    batch.append(1, &[0; 8]).unwrap();
    assert_eq!(
        batch.check_extension(1..2, Endpoint::System),
        Err((RefreshSkip::Marked(Endpoint::System), 0))
    );
    let mut batch = Batch::new();
    batch.append(1, &[0; 8]).unwrap();
    batch.append(3, &[0; 8]).unwrap();
    assert_eq!(
        batch.check_extension(1..4, Endpoint::Microphone),
        Err((RefreshSkip::Timestamp(Endpoint::Microphone), 1))
    );
    input.shutdown().unwrap();
}

#[test]
fn clean_join_includes_the_last_transfer_but_not_an_earlier_exchange_or_preview() {
    let pending = Arc::new(Pending::new());
    pending.queue.lock().unwrap().pair[1]
        .append(5, &[0; 16])
        .unwrap();
    pending.reset_timeline();
    let mut local = [Batch::new(), Batch::new()];
    let mut native = [Batch::new(), Batch::new()];
    let [system, mic] = &mut native;
    system.append(10, &[0; 8]).unwrap();
    let mut queue = pending.queue.lock().unwrap();
    queue.publish([system, mic], None).unwrap();
    queue.exchange(&mut local, Instant::now());
    system.append(100, &[0; 16]).unwrap();
    queue.publish([system, mic], None).unwrap();
    drop(queue);
    let (mut reader, writer) = io::pipe().unwrap();
    let worker = pending.clone();
    let handle = thread::spawn(move || {
        // Simulate a native poll in flight when shutdown closes the writer.
        assert_eq!(io::Read::read(&mut reader, &mut [0])?, 0);
        let [system, mic] = &mut native;
        system.append(99, &[0; 24]).unwrap();
        mic.append(110, &[0; 8]).unwrap();
        worker.queue.lock().unwrap().publish([system, mic], None)?;
        Ok(())
    });
    let mut input = DualInput {
        pending,
        local,
        worker: Some(handle),
        interrupt: Some(writer),
    };
    let [system, mic] = input.shutdown_with_pending().unwrap().unwrap();
    assert_eq!(system.len(), 2);
    assert_eq!(mic.len(), 1);
    assert_eq!((system[0].first_sample, system[0].frames), (100, 2));
    assert_eq!((system[1].first_sample, system[1].frames), (99, 3));
    assert_eq!((mic[0].first_sample, mic[0].frames), (110, 1));
    assert!(system[0].dispatch <= system[1].dispatch);
    assert_eq!(system[1].dispatch, mic[0].dispatch);
    assert!(input.shutdown_with_pending().unwrap().is_none());
}

#[test]
fn failed_join_never_reports_a_partial_queue_snapshot() {
    let mut input = DualInput {
        pending: Arc::new(Pending::new()),
        local: [Batch::new(), Batch::new()],
        interrupt: None,
        worker: Some(thread::spawn(|| {
            Err(io::Error::from(io::ErrorKind::BrokenPipe))
        })),
    };
    input.pending.queue.lock().unwrap().pair[0]
        .append(0, &[0; 8])
        .unwrap();
    assert_eq!(
        input.shutdown_with_pending().unwrap_err().kind(),
        io::ErrorKind::BrokenPipe
    );
    assert!(input.shutdown_with_pending().unwrap().is_none());
}

#[test]
fn closing_stop_pipe_wakes_an_idle_native_loop_and_shutdown_is_idempotent() {
    let (reader, writer) = io::pipe().unwrap();
    let (entered, wait) = mpsc::channel();
    let worker = thread::spawn(move || {
        let main = pipewire::main_loop::MainLoopRc::new(None).map_err(io::Error::other)?;
        let _wake = attach_stop(&main, reader);
        let poll = |d| main.loop_().iterate(pipewire::loop_::Timeout::Finite(d));
        assert_eq!(poll(Duration::ZERO), 0);
        entered.send(()).unwrap();
        // Check an actual fd dispatch, not an elapsed-time threshold.
        assert!(poll(Duration::from_secs(2)) > 0);
        Ok(())
    });
    let mut input = DualInput {
        pending: Arc::new(Pending::new()),
        local: [Batch::new(), Batch::new()],
        interrupt: Some(writer),
        worker: Some(worker),
    };
    wait.recv().unwrap();
    input.shutdown().unwrap();
    assert!(input.interrupt.is_none());
    input.shutdown().unwrap();
}

#[test]
fn shutdown_reports_a_late_audio_failure_and_joins_only_once() {
    let mut input = DualInput {
        pending: Arc::new(Pending::new()),
        local: [Batch::new(), Batch::new()],
        interrupt: None,
        worker: Some(thread::spawn(|| {
            Err(io::Error::from(io::ErrorKind::BrokenPipe))
        })),
    };
    assert_eq!(
        input.shutdown().unwrap_err().kind(),
        io::ErrorKind::BrokenPipe
    );
    assert!(input.pending.stop.load(Ordering::Acquire));
    input.shutdown().unwrap();
}

#[test]
fn empty_polls_share_the_last_data_baseline_and_stop_at_reset_or_resumption() {
    let pending = Pending::new();
    let mut queue = pending.queue.lock().unwrap();
    let mut system = Batch::new();
    let mut mic = Batch::new();
    let start = Instant::now();
    let sample = |n| {
        Some(DispatchSample::mock(
            start + Duration::from_millis(n),
            [n, 2 * n, n],
        ))
    };
    let mut publish = |queue: &mut Queue, n| {
        mic.append(n, &[0; 8]).unwrap();
        queue.publish([&mut system, &mut mic], sample(n)).unwrap();
    };
    publish(&mut queue, 1);
    queue.empty_poll(sample(11), true, 0);
    queue.empty_poll(sample(21), false, 0);
    assert_eq!(queue.empty.count, 2);
    let delta = queue.empty.scheduler.unwrap();
    assert_eq!(delta.elapsed, Duration::from_millis(20));
    assert_eq!(delta.runnable_wait_ns, 40);
    queue.empty_poll(None, false, -4);
    assert_eq!(queue.empty.count, 3);
    assert_eq!(queue.empty.counts(), Some([1, 1, 1, 0]));
    assert!(queue.empty.scheduler.is_none());
    publish(&mut queue, 35);
    assert_eq!(queue.empty.count, 0);
    queue.empty_poll(sample(45), false, 3);
    assert_eq!(queue.empty.scheduler.unwrap().runtime_ns, 10);
    assert_eq!(queue.empty.counts(), Some([0, 0, 0, 1]));
    queue.reset();
    queue.empty_poll(sample(55), false, 0);
    queue.empty_poll(sample(75), true, 1);
    assert_eq!(queue.empty.counts(), Some([1, 1, 0, 0]));
    assert_eq!(queue.empty.count, 2);
    assert!(queue.empty.scheduler.is_none());
}

#[test]
fn empty_poll_overflow_does_not_relabel_timeouts_as_descriptor_wakes() {
    let mut empty = EmptyPolls::default();
    empty.outcomes.record(true, -4);
    assert_eq!(empty.counts(), None);
    empty.count = 1;
    assert_eq!(empty.counts(), Some([1, 0, 0, 0]));
    for _ in 0..=u16::MAX {
        empty.count += 1;
        empty.outcomes.record(false, 0);
    }
    assert_eq!(empty.counts(), None);
}

#[test]
fn native_poll_outcomes_outlive_incomplete_scheduler_history() {
    let mut history = DispatchHistory::with_limit(4);
    let start = Instant::now();
    for (i, (data, fds)) in [(false, 0), (false, -4), (false, 2), (true, 1)]
        .into_iter()
        .enumerate()
    {
        history.activity.record(data, fds);
        let n = i as u64;
        history.record(Some(DispatchSample::mock(
            start + Duration::from_millis(n),
            [n; 3],
        )));
    }
    assert_eq!(
        history.activity(),
        PollActivity {
            data: 1,
            timeout: 1,
            interrupted: 1,
            other: 1
        }
    );
    assert_eq!(history.scheduler_total().unwrap().runtime_ns, 3);
    history.activity.record(false, 0);
    history.record(Some(DispatchSample::mock(
        start + Duration::from_millis(4),
        [4; 3],
    )));
    assert_eq!(history.scheduler_total(), None);
    history.record(None);
    assert_eq!(history.activity().timeout, 2);
    assert_eq!(history.scheduler_total(), None);
}

#[test]
fn scheduler_history_is_opt_in_and_stops_at_the_attempt_boundary() {
    let mut input = DualInput {
        pending: Arc::new(Pending::new()),
        local: [Batch::new(), Batch::new()],
        interrupt: None,
        worker: Some(thread::spawn(|| Ok(()))),
    };
    input.trace_scheduler();
    assert!(input.pending.queue.lock().unwrap().history.is_none());
    input.trace_scheduler_history();
    assert!(input.take_scheduler_history().is_none());
    input.stop_scheduler_trace();
    input.reset_timeline();
    assert!(input.pending.queue.lock().unwrap().history.is_none());
    assert!(!input.pending.trace_scheduler.load(Ordering::Relaxed));
    input.trace_scheduler_history();
    assert!(input.pending.trace_scheduler.load(Ordering::Relaxed));
    input.shutdown().unwrap();
    assert!(input.take_scheduler_history().is_some());
    assert!(input.take_scheduler_history().is_none());
}

#[test]
fn extended_probe_history_covers_early_samples_and_evicts_without_growing() {
    let mut input = DualInput {
        pending: Arc::new(Pending::new()),
        local: [Batch::new(), Batch::new()],
        interrupt: None,
        worker: None,
    };
    input.trace_scheduler_probe();
    let mut history = input.take_scheduler_history().unwrap();
    let epoch = Instant::now();
    let capacity = history.recent.capacity();
    let last = DispatchHistory::PROBE_LIMIT as u64;
    for i in 0..=last {
        history.record(Some(DispatchSample::mock(
            epoch + Duration::from_millis(i),
            [i; 3],
        )));
        if i == last - 1 {
            assert_eq!(history.recent.front().unwrap().at, epoch);
        }
    }
    assert_eq!(history.recent.len(), 4096);
    assert_eq!(history.recent.capacity(), capacity);
    assert_eq!(
        history.recent.front().unwrap().at,
        epoch + Duration::from_millis(1)
    );
    input.trace_scheduler_history();
    assert_eq!(input.take_scheduler_history().unwrap().limit, 512);
}

#[test]
fn scheduler_windows_use_only_actual_poll_edges() {
    let epoch = Instant::now();
    let at = |i| epoch + Duration::from_millis(i);
    let mut history = DispatchHistory::new();
    for i in 1..=5 {
        history.record(Some(DispatchSample::mock(at(i * 10), [i * 100, i * 7, i])));
    }
    let [inside, around] = history.windows(at(11), at(49));
    let (start, inner) = inside.unwrap();
    assert_eq!(start, at(20));
    assert_eq!(
        (inner.elapsed, inner.runnable_wait_ns),
        (Duration::from_millis(20), 14)
    );
    let (start, outer) = around.unwrap();
    assert_eq!(start, at(10));
    assert_eq!(
        (outer.elapsed, outer.runtime_ns),
        (Duration::from_millis(40), 400)
    );
    assert_eq!(history.windows(at(20), at(40)), [inside; 2]);
    assert!(history.windows(at(11), at(19))[0].is_none());
    assert!(history.windows(at(11), at(19))[1].is_some());
    assert!(history.windows(at(20), at(51))[1].is_none());
    assert_eq!(history.windows(at(20), at(20)), [None; 2]);
}

#[test]
fn scheduler_history_does_not_bridge_missing_samples_or_eviction() {
    let epoch = Instant::now();
    let at = |i| epoch + Duration::from_millis(i);
    let sample = |i, n| Some(DispatchSample::mock(at(i), [n; 3]));
    let mut history = DispatchHistory::new();
    let last = DispatchHistory::LIMIT as u64;
    for i in 0..=last {
        history.record(sample(i, i));
    }
    assert_eq!(history.recent.len(), DispatchHistory::LIMIT);
    let [inside, around] = history.windows(at(0), at(last));
    assert_eq!(inside.unwrap().0, at(1));
    assert!(around.is_none());
    history.record(sample(last + 1, 0));
    assert_eq!(history.windows(epoch, at(last + 1)), [None; 2]);
    history.record(sample(last + 2, 1));
    history.record(None);
    history.record(sample(last + 4, 3));
    assert_eq!(history.windows(epoch, at(last + 4)), [None; 2]);
}

#[test]
fn watched_scheduler_windows_wait_for_the_end_and_survive_eviction() {
    let epoch = Instant::now();
    let at = |i| epoch + Duration::from_millis(i);
    let sample = |i| Some(DispatchSample::mock(at(i), [i; 3]));
    let mut history = DispatchHistory::new();
    let watch = DispatchWatch::default();
    history.watch(watch.clone());
    watch.publish([
        Some((at(1), at(5))),
        Some((at(2), at(6))),
        Some((at(3), at(9))),
    ]);
    for i in [0, 2, 4] {
        history.record(sample(i));
    }
    assert!(history.windows(at(1), at(5))[1].is_none());
    let guard = watch.0.lock().unwrap();
    history.record(sample(6)); // no wait while the encoder owns the watch
    drop(guard);
    history.record(sample(8));
    history.record(sample(10));
    let early = history.windows(at(1), at(5));
    assert_eq!(early[0].unwrap().1.runnable_wait_ns, 2);
    assert_eq!(early[1].unwrap().1.runnable_wait_ns, 6);
    watch.publish([
        Some((at(1), at(5))),
        Some((at(8), at(12))),
        Some((at(3), at(9))),
    ]);
    for i in 11..=600 {
        history.record(sample(i));
    }
    assert_eq!(history.recent.len(), DispatchHistory::LIMIT);
    assert_eq!(history.windows(at(1), at(5)), early);
    assert_eq!(history.windows(at(2), at(6)), [None; 2]);
    assert_eq!(history.windows(at(8), at(12))[0].unwrap().1.runtime_ns, 4);
    assert_eq!(history.windows(at(3), at(9))[1].unwrap().1.runtime_ns, 8);
    assert_eq!(history.windows(at(3), at(10)), [None; 2]);
    history.record(None);
    assert_eq!(history.windows(at(1), at(5)), early);
}

#[test]
fn watched_scheduler_windows_never_join_different_runs() {
    let epoch = Instant::now();
    let at = |i| epoch + Duration::from_millis(i);
    let mut history = DispatchHistory::new();
    let watch = DispatchWatch::default();
    history.watch(watch.clone());
    watch.publish([Some((at(1), at(5))), None, None]);
    for i in [0, 2, 4, 6, 8] {
        history.record((i != 4).then(|| DispatchSample::mock(at(i), [i; 3])));
    }
    assert_eq!(history.windows(at(1), at(5)), [None; 2]);
}

#[test]
fn adjacent_publication_requires_ordered_boundaries_and_distinguishes_no_wake() {
    let start = Instant::now();
    let at = |ns| start + Duration::from_nanos(ns);
    let prior = DispatchSample::mock(at(1), [0; 3]);
    let timing = |number, unlocked, notified: Option<u64>| {
        DispatchSample {
            poll_number: number,
            poll_start: at(15),
            previous_publication: Some(Publication {
                transfers: Default::default(),
                unlocked: at(unlocked),
                notified: notified.map(at),
                #[cfg(feature = "linux-pipewire-verify")]
                notify_probe: None,
            }),
            ..DispatchSample::mock(at(20), [0; 3])
        }
        .poll_since(prior, at(3), at(17))
        .unwrap()
        .previous_publication
    };
    let measured = timing(1, 7, Some(11)).unwrap();
    assert_eq!(
        measured,
        PublicationTiming {
            transfers: Default::default(),
            transfer_and_unlock: Duration::from_nanos(4),
            notify: Some(Duration::from_nanos(4)),
            #[cfg(feature = "linux-pipewire-verify")]
            notify_probe: None,
            return_to_poll: Duration::from_nanos(4),
        }
    );
    assert_eq!(timing(1, 7, Some(7)).unwrap().notify, Some(Duration::ZERO));
    let skipped = timing(1, 7, None).unwrap();
    assert_eq!(skipped.notify, None);
    assert_eq!(skipped.return_to_poll, Duration::from_nanos(8));
    for (number, unlocked, notified) in [
        (2, 7, Some(11)),
        (1, 2, None),
        (1, 7, Some(6)),
        (1, 7, Some(16)),
        (1, 16, None),
    ] {
        assert_eq!(timing(number, unlocked, notified), None);
    }
}

#[test]
fn intermediate_time_excludes_endpoint_polls_and_caps_impossible_totals() {
    let origin = Instant::now();
    let at = |ns| origin + Duration::from_nanos(ns);
    let prior = DispatchSample {
        poll_number: 40,
        prior_poll_ns: 500,
        poll_start: at(1),
        ..DispatchSample::mock(at(11), [0; 3])
    };
    let timing = |number, total| {
        DispatchSample {
            poll_number: number,
            prior_poll_ns: total,
            poll_start: at(100),
            ..DispatchSample::mock(at(130), [0; 3])
        }
        .poll_since(prior, at(20), at(120))
        .unwrap()
        .intervening_time
    };
    assert_eq!(timing(41, 510), Some(Duration::ZERO));
    assert_eq!(timing(43, 580), Some(Duration::from_nanos(70)));
    assert_eq!(timing(43, 590), Some(Duration::from_nanos(80)));
    for invalid in [499, 509, 591, u64::MAX] {
        assert_eq!(timing(43, invalid), None);
    }
}

#[test]
fn poll_span_requires_ordered_unsaturated_iterations_and_exact_intervening_count() {
    let start = Instant::now();
    let key = |poll_number, us| DispatchKey {
        poll_number,
        at: start + Duration::from_micros(us),
    };
    let previous = key(7, 2);
    assert_eq!(key(8, 3).poll_span(previous, 0), Some([7, 8]));
    assert_eq!(key(10, 3).poll_span(previous, 2), Some([7, 10]));
    assert_eq!(key(10, 3).poll_span(previous, 1), None);
    assert_eq!(key(8, 2).poll_span(previous, 0), None);
    assert_eq!(key(7, 3).poll_span(previous, 0), None);
    assert_eq!(key(1, 3).poll_span(previous, u64::MAX), None);
    assert_eq!(key(1, 3).poll_span(key(0, 1), 0), None);
    assert_eq!(key(u64::MAX, 3).poll_span(key(u64::MAX - 1, 2), 0), None);
}

#[test]
fn native_poll_timing_splits_the_final_iteration_only_for_ordered_dispatches() {
    let start = Instant::now();
    let at = |us| start + Duration::from_micros(us);
    let prior = DispatchSample {
        poll_number: 10,
        ..DispatchSample::mock(at(1), [0; 3])
    };
    let next = DispatchSample {
        poll_request_ms: 12,
        poll_start: at(15),
        poll_number: 13,
        ..DispatchSample::mock(at(29), [0; 3])
    };
    let timing = next.poll_since(prior, at(3), at(26)).unwrap();
    assert_eq!(timing.poll_request_ms, 12);
    assert_eq!(timing.intervening_polls, 2);
    assert_eq!(timing.before_final_poll, Duration::from_micros(12));
    assert_eq!(timing.until_dequeue, Duration::from_micros(11));
    let adjacent = DispatchSample {
        poll_number: 11,
        ..next
    };
    let zero = adjacent.poll_since(prior, at(15), at(15)).unwrap();
    assert_eq!(zero.intervening_polls, 0);
    assert_eq!(zero.before_final_poll + zero.until_dequeue, Duration::ZERO);
    for (dispatch, dequeue) in [(0, 26), (16, 26), (3, 14), (3, 30)] {
        assert_eq!(next.poll_since(prior, at(dispatch), at(dequeue)), None);
    }
    for poll_number in [9, 10, u64::MAX] {
        let invalid = DispatchSample {
            poll_number,
            ..next
        };
        assert_eq!(invalid.poll_since(prior, at(3), at(26)), None);
    }
}

#[test]
fn native_poll_entry_must_belong_to_the_current_dispatch_before_dequeue() {
    let now = Instant::now();
    let at = |us| now + Duration::from_micros(us);
    let prior = DispatchSample::mock(now, [0; 3]);
    for (first_process, expected) in [
        (None, None),
        (Some(at(4)), None),
        (Some(at(5)), Some(0)),
        (Some(at(23)), Some(18)),
        (Some(at(25)), Some(20)),
        (Some(at(26)), None),
    ] {
        let next = DispatchSample {
            poll_number: 1,
            poll_start: at(5),
            first_process,
            ..DispatchSample::mock(at(30), [0; 3])
        };
        let poll = next.poll_since(prior, at(1), at(25)).unwrap();
        assert_eq!(
            poll.until_first_process,
            expected.map(Duration::from_micros)
        );
        assert_eq!(poll.until_dequeue, Duration::from_micros(20));
    }
}

#[cfg(all(
    test,
    any(feature = "linux-pipewire-verify", feature = "linux-wait-trace")
))]
#[test]
fn last_local_callback_requires_a_complete_list_and_bounded_lead() {
    let start = Instant::now();
    let mut polls = EarlierPolls::default();
    polls.finish_route(Some((0, start)), start);
    assert_eq!(polls.last_route_entry, None);
    polls.add(
        Some((Duration::ZERO, super::CallbackSkips::NO_BUFFER)),
        1,
        Some(Duration::ZERO),
        10,
        None,
    );
    polls.add(None, 0, Some(Duration::ZERO), 20, None);
    polls.finish_route(Some((0, start)), start + Duration::from_nanos(31));
    assert_eq!(polls.last_route_entry, Some((0, 31)));
    polls.add(
        Some((Duration::ZERO, Default::default())),
        1,
        Some(Duration::ZERO),
        10,
        None,
    );
    polls.finish_route(Some((0, start)), start + Duration::from_nanos(45));
    assert_eq!(polls.last_route_entry, Some((0, 45)));
    polls.finish_route(Some((2, start)), start);
    assert_eq!(polls.last_route_entry, None);
    polls.finish_route(None, start);
    assert_eq!(polls.last_route_entry, None);
    polls.finish_route(Some((0, start)), start + Duration::from_secs(5));
    assert_eq!(polls.last_route_entry, None);
    polls.finish_route(Some((0, start + Duration::from_nanos(1))), start);
    assert_eq!(polls.last_route_entry, None);
    polls.with_callback = 9;
    polls.finish_route(Some((0, start)), start);
    assert_eq!(polls.last_route_entry, None);
}

#[test]
fn callback_skips_keep_order_without_timeout_slots_or_partial_lists() {
    let mut totals = EarlierPolls::default();
    assert_eq!(totals.callback_skips(), None);
    for i in 0..9 {
        totals.add(None, 0, Some(Duration::ZERO), 0, None);
        let reason = if i == 0 {
            super::CallbackSkips::NO_BUFFER
        } else {
            Default::default()
        };
        let reason = reason.with_peer_pcm(i < 2);
        totals.add(
            Some((Duration::ZERO, reason)),
            0,
            Some(Duration::ZERO),
            0,
            None,
        );
        if i < 8 {
            let entries = totals.callback_skips().unwrap();
            assert_eq!(entries.len(), i + 1);
            assert_eq!(entries[0].to_string(), "no_buffer+peer_pcm");
            if i == 1 {
                assert_eq!(entries[i].to_string(), "peer_pcm");
            } else if i == 2 {
                assert_eq!(entries[i].to_string(), "peer_empty");
            }
            assert_eq!(entries[i], reason);
        }
    }
    assert_eq!(totals.callback_skips(), None);
    assert_eq!(totals.timeouts, 9);
    assert_eq!(totals.with_callback, 9);
}

#[cfg(feature = "linux-wait-trace")]
#[test]
fn ready_before_callback_requires_one_of_each_in_either_order() {
    let callback = Some((Duration::ZERO, Default::default()));
    for ready_first in [false, true] {
        let mut work = EarlierPolls::default();
        assert_eq!(work.ready_before_callback(), None);
        // A positive result with a callback is still a callback iteration.
        for first in [true, false] {
            let entry = if first == ready_first { None } else { callback };
            work.add(entry, 1, Some(Duration::ZERO), 1, None);
            assert_eq!(work.ready_before_callback(), (!first).then_some(ready_first));
        }
        work.add(None, 1, Some(Duration::ZERO), 1, None);
        assert_eq!(work.ready_before_callback(), None);
    }
    for result in [0, -4, 1] {
        let mut work = EarlierPolls::default();
        work.add(None, result, Some(Duration::ZERO), 1, None);
        work.add(None, 1, Some(Duration::ZERO), 1, None);
        assert_eq!(work.ready_before_callback(), None);
    }
}

#[cfg(feature = "linux-wait-trace")]
#[test]
fn callback_waits_keep_poll_order_and_require_complete_measurements() {
    let ns = Duration::from_nanos;
    let phase = |wait| NativePollPhases {
        wall_ns: [1, wait, 2],
        cpu_ns: None,
        wait_cpu_ns: None,
    };
    let mut work = EarlierPolls::default();
    let callback = Some((ns(10), Default::default()));
    assert_eq!(work.callback_waits_ns(), None);
    work.add(callback, 1, Some(ns(2)), 10, Some(phase(7)));
    work.add(None, 0, Some(ns(1)), 8, Some(phase(5)));
    work.add(callback, 1, Some(ns(3)), 10, Some(phase(0)));
    work.add(callback, 1, Some(ns(2)), 10, Some(phase(4)));
    assert_eq!(work.callback_waits_ns(), Some(&[7, 0, 4][..]));
    let mut missing = work;
    missing.add(callback, 1, Some(ns(1)), 10, None);
    assert_eq!(missing.callback_waits_ns(), None);
    for _ in 3..8 {
        work.add(callback, 1, Some(ns(1)), 10, Some(phase(1)));
    }
    assert_eq!(work.callback_waits_ns().unwrap().len(), 8);
    work.add(callback, 1, Some(ns(1)), 10, Some(phase(1)));
    assert_eq!(work.callback_waits_ns(), None);
}

#[test]
fn positive_returns_exclude_callbacks_timeouts_and_interruptions() {
    let ns = Duration::from_nanos;
    let mut polls = EarlierPolls::default();
    let phases = Some(NativePollPhases {
        wall_ns: [1, 7, 2],
        cpu_ns: None,
        wait_cpu_ns: None,
    });
    polls.add(Some((ns(1), Default::default())), 9, Some(ns(1)), 3, None);
    polls.add(None, 0, Some(ns(1)), 5, None);
    polls.add(None, -4, Some(ns(2)), 6, None);
    polls.add(None, 3, Some(ns(2)), 10, phases);
    polls.add(None, 1, Some(ns(4)), 11, phases);
    assert_eq!(polls.checked(5, Some(ns(35))), Some(polls));
    assert_eq!((polls.ready_polls, polls.max_ready), (2, 3));
    assert_eq!((polls.ready_ns, polls.ready_cpu_ns), (21, 6));
    assert_eq!(polls.ready_wait_ns(), Some(14));
    assert_eq!(polls.spa_wall_ns(), None);
    assert_eq!(polls.checked(5, Some(ns(30))), None);
    polls.add(None, 1, Some(ns(0)), 0, None);
    assert_eq!(polls.ready_wait_ns(), None);
    assert_eq!(polls.checked(6, Some(ns(35))), Some(polls));
}

#[test]
#[ignore = "requires a private PipeWire server without capture streams"]
fn core_replies_can_wake_the_loop_without_audio() {
    use std::{cell::Cell, rc::Rc};

    assert_eq!(
        std::env::var("PIPEWIRE_REMOTE").as_deref(),
        Ok("ruststudio-audio-test")
    );
    let main = pipewire::main_loop::MainLoopRc::new(None).unwrap();
    let context = pipewire::context::ContextRc::new(&main, None).unwrap();
    let core = context.connect_rc(None).unwrap();
    let failed = super::failure::CoreFailure::default();
    // Finish the handshake before counting any control replies.
    for round in 0..=3 {
        let done = Rc::new(Cell::new(false));
        let seen = done.clone();
        let sequence = core.sync(0).unwrap();
        let _events = core
            .add_listener_local()
            .done(move |id, seq| {
                if id == pipewire::core::PW_ID_CORE && seq == sequence {
                    seen.set(true);
                }
            })
            .register();
        let start = Instant::now();
        let result = loop {
            assert!(start.elapsed() < Duration::from_secs(3));
            let code = super::iterate(&main, &failed, Duration::from_millis(50)).unwrap();
            if done.get() {
                break code;
            }
        };
        if round > 0 {
            println!("core reply {round} iterate result {result}");
            assert!(result > 0);
        }
    }
}

#[test]
fn private_loop_can_wake_on_a_descriptor_without_audio() {
    let main = pipewire::main_loop::MainLoopRc::new(None).unwrap();
    let (reader, writer) = io::pipe().unwrap();
    let _source = attach_stop(&main, reader);
    let poll = |d| main.loop_().iterate(pipewire::loop_::Timeout::Finite(d));
    assert_eq!(poll(Duration::ZERO), 0);
    drop(writer);
    let result = poll(Duration::from_secs(1));
    assert!(result > 0);
    let mut polls = EarlierPolls::default();
    polls.add(None, result, Some(Duration::ZERO), 0, None);
    assert_eq!(polls.ready_polls, 1);
    assert_eq!(polls.max_ready, result);
    assert_eq!(polls.interrupted, 0);
}

#[test]
fn earlier_polls_partition_timeouts_and_callbacks_until_the_next_delivery() {
    let ns = Duration::from_nanos;
    let mut totals = EarlierPolls::default();
    assert_eq!(totals.checked(0, Some(ns(0))), Some(totals));
    totals.add(None, 0, Some(ns(2)), 2, None);
    totals.add(Some((ns(2), Default::default())), 0, Some(ns(3)), 3, None);
    totals.add(None, -4, Some(ns(0)), 0, None);
    totals.add(None, 1, Some(ns(1)), 1, None);
    assert_eq!(
        (totals.with_callback, totals.timeouts, totals.cpu_ns),
        (1, 1, 6)
    );
    assert_eq!((totals.callback_poll_cpu_ns, totals.timeout_cpu_ns), (3, 2));
    assert_eq!(totals.interrupted, 1);
    assert_eq!(totals.checked(4, Some(ns(6))), Some(totals));
    assert_eq!(totals.checked(4, Some(ns(5))), None);
    assert_eq!(totals.checked(4, None), None);
    assert_eq!(totals.checked(3, Some(ns(7))), None);
    totals.add(Some((ns(1), Default::default())), 1, None, 2, None);
    assert_eq!(std::mem::take(&mut totals).checked(5, Some(ns(10))), None);
    totals.add(Some((ns(0), Default::default())), 1, Some(ns(0)), 1, None);
    let fresh = totals.checked(1, Some(ns(1))).unwrap();
    assert_eq!(
        (
            fresh.cpu_ns,
            fresh.callback_poll_cpu_ns,
            fresh.timeout_cpu_ns
        ),
        (0, 0, 0)
    );
}

#[test]
fn intervening_poll_wall_distinguishes_callback_prefixes_timeouts_and_other_wakes() {
    let ns = Duration::from_nanos;
    let mut totals = EarlierPolls::default();
    totals.add(Some((ns(13), Default::default())), 0, Some(ns(4)), 20, None);
    totals.add(None, 0, Some(ns(1)), 25, None);
    totals.add(Some((ns(7), Default::default())), 1, Some(ns(5)), 10, None);
    assert_eq!(totals.checked(3, Some(ns(55))), Some(totals));
    assert_eq!(totals.checked(3, Some(ns(56))), None);
    totals.add(None, 1, Some(ns(2)), 4, None);
    assert_eq!(totals.checked(4, Some(ns(59))), Some(totals));
    assert_eq!(
        (
            totals.callback_poll_ns,
            totals.before_callback_ns,
            totals.timeout_ns
        ),
        (30, 20, 25)
    );
    assert_eq!(totals.checked(4, Some(ns(56))), None);
    for (callback, cpu) in [(Some(ns(9)), 1), (None, 10), (Some(ns(4)), 21)] {
        let mut invalid = EarlierPolls::default();
        invalid.add(
            callback.map(|t| (t, Default::default())),
            0,
            Some(ns(cpu)),
            8,
            None,
        );
        assert_eq!(invalid.checked(1, Some(ns(8))), None);
    }
}

#[cfg(all(test, feature = "linux-pipewire-verify"))]
#[test]
fn longest_timeout_keeps_one_iterations_clocks() {
    let ns = Duration::from_nanos;
    let mut totals = EarlierPolls::default();
    assert_eq!(totals.longest_timeout(), None);
    totals.add(None, 0, Some(ns(8)), 9, None);
    let phases = NativePollPhases {
        wall_ns: [1, 16, 3],
        cpu_ns: None,
        wait_cpu_ns: None,
    };
    totals.add(None, 0, Some(ns(2)), 20, Some(phases));
    totals.add(None, 0, Some(ns(5)), 20, None);
    totals.add(Some((ns(1), Default::default())), 0, Some(ns(3)), 40, None);
    totals.add(None, -4, Some(ns(1)), 60, None);
    totals.add(None, 1, Some(ns(1)), 70, None);
    assert_eq!(totals.longest_timeout(), Some((20, 2, Some(16))));
    assert_eq!(totals.spa_wall_ns(), None);
    totals.add(None, 0, Some(ns(4)), 80, None);
    assert_eq!(totals.longest_timeout(), Some((80, 4, None)));
    let old = std::mem::take(&mut totals);
    assert_eq!(old.timeouts, 4);
    assert_eq!(totals.longest_timeout(), None);
    totals.add(None, 0, None, 99, None);
    assert_eq!(totals.longest_timeout(), None);
}

#[cfg(feature = "linux-pipewire-verify")]
#[test]
fn intermediate_wait_cpu_keeps_complete_classes_and_rejects_invalid_residuals() {
    let ns = Duration::from_nanos;
    let mut totals = EarlierPolls::default();
    let phase = |wait_cpu_ns| {
        Some(NativePollPhases {
            wall_ns: [1, 8, 1],
            cpu_ns: None,
            wait_cpu_ns,
        })
    };
    totals.add(
        Some((ns(10), Default::default())),
        1,
        Some(ns(5)),
        14,
        phase(Some(2)),
    );
    totals.add(None, 0, Some(ns(4)), 10, phase(Some(3)));
    totals.add(None, 0, Some(ns(3)), 10, phase(Some(2)));
    totals.add(None, -4, Some(ns(1)), 10, phase(Some(0)));
    assert_eq!(totals.spa_wait_cpu_ns(), [Some(2), Some(5), Some(0)]);
    for (cpu, wait) in [(1, None), (4, Some(1)), (2, Some(3)), (10, Some(9))] {
        let mut invalid = totals;
        invalid.add(None, 0, Some(ns(cpu)), 10, phase(wait));
        invalid.add(None, 0, Some(ns(0)), 10, phase(Some(0)));
        assert_eq!(invalid.spa_wait_cpu_ns(), [Some(2), None, Some(0)]);
        assert!(invalid.spa_wall_ns().is_some());
    }
    totals.add(None, 1, Some(ns(1)), 10, None);
    assert_eq!(totals.spa_wait_cpu_ns(), [Some(2), Some(5), None]);
    totals.wait_cpu[0] = u32::MAX - 1;
    totals.add(
        Some((ns(10), Default::default())),
        1,
        Some(ns(4)),
        12,
        phase(Some(2)),
    );
    assert_eq!(totals.spa_wait_cpu_ns(), [None, Some(5), None]);
    let _ = std::mem::take(&mut totals);
    assert_eq!(totals.spa_wait_cpu_ns(), [Some(0); 3]);
    assert!(totals.spa_wall_ns().is_none());
}

#[cfg(feature = "linux-pipewire-verify")]
#[test]
fn callback_clock_brackets_fit_each_post_wait_interval_before_accumulation() {
    let ns = Duration::from_nanos;
    let mut totals = EarlierPolls::default();
    let phases = Some(NativePollPhases {
        wall_ns: [2, 4, 5],
        cpu_ns: None,
        wait_cpu_ns: Some(0),
    });
    let callback = |totals: &mut EarlierPolls, span| {
        totals.note_callback_clock(span, phases);
        totals.add(
            Some((ns(11), Default::default())),
            1,
            Some(ns(5)),
            13,
            phases,
        );
    };
    assert_eq!(totals.callback_clock_ns, None);
    callback(&mut totals, Some(ns(1)));
    totals.add(None, 0, Some(ns(1)), 11, phases);
    callback(&mut totals, Some(ns(5)));
    assert_eq!(totals.callback_clock_ns, Some(6));
    for span in [None, Some(ns(6))] {
        let mut bad = totals;
        callback(&mut bad, span);
        callback(&mut bad, Some(ns(0)));
        assert_eq!(bad.callback_clock_ns, None);
        assert!(bad.spa_wall_ns().is_some());
    }
    totals.callback_clock_ns = Some(u32::MAX);
    callback(&mut totals, Some(ns(1)));
    assert_eq!(totals.callback_clock_ns, None);
    let _ = std::mem::take(&mut totals);
    callback(&mut totals, Some(ns(0)));
    assert_eq!(totals.callback_clock_ns, Some(0));
}

#[test]
fn intermediate_waits_require_complete_hooks_and_do_not_mix_wake_classes() {
    let ns = Duration::from_nanos;
    let mut totals = EarlierPolls::default();
    assert_eq!(totals.spa_wall_ns(), None);
    for (callback, ready, wall_ns) in [
        (Some(ns(9)), 0, [2, 5, 2]),
        (None, 0, [1, 8, 1]),
        (Some(ns(4)), 1, [1, 2, 1]),
        (None, -4, [3, 4, 3]),
    ] {
        let phases = NativePollPhases {
            wall_ns,
            cpu_ns: None,
            wait_cpu_ns: None,
        };
        totals.add(
            callback.map(|t| (t, Default::default())),
            ready,
            Some(ns(1)),
            10,
            Some(phases),
        );
    }
    assert_eq!(totals.spa_wall_ns(), Some([[3, 7], [1, 8], [3, 4]]));
    assert_eq!(totals.interrupted, 1);
    let mut also_callback = totals;
    also_callback.add(Some((ns(0), Default::default())), -4, Some(ns(1)), 10, None);
    assert_eq!(
        (also_callback.interrupted, also_callback.with_callback),
        (1, 3)
    );
    let mut overflow = totals;
    overflow.add(
        None,
        0,
        Some(ns(0)),
        u64::from(u32::MAX),
        Some(NativePollPhases {
            wall_ns: [0, u32::MAX - 2, 2],
            cpu_ns: None,
            wait_cpu_ns: None,
        }),
    );
    assert_eq!(overflow.spa_wall_ns(), None);
    totals.add(None, 1, Some(ns(1)), 10, None);
    assert_eq!(totals.checked(5, Some(ns(50))), Some(totals));
    assert_eq!(totals.spa_wall_ns(), None);
}

#[test]
fn pre_callback_cpu_is_inside_the_first_valid_wall_interval() {
    let start = Instant::now();
    let us = Duration::from_micros;
    let prior = DispatchSample::mock(start, [0; 3]);
    for (first, cpu, expected) in [
        (Some(7), Some(0), Some(0)),
        (Some(7), Some(5), Some(5)),
        (Some(7), Some(6), None),
        (Some(7), None, None),
        (Some(11), Some(3), None),
        (None, Some(0), None),
    ] {
        let sample = DispatchSample {
            poll_number: 1,
            poll_start: start + us(2),
            first_process: first.map(|v| start + us(v)),
            first_process_cpu: cpu.map(us),
            ..DispatchSample::mock(start + us(12), [0; 3])
        };
        let timing = sample
            .poll_since(prior, start + us(1), start + us(10))
            .unwrap();
        assert_eq!(timing.first_process_cpu, expected.map(us));
    }
}

#[cfg(feature = "linux-pipewire-verify")]
#[test]
fn callback_cpu_gap_preserves_zero_and_rejects_inconsistent_clocks() {
    let start = Instant::now();
    let us = Duration::from_micros;
    for (input, first_cpu, input_cpu, expected) in [
        (Some(8), Some(3), Some(3), Some(0)),
        (Some(13), Some(3), Some(7), Some(4)),
        (Some(13), Some(3), Some(8), Some(5)),
        (Some(13), Some(3), Some(9), None),
        (Some(13), Some(3), Some(2), None),
        (Some(13), Some(9), Some(10), None),
        (Some(7), Some(2), Some(2), None),
        (Some(31), Some(2), Some(2), None),
        (None, Some(2), Some(2), None),
        (Some(9), None, Some(2), None),
        (Some(9), Some(2), None, None),
    ] {
        let sample = DispatchSample {
            poll_start: start,
            first_process: Some(start + us(8)),
            input_process: input.map(|n| start + us(n)),
            first_process_cpu: first_cpu.map(us),
            input_process_cpu: input_cpu.map(us),
            ..DispatchSample::mock(start + us(30), [0; 3])
        };
        assert_eq!(sample.input_after_first_cpu(), expected.map(us));
    }
}

#[cfg(feature = "linux-pipewire-verify")]
#[test]
fn callback_clock_windows_keep_rejected_raw_deltas_separate() {
    let start = Instant::now();
    let us = Duration::from_micros;
    let sample = DispatchSample {
        poll_start: start,
        first_process: Some(start + us(10)),
        first_process_cpu: Some(us(4)),
        input_process: Some(start + us(20)),
        input_process_cpu: Some(us(15)),
        first_cpu_span: Some(us(2)),
        input_cpu_span: Some(us(1)),
        ..DispatchSample::mock(start + us(25), [0; 3])
    };
    assert_eq!(sample.input_after_first_cpu(), None);
    assert_eq!(sample.callback_cpu_window(), Some([us(11), us(2), us(1)]));
    for invalid in [
        DispatchSample {
            first_cpu_span: Some(us(11)),
            ..sample
        },
        DispatchSample {
            input_cpu_span: Some(us(11)),
            ..sample
        },
        DispatchSample {
            input_process: sample.first_process,
            ..sample
        },
        DispatchSample {
            input_process_cpu: Some(us(3)),
            ..sample
        },
        DispatchSample {
            input_process_cpu: None,
            ..sample
        },
    ] {
        assert_eq!(invalid.callback_cpu_window(), None);
    }
}

#[cfg(feature = "linux-pipewire-verify")]
#[test]
fn preceding_callback_requires_separate_nonoverlapping_entries() {
    let start = Instant::now();
    let ns = Duration::from_nanos;
    let sample = DispatchSample {
        first_process: Some(start),
        first_work: Some(super::FirstCallback {
            elapsed_ns: 7,
            copy: None,
        }),
        input_process: Some(start + ns(12)),
        input_cpu_span: Some(ns(2)),
        ..DispatchSample::mock(start + ns(15), [0; 3])
    };
    let (work, gap, span) = sample.preceding_callback().unwrap();
    assert_eq!((work.elapsed_ns, gap, span), (7, ns(3), ns(2)));
    for t in [0, 1, 8] {
        assert!(
            DispatchSample {
                input_process: Some(start + ns(t)),
                ..sample
            }
            .preceding_callback()
            .is_none()
        );
    }
    assert_eq!(
        DispatchSample {
            input_process: Some(start + ns(9)),
            ..sample
        }
        .preceding_callback()
        .unwrap()
        .1,
        Duration::ZERO
    );
    assert!(
        DispatchSample {
            first_work: None,
            ..sample
        }
        .preceding_callback()
        .is_none()
    );
}

#[test]
fn input_callback_is_bounded_by_shared_entry_and_its_own_dequeue() {
    let start = Instant::now();
    let at = |us| start + Duration::from_micros(us);
    let prior = DispatchSample::mock(start, [0; 3]);
    for (first, input, expected) in [
        (None, Some(9), None),
        (Some(4), Some(9), None),
        (Some(8), None, None),
        (Some(8), Some(7), None),
        (Some(8), Some(8), Some(0)),
        (Some(8), Some(17), Some(9)),
        (Some(8), Some(25), Some(17)),
        (Some(8), Some(26), None),
    ] {
        let next = DispatchSample {
            poll_number: 1,
            poll_start: at(5),
            first_process: first.map(at),
            input_process: input.map(at),
            ..DispatchSample::mock(at(30), [0; 3])
        };
        let timing = next.poll_since(prior, at(1), at(25)).unwrap();
        assert_eq!(
            timing.input_after_first,
            expected.map(Duration::from_micros)
        );
    }
}

#[test]
fn publication_history_requires_the_original_sample_and_its_immediate_successor() {
    let start = Instant::now();
    let at = |us| start + Duration::from_micros(us);
    let mut history = DispatchHistory::with_limit(2);
    let input = DispatchSample {
        poll_number: 18,
        ..DispatchSample::mock(at(2), [1, 2, 3])
    };
    let mut transfers = [BatchTransfer::default(); 2];
    transfers[0].incoming_frames = 256;
    transfers[0].incoming_packets = 1;
    let empty = DispatchSample {
        poll_number: 19,
        poll_start: at(7),
        previous_publication: Some(Publication {
            transfers,
            unlocked: at(6),
            notified: None,
            #[cfg(feature = "linux-pipewire-verify")]
            notify_probe: None,
        }),
        ..DispatchSample::mock(at(30), [2, 3, 4])
    };
    history.record(Some(input));
    assert!(history.publication_after(input, at(3)).is_none());
    history.record(Some(empty));
    let observed = history.publication_after(input, at(3)).unwrap();
    assert_eq!(observed.transfers, transfers);
    assert_eq!(observed.transfer_and_unlock, Duration::from_micros(3));
    assert_eq!(observed.return_to_poll, Duration::from_micros(1));
    assert!(observed.notify.is_none());
    assert!(history.publication_after(input, at(1)).is_none());
    assert!(history.publication_after(input, at(7)).is_none());
    let unrelated = DispatchSample { at: at(1), ..input };
    assert!(history.publication_after(unrelated, at(3)).is_none());
    history.recent[1].poll_number = 20;
    assert!(history.publication_after(input, at(3)).is_none());
    history.recent.pop_front();
    assert!(history.publication_after(input, at(3)).is_none());
}

#[test]
fn intervening_iteration_requires_an_intact_route_and_strict_native_bounds() {
    let origin = Instant::now();
    let at = |us| origin + Duration::from_micros(us);
    let publication = |route: usize, us| {
        let mut transfers = [BatchTransfer::default(); 2];
        transfers[route].incoming_packets = 1;
        Some(Publication {
            transfers,
            unlocked: at(us),
            notified: None,
            #[cfg(feature = "linux-pipewire-verify")]
            notify_probe: None,
        })
    };
    let mut history = DispatchHistory::with_limit(4);
    for i in 0..4 {
        history.record(Some(DispatchSample {
            poll_number: i,
            poll_start: at(10 * i),
            iteration_end: at(10 * i + 6),
            first_process: (i == 2).then(|| at(21)),
            previous_publication: match i {
                1 => publication(0, 9),
                3 => publication(1, 29),
                _ => None,
            },
            ..DispatchSample::mock(at(10 * i + 7), [i; 3])
        }));
    }
    let keys = [0, 3].map(|i| history.recent[i].history_key());
    let locate = |h: &DispatchHistory, us| {
        h.intervening_iteration(keys, at(8), Endpoint::System, at(us), at(33))
    };
    assert_eq!(locate(&history, 12), Some(("timeout", [at(10), at(16)])));
    assert_eq!(locate(&history, 22), Some(("peer_pcm", [at(20), at(26)])));
    for us in [8, 9, 10, 16, 17, 19, 20, 26, 30, 32] {
        assert_eq!(locate(&history, us), None);
    }
    history.recent[1].first_process = Some(at(13));
    assert_eq!(locate(&history, 12).unwrap().0, "empty_callback");
    history.recent[1].first_process = None;
    history.recent[1].dispatched = -1;
    assert_eq!(locate(&history, 12).unwrap().0, "interrupted");
    history.recent[1].dispatched = 1;
    assert_eq!(locate(&history, 12).unwrap().0, "other");
    history.recent[3].previous_publication = publication(0, 29);
    assert_eq!(locate(&history, 12), None);
    history.recent[3].previous_publication = publication(1, 29);
    history.recent[2].poll_number = 77;
    assert_eq!(locate(&history, 12), None);
    history.recent[2].poll_number = 2;
    history.recent.pop_front();
    assert_eq!(locate(&history, 22), None);
}

#[test]
fn between_polls_accounts_for_empty_iterations_and_peer_publications_once() {
    let origin = Instant::now();
    let at = |us| origin + Duration::from_micros(us);
    let sample = |number, start, end, publication| DispatchSample {
        poll_number: number,
        poll_start: at(start),
        previous_publication: publication,
        ..DispatchSample::mock(at(end), [number; 3])
    };
    let publish = |route: usize, unlock, notify: Option<u64>| {
        let mut transfers = [BatchTransfer::default(); 2];
        transfers[route].incoming_packets = 1;
        transfers[route].incoming_frames = 480;
        Some(Publication {
            transfers,
            unlocked: at(unlock),
            notified: notify.map(at),
            #[cfg(feature = "linux-pipewire-verify")]
            notify_probe: None,
        })
    };
    let previous = sample(11, 1, 2, None);
    let empty = sample(12, 10, 23, publish(0, 6, Some(8)));
    let peer = sample(13, 30, 36, None);
    let last = sample(14, 50, 58, publish(1, 45, None));
    let mut history = DispatchHistory::with_limit(4);
    for row in [previous, empty, peer, last] {
        history.record(Some(row));
    }
    let keys = [previous.history_key(), last.history_key()];
    let unlocked = |key, us, route| history.unlocked_by(key, at(us), route);
    assert_eq!(unlocked(keys[0], 3, Endpoint::System), Some(at(6)));
    assert_eq!(
        unlocked(peer.history_key(), 37, Endpoint::Microphone),
        Some(at(45))
    );
    assert_eq!(unlocked(keys[0], 3, Endpoint::Microphone), None);
    assert_eq!(unlocked(keys[0], 1, Endpoint::System), None);
    assert_eq!(unlocked(keys[0], 7, Endpoint::System), None);
    assert_eq!(unlocked(empty.history_key(), 24, Endpoint::System), None);
    assert_eq!(unlocked(keys[1], 59, Endpoint::Microphone), None);
    assert_eq!(
        unlocked(
            DispatchKey {
                at: at(1),
                ..keys[0]
            },
            3,
            Endpoint::System
        ),
        None
    );
    let read = |h: &DispatchHistory| h.between_polls(keys, at(3), Endpoint::System);
    assert_eq!(
        read(&history),
        Some(BetweenPolls {
            transfer_and_unlock: Duration::from_micros(3),
            peer_publications: 1,
            peer_through_unlock: Duration::from_micros(9),
            notifications: 1,
            notify: Duration::from_micros(2),
            resume: Duration::from_micros(7),
            empty_resume: Duration::from_micros(7),
        })
    );
    assert!(
        history
            .between_polls(keys, at(3), Endpoint::Microphone)
            .is_none()
    );
    assert!(
        history
            .between_polls(keys, at(7), Endpoint::System)
            .is_none()
    );
    assert!(
        history
            .between_polls(keys, at(1), Endpoint::System)
            .is_none()
    );
    let wrong = [
        DispatchKey {
            at: at(1),
            ..keys[0]
        },
        keys[1],
    ];
    assert!(
        history
            .between_polls(wrong, at(3), Endpoint::System)
            .is_none()
    );
    let adjacent = history
        .between_polls([keys[0], empty.history_key()], at(3), Endpoint::System)
        .unwrap();
    assert_eq!(adjacent.resume, Duration::from_micros(2));
    assert_eq!(adjacent.empty_resume, Duration::ZERO);
    history.recent[3].previous_publication = publish(0, 45, None);
    assert_eq!(read(&history), None);
    history.recent[3] = last;
    history.recent[2].poll_number += 1;
    assert_eq!(read(&history), None);
    history.recent[2] = peer;
    history.recent[1].previous_publication = None;
    assert_eq!(read(&history), None);
    history.recent[1] = empty;
    history.record(Some(sample(15, 60, 62, None)));
    assert_eq!(read(&history), None);
}

#[test]
fn window_polls_require_the_exact_retained_inside_pair() {
    let origin = Instant::now();
    let at = |us| origin + Duration::from_micros(us);
    let sample = |number, start, end| DispatchSample {
        poll_number: number,
        poll_start: at(start),
        ..DispatchSample::mock(at(end), [number, number * 10, number])
    };
    let mut history = DispatchHistory::new();
    history.limit = 5;
    let watch = DispatchWatch::default();
    watch.publish([Some((at(1), at(49))), None, None]);
    history.watch(watch);
    let callback = DispatchSample {
        first_process: Some(at(34)),
        ..sample(4, 33, 38)
    };
    for entry in [
        sample(1, 0, 0),
        sample(2, 1, 2),
        sample(3, 4, 30),
        callback,
        sample(5, 40, 50),
    ] {
        history.record(Some(entry));
    }
    let read = |h: &DispatchHistory| h.window_polls(at(1), at(49));
    let polls = read(&history).unwrap();
    assert_eq!(polls.len(), 2);
    assert_eq!(polls[0].before, Duration::from_micros(2));
    assert_eq!(polls[0].until_first_process, None);
    assert_eq!(polls[1].until_first_process, Some(Duration::from_micros(1)));
    assert_eq!(polls[1].scheduler.elapsed, Duration::from_micros(8));
    assert_eq!(history.window_polls(at(3), at(37)), None);
    history.recent[3].first_process = Some(at(39));
    assert_eq!(read(&history), None);
    history.recent[3] = callback;
    history.recent[3].poll_number += 1;
    assert_eq!(read(&history), None);
    history.recent[3] = callback;
    history.record(Some(sample(6, 51, 52)));
    assert_eq!(read(&history), Some(polls));
    history.record(Some(sample(7, 53, 54)));
    assert!(history.windows(at(1), at(49))[0].is_some());
    assert_eq!(read(&history), None);
}

#[test]
fn intermediate_history_requires_original_ordered_endpoints_and_all_polls() {
    let origin = Instant::now();
    let at = |us| origin + Duration::from_micros(us);
    let sample = |number, start, end| DispatchSample {
        poll_number: number,
        poll_start: at(start),
        ..DispatchSample::mock(at(end), [number, number * 10, number])
    };
    let previous = sample(18, 0, 2);
    let empty = DispatchSample {
        phases: Some(NativePollPhases {
            wall_ns: [1_000, 23_000, 2_000],
            cpu_ns: None,
            wait_cpu_ns: Some(14),
        }),
        ..sample(19, 4, 30)
    };
    let other = DispatchSample {
        first_process: Some(at(33)),
        dispatched: 2,
        ..sample(20, 33, 38)
    };
    let current = sample(21, 40, 50);
    let mut history = DispatchHistory::new();
    for entry in [previous, empty, other, current] {
        history.record(Some(entry));
    }
    let observed = history
        .intermediate_polls(previous, at(3), current)
        .unwrap();
    assert_eq!(observed.len(), 2);
    assert_eq!(observed[0].before, Duration::from_micros(1));
    assert_eq!(observed[0].start_to_sample, Duration::from_micros(26));
    assert_eq!(observed[0].phases, empty.phases);
    assert_eq!(observed[0].dispatched, 0);
    assert_eq!(observed[0].poll_request_ms, 10);
    assert_eq!(observed[1].dispatched, 2);
    assert_eq!(observed[1].phases, None);
    // An iteration with no process callback is never a final packet wait.
    assert!(
        empty
            .poll_since(previous, at(3), at(27))
            .unwrap()
            .phases
            .is_none()
    );
    assert_eq!(observed[0].until_first_process, None);
    assert_eq!(observed[1].before, Duration::from_micros(3));
    assert_eq!(observed[1].until_first_process, Some(Duration::ZERO));
    assert_eq!(observed[1].scheduler.runnable_wait_ns, 10);
    assert_eq!(
        history.intermediate_polls(previous, at(4), empty),
        Some(vec![])
    );
    assert!(
        history
            .intermediate_polls(previous, at(5), current)
            .is_none()
    );
    assert!(
        history
            .intermediate_polls(current, at(51), previous)
            .is_none()
    );
    let other_worker = DispatchSample {
        at: at(1),
        ..previous
    };
    assert!(
        history
            .intermediate_polls(other_worker, at(3), current)
            .is_none()
    );
    history.recent[1].first_process = Some(at(31));
    assert!(
        history
            .intermediate_polls(previous, at(3), current)
            .is_none()
    );
    history.recent[1] = empty;
    history.recent.pop_front();
    assert!(
        history
            .intermediate_polls(previous, at(3), current)
            .is_none()
    );
    assert_eq!(
        history
            .intermediate_polls(empty, at(30), current)
            .unwrap()
            .len(),
        1
    );
    history.record(None);
    assert!(history.intermediate_polls(empty, at(30), current).is_none());
}

#[cfg(feature = "linux-pipewire-verify")]
#[test]
fn period_probe_rejects_unbounded_waits_before_opening_devices() {
    for ms in [0, 1, 4, 6, 9, 11, 13, 100, u64::MAX] {
        assert_eq!(
            DualInput::open_period_probe(ms).err().unwrap().kind(),
            io::ErrorKind::InvalidInput
        );
    }
}

#[cfg(all(test, feature = "linux-pipewire-verify"))]
#[test]
fn notification_probe_invokes_once_and_separates_clock_reads() {
    let mut calls = 0;
    let unlocked = Instant::now();
    let (notified, sample) = probe_notification(unlocked, || calls += 1);
    let next_poll = Instant::now();
    assert_eq!(calls, 1);
    assert!(sample.before <= notified - unlocked);
    assert!(sample.after <= next_poll - notified);
    assert!(!DispatchHistory::new().probe_notifications);
    assert!(!DispatchHistory::with_limit(4096).probe_notifications);
}

#[cfg(test)]
mod trace_pair;
