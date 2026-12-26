//! Keep the native event loop running while the mixer handles video or output.
use super::{Batch, DispatchOverflow, Endpoint, MicrophonePin, Packet, Streams};
use crate::schedstat::Reader;
use std::{
    collections::VecDeque,
    io,
    sync::{
        Arc, Condvar, Mutex,
        atomic::{AtomicBool, Ordering},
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

/// One post-poll reading on the worker that owns both native streams.
#[derive(Clone, Copy)]
pub struct DispatchSample {
    poll_start: Instant,
    first_process: Option<Instant>,
    poll_number: u64,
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

/// Time from the previous queue dispatch to the next native dequeue.
/// The final poll can include waiting and callbacks for either input.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct NativePollTiming {
    pub intervening_polls: u64,
    pub before_final_poll: Duration,
    pub until_dequeue: Duration,
    /// First audio process callback on either stream in the final poll.
    pub until_first_process: Option<Duration>,
}

impl DispatchSample {
    #[cfg(test)]
    fn mock(at: Instant, counters: [u64; 3]) -> Self {
        Self {
            at,
            counters,
            poll_start: at,
            first_process: None,
            poll_number: 0,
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
        Some(NativePollTiming {
            intervening_polls: self
                .poll_number
                .checked_sub(prior.poll_number)?
                .checked_sub(1)?,
            before_final_poll: self.poll_start.checked_duration_since(prior_dispatch)?,
            until_dequeue: dequeued.checked_duration_since(self.poll_start)?,
            until_first_process: self
                .first_process
                .filter(|&entry| entry <= dequeued)
                .and_then(|entry| entry.checked_duration_since(self.poll_start)),
        })
    }

    /// Compare successive packets from one endpoint on the same worker.
    /// Two packets returned by the same poll have no distinct observations.
    pub fn since(self, prior: Self) -> Option<DispatchTiming> {
        let elapsed = self.at.checked_duration_since(prior.at)?;
        if elapsed.is_zero() {
            return None;
        }
        let [cpu, wait, slices] = self.counters;
        let [old_cpu, old_wait, old_slices] = prior.counters;
        Some(DispatchTiming {
            elapsed,
            runtime_ns: cpu.checked_sub(old_cpu)?,
            runnable_wait_ns: wait.checked_sub(old_wait)?,
            timeslices: slices.checked_sub(old_slices)?,
        })
    }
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

/// Bounded, opt-in history of the capture thread's post-poll counters.
/// A missing or backwards sample ends the comparable run.
pub struct DispatchHistory {
    recent: VecDeque<DispatchSample>,
    saved: Option<Box<SavedWindows>>,
}

impl DispatchHistory {
    const LIMIT: usize = 512;

    fn new() -> Self {
        Self {
            recent: VecDeque::with_capacity(Self::LIMIT),
            saved: None,
        }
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
        if self.recent.len() == Self::LIMIT {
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
/// The two endpoints share one consumer and one queue exchange.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct DispatchOverflowTiming {
    pub overflow: DispatchOverflow,
    pub oldest: Duration,
    pub newest: Duration,
    /// Last queue exchange, including empty polls.
    pub since_poll: Option<Duration>,
    /// Last exchange that returned packets from either input.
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
        let first = match pair.each_ref().map(Batch::is_empty) {
            [false, false] => FirstBatch::Both,
            [false, true] => FirstBatch::System,
            [true, false] => FirstBatch::Microphone,
            [true, true] => return,
        };
        *self = Self::Published {
            first,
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
                dispatch,
                published,
            } => WaitOutcome::Published {
                first,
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
    wait_trace: WaitTrace,
    consumer: Consumer,
    overflow: Option<DispatchOverflowTiming>,
    history: Option<DispatchHistory>,
    last_data: Option<DispatchSample>,
    empty: EmptyPolls,
    pair: Pair,
    discard_in_flight: bool,
}

impl Queue {
    fn reset(&mut self) {
        for batch in &mut self.pair {
            batch.clear();
        }
        self.wait_trace = WaitTrace::Disabled;
        self.consumer = Consumer::default();
        self.overflow = None;
        self.history = None;
        self.discard_in_flight = true;
        self.last_data = None;
        self.empty = EmptyPolls::default();
    }

    fn exchange(&mut self, local: &mut Pair, ready: Instant) {
        self.consumer.poll = Some(ready);
        if self.pair.iter().any(|batch| !batch.is_empty()) {
            self.consumer.take = Some(ready);
        }
        std::mem::swap(&mut self.pair, local);
    }

    fn empty_poll(&mut self, sample: Option<DispatchSample>) {
        if !self.discard_in_flight {
            self.empty.count = self.empty.count.saturating_add(1);
            self.empty.scheduler = sample.and_then(|end| end.since(self.last_data?));
        }
    }

    fn publish(
        &mut self,
        batches: [&mut Batch; 2],
        sample: Option<DispatchSample>,
    ) -> io::Result<()> {
        if std::mem::take(&mut self.discard_in_flight) {
            for batch in batches {
                batch.clear();
            }
            return Ok(());
        }
        self.last_data = sample;
        self.empty = EmptyPolls::default();
        let dispatch = Instant::now();
        for ((source, dest), endpoint) in batches
            .into_iter()
            .zip(&mut self.pair)
            .zip([Endpoint::System, Endpoint::Microphone])
        {
            if let Err(error) = source.transfer(dest, endpoint, dispatch) {
                self.overflow = self.consumer.overflow(error, dest, dispatch);
                return Err(io::Error::other(error));
            }
        }
        self.wait_trace.publish(&self.pair, dispatch);
        Ok(())
    }
}

struct Pending {
    queue: Mutex<Queue>,
    ready: Condvar,
    stop: AtomicBool,
    trace_scheduler: AtomicBool,
}

/// The native streams may take time to close. Stop delivery and wake the
/// consumer before their destructors run, including on a polling failure.
struct EndDispatch<'a>(&'a Pending);

impl Drop for EndDispatch<'_> {
    fn drop(&mut self) {
        let pending = self.0;
        pending.stop.store(true, Ordering::Release);
        // Serialize with the consumer's predicate check and entry into wait.
        drop(pending.queue.lock());
        pending.ready.notify_one();
    }
}

impl Pending {
    fn new() -> Self {
        Self {
            queue: Mutex::new(Queue {
                wait_trace: WaitTrace::default(),
                consumer: Consumer::default(),
                overflow: None,
                history: None,
                pair: [Batch::new(), Batch::new()],
                discard_in_flight: false,
                last_data: None,
                empty: EmptyPolls::default(),
            }),
            ready: Condvar::new(),
            stop: AtomicBool::new(false),
            trace_scheduler: AtomicBool::new(false),
        }
    }

    fn waiting(&self, queue: &Queue) -> bool {
        !self.stop.load(Ordering::Acquire) && queue.pair.iter().all(Batch::is_empty)
    }

    fn run(
        &self,
        started: mpsc::SyncSender<()>,
        pin: Option<Arc<MicrophonePin>>,
    ) -> io::Result<()> {
        let mut streams = Streams::open(pin)?;
        let _end = EndDispatch(self);
        if started.send(()).is_err() {
            return Ok(());
        }
        let scheduler = std::cell::LazyCell::new(Reader::current);
        let mut poll_number = 0u64;
        while !self.stop.load(Ordering::Acquire) {
            let tracing = self.trace_scheduler.load(Ordering::Relaxed);
            let poll_start = tracing.then(Instant::now);
            let has_data = streams.poll(tracing)?;
            if !has_data && !tracing {
                continue;
            }
            // The native callbacks have returned all PipeWire leases.
            let [system, mic] = &streams.inputs;
            // No procfs access in a PipeWire callback, under the queue lock,
            // or during ordinary capture. One read covers both endpoints.
            let sample = if let Some(poll_start) = poll_start {
                // Count empty iterations and failed schedstat reads as well.
                poll_number = poll_number.saturating_add(1);
                scheduler
                    .as_ref()
                    .and_then(Reader::sample)
                    .map(|counters| DispatchSample {
                        poll_start,
                        first_process: streams
                            .inputs
                            .iter()
                            .filter_map(|input| input.state.first_process.get())
                            .min(),
                        poll_number,
                        at: Instant::now(),
                        counters,
                    })
            } else {
                None
            };
            if has_data && let Some(sample) = sample {
                for input in &streams.inputs {
                    input.state.batch.borrow_mut().mark_scheduler(sample);
                }
            }
            let mut queue = self
                .queue
                .lock()
                .map_err(|_| io::Error::other("audio queue failed"))?;
            if !queue.discard_in_flight
                && let Some(history) = &mut queue.history
            {
                history.record(sample);
            }
            if !has_data {
                // Never wake a waiting consumer just to deliver diagnostics.
                queue.empty_poll(sample);
                continue;
            }
            if let Err(error) = queue.publish(
                [
                    &mut system.state.batch.borrow_mut(),
                    &mut mic.state.batch.borrow_mut(),
                ],
                sample,
            ) {
                // Never expose one side of a failed transfer while PipeWire
                // is still tearing down the native streams.
                self.stop.store(true, Ordering::Release);
                return Err(error);
            }
            drop(queue);
            self.ready.notify_one();
        }
        Ok(())
    }
}

/// Monotonic wall times for a single consumer pass. These are not CPU times.
#[derive(Clone, Copy, Debug, Default)]
pub struct PollTiming {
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
}

/// One worker owns both streams for the lifetime of an active session.
pub struct DualInput {
    pending: Arc<Pending>,
    local: Pair,
    worker: Option<JoinHandle<io::Result<()>>>,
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

    /// Retain the same scheduler reads for an interrupted recording.
    /// Allocate on the consumer, outside the worker's queue lock.
    pub fn trace_scheduler_history(&self) {
        self.set_history(DispatchHistory::new());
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
        Self::start(None)
    }

    /// Select the first directly linked microphone and require that source
    /// on every subsequent open with this pin.
    pub fn open_fixed_microphone(pin: Arc<MicrophonePin>) -> io::Result<Self> {
        Self::start(Some(pin))
    }

    fn start(pin: Option<Arc<MicrophonePin>>) -> io::Result<Self> {
        let pending = Arc::new(Pending::new());
        let shared = pending.clone();
        let (tx, rx) = mpsc::sync_channel(1);
        let worker = thread::Builder::new()
            .name("pipewire-audio".into())
            .spawn(move || shared.run(tx, pin))?;
        let mut input = Self {
            pending,
            local: [Batch::new(), Batch::new()],
            worker: Some(worker),
        };
        if rx.recv().is_err() {
            return Err(input.failure());
        }
        Ok(input)
    }

    /// Discard both queued preview packets and any dispatch already in progress.
    pub fn reset_timeline(&mut self) {
        if let Ok(mut queue) = self.pending.queue.lock() {
            queue.reset();
        }
    }

    /// Stop native dispatch and surface a concurrent failure before a new
    /// recording is allowed to reopen the default audio devices.
    pub fn shutdown(&mut self) -> io::Result<()> {
        self.pending.stop.store(true, Ordering::Release);
        if let Some(worker) = self.worker.take() {
            worker
                .join()
                .map_err(|_| io::Error::other("PipeWire audio worker panicked"))??;
        }
        Ok(())
    }

    fn failure(&mut self) -> io::Error {
        match self.worker.take().map(JoinHandle::join) {
            Some(Ok(Err(error))) => error,
            Some(Err(_)) => io::Error::other("PipeWire audio worker panicked"),
            _ => io::Error::other("PipeWire audio worker stopped"),
        }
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
        mut consume: impl FnMut(Packet<'_>),
    ) -> io::Result<PollTiming> {
        let pending = &self.pending;
        let queue_error = || io::Error::other("audio queue failed");
        let start = Instant::now();
        let mut queue = pending.queue.lock().map_err(|_| queue_error())?;
        let locked = Instant::now();
        let budget = if pending.waiting(&queue) {
            wait_budget(locked, deadline)
        } else {
            Duration::ZERO
        };
        queue.wait_trace.begin(budget);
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
        let outcome = queue.wait_trace.finish(locked, ready);
        queue.exchange(&mut self.local, ready);
        drop(queue);
        if pending.stop.load(Ordering::Acquire)
            || self.worker.as_ref().is_none_or(JoinHandle::is_finished)
        {
            return Err(self.failure());
        }
        self.local[0].drain(Endpoint::System, &mut consume);
        self.local[1].drain(Endpoint::Microphone, &mut consume);
        Ok(PollTiming {
            lock: locked.duration_since(start),
            budget,
            wait: ready.duration_since(locked),
            outcome,
            drain: ready.elapsed(),
            empty,
        })
    }
}

impl Drop for DualInput {
    fn drop(&mut self) {
        let _ = self.shutdown();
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
    let report = queue
        .consumer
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
    assert!(queue.consumer.take.is_none());
    assert!(queue.consumer.poll.is_none());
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
        dispatch: start + us(5_000),
        published: start + us(5_010),
    };
    assert_eq!(
        trace.finish(start, start + us(80_488)),
        WaitOutcome::Published {
            first: FirstBatch::Both,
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
        queue.wait_trace.begin(budget);
        assert_eq!(queue.wait_trace.finish(start, start), WaitOutcome::Untraced);
        queue.wait_trace = WaitTrace::Idle;
        queue.wait_trace.begin(budget);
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
            before,
            transfer,
            resume,
        } = queue.wait_trace.finish(start, ready)
        else {
            panic!("missing first publication")
        };
        assert_eq!(first, expected);
        assert!(before + transfer <= first_done - start);
        assert_eq!(before + transfer + resume, ready - start);
        assert!(queue.pair.iter().all(|batch| !batch.is_empty()));
        queue.reset();
        assert_eq!(queue.wait_trace.finish(start, ready), WaitOutcome::Untraced);
        queue.wait_trace = WaitTrace::Idle;
        queue.wait_trace.begin(budget);
        native[0].append(2, &[0; 8]).unwrap();
        queue.publish(native.each_mut(), None).unwrap();
        assert_eq!(
            queue.wait_trace.finish(start, Instant::now()),
            WaitOutcome::Empty
        );
    }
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
    let mut queue = Queue {
        wait_trace: WaitTrace::default(),
        consumer: Consumer::default(),
        overflow: None,
        history: None,
        pair: [Batch::new(), Batch::new()],
        discard_in_flight: false,
        last_data: None,
        empty: EmptyPolls::default(),
    };
    let mut system = Batch::new();
    let mut mic = Batch::new();
    for index in 1..=3 {
        system.append(index, &[0; 8]).unwrap();
        mic.append(index, &[0; 8]).unwrap();
        if index == 2 {
            queue.reset();
        }
        queue.publish([&mut system, &mut mic], None).unwrap();
    }
    for batch in &mut queue.pair {
        let mut received = Vec::new();
        batch.drain(Endpoint::System, &mut |p| received.push(p.first_sample));
        assert_eq!(received, [3]);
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
        drop(EndDispatch(&worker));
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
        drop(EndDispatch(&worker));
        tx.send(()).unwrap();
        Err(io::Error::other("native poll failed"))
    });
    rx.recv().unwrap();
    assert!(pending.stop.load(Ordering::Acquire));
    let mut input = DualInput {
        pending,
        local: [Batch::new(), Batch::new()],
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
fn shutdown_reports_a_late_audio_failure_and_joins_only_once() {
    let mut input = DualInput {
        pending: Arc::new(Pending::new()),
        local: [Batch::new(), Batch::new()],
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
    queue.empty_poll(sample(11));
    queue.empty_poll(sample(21));
    assert_eq!(queue.empty.count, 2);
    let delta = queue.empty.scheduler.unwrap();
    assert_eq!(delta.elapsed, Duration::from_millis(20));
    assert_eq!(delta.runnable_wait_ns, 40);
    queue.empty_poll(None);
    assert_eq!(queue.empty.count, 3);
    assert!(queue.empty.scheduler.is_none());
    publish(&mut queue, 35);
    assert_eq!(queue.empty.count, 0);
    queue.empty_poll(sample(45));
    assert_eq!(queue.empty.scheduler.unwrap().runtime_ns, 10);
    queue.reset();
    queue.empty_poll(sample(55));
    publish(&mut queue, 65); // discarded preview batch
    queue.empty_poll(sample(75));
    assert_eq!(queue.empty.count, 1);
    assert!(queue.empty.scheduler.is_none());
}

#[test]
fn scheduler_history_is_opt_in_and_stops_at_the_attempt_boundary() {
    let mut input = DualInput {
        pending: Arc::new(Pending::new()),
        local: [Batch::new(), Batch::new()],
        worker: Some(thread::spawn(|| Ok(()))),
    };
    input.trace_scheduler();
    assert!(input.pending.queue.lock().unwrap().history.is_none());
    input.trace_scheduler_history();
    assert!(input.take_scheduler_history().is_none());
    input.reset_timeline();
    assert!(input.pending.queue.lock().unwrap().history.is_none());
    input.trace_scheduler_history();
    input.shutdown().unwrap();
    assert!(input.take_scheduler_history().is_some());
    assert!(input.take_scheduler_history().is_none());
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
fn native_poll_timing_splits_the_final_iteration_only_for_ordered_dispatches() {
    let start = Instant::now();
    let at = |us| start + Duration::from_micros(us);
    let prior = DispatchSample {
        poll_number: 10,
        ..DispatchSample::mock(at(1), [0; 3])
    };
    let next = DispatchSample {
        poll_start: at(15),
        poll_number: 13,
        ..DispatchSample::mock(at(29), [0; 3])
    };
    let timing = next.poll_since(prior, at(3), at(26)).unwrap();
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
