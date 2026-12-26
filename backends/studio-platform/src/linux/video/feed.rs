//! Scoped worker for consumers that need to service another event loop.
//! Only owned CPU images leave the PipeWire thread.
use super::{
    ConversionStats, FrameInfo, RecordingMode, ReturnedLease, Selection, SoftwareFrame,
    measure::timed_conversion, receive_until,
};
use crate::Yuv420Layout;
use std::{
    collections::VecDeque,
    io,
    os::fd::BorrowedFd,
    sync::{
        Arc, Mutex,
        atomic::{AtomicBool, Ordering},
    },
    thread,
    time::{Duration, Instant},
};

const READY: usize = 3;
/// Up to 400 ms of 30 fps video queued behind the active encode.
#[cfg(feature = "linux-codecs")]
pub const ENCODER_QUEUE_CAPACITY: usize = 12;

#[cfg(feature = "linux-codecs")]
const ENCODER_IMAGES: usize = ENCODER_QUEUE_CAPACITY + 1;
#[cfg(not(feature = "linux-codecs"))]
const ENCODER_IMAGES: usize = 0;

// Allow six waiting for playout, one retained for repetition and one
// being converted. Allocate only as the pipeline fills.
const POOL: usize = READY + 6 + 1 + 1 + ENCODER_IMAGES;

/// Largest interval between consecutive raw video receipts. Capture both
/// source timestamps and the preceding conversion from that same pair.
#[derive(Clone, Copy, Debug)]
pub struct ReceiptGap {
    pub index: u64,
    pub elapsed: Duration,
    pub pts_step: Duration,
    pub previous_conversion: Duration,
    /// Receipt through local requeue, including conversion, before queue insertion.
    pub previous_held: Duration,
    /// Registered stream buffers for the preceding frame, including its lease.
    pub previous_buffers: u32,
}

/// One successfully converted frame. No subsequent receipt or valid PTS is required.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct LeaseTiming {
    pub index: u64,
    pub buffers: u32,
    pub conversion: Duration,
    /// From receipt through the local requeue, including conversion.
    pub held: Duration,
    /// From local requeue until the producer has acquired the ready queue lock.
    pub to_queue: Duration,
}

/// Timing of one owned picture at a specific consumer cutoff. CPU time
/// includes mapping and layout lookup around the scaler. Runnable wait is
/// sampled only for diagnostics and can be unavailable independently.
#[derive(Clone, Copy, Debug)]
pub struct ReadyTiming {
    pub lease: LeaseTiming,
    pub cpu: Duration,
    pub runnable_wait: Option<Duration>,
    pub queued: Duration,
}

struct QueuedFrame {
    ready: Instant,
    image: Arc<SoftwareFrame>,
    lease: LeaseTiming,
    cpu: Duration,
    runnable_wait: Option<Duration>,
}

/// Whole feed from the first enqueue through the last enqueue, including
/// preview, pre-roll and any frames later displaced from the capture queue.
#[derive(Clone, Copy, Debug, Default)]
pub struct FeedStats {
    pub source: Option<FrameInfo>,
    pub frames: u64,
    pub elapsed: Duration,
    pub dropped: u64,
    pub peak_receipt_gap: Option<ReceiptGap>,
    pub last_lease: Option<LeaseTiming>,
    pub longest_lease: Option<LeaseTiming>,
    pub conversion: ConversionStats,
    pub p95_upper: Duration,
}

// 0.1 ms buckets through 100 ms. Unusually slow frames count toward the
// rank too. If p95 lands in the overflow, use the observed peak as a bound.
struct Histogram([u64; 1001]);

impl Default for Histogram {
    fn default() -> Self {
        Self([0; 1001])
    }
}

impl Histogram {
    fn add(&mut self, wall: Duration) {
        let bin = wall.as_nanos().div_ceil(100_000);
        if bin < self.0.len() as u128 {
            self.0[bin as usize] += 1;
        }
    }

    fn p95_upper(&self, count: u64, peak: Duration) -> Duration {
        let mut rank = count - count / 20;
        for (i, &samples) in self.0.iter().enumerate() {
            if samples >= rank {
                return Duration::from_micros(i as u64 * 100).min(peak);
            }
            rank -= samples;
        }
        peak
    }
}

#[derive(Default)]
struct Queue {
    frames: VecDeque<QueuedFrame>,
    stats: FeedStats,
    first: Option<Instant>,
    previous: Option<FrameInfo>,
    histogram: Histogram,
    failure: Option<io::Error>,
}

impl Queue {
    fn observe_receipt(&mut self, source: FrameInfo, lease: LeaseTiming) {
        if self
            .stats
            .longest_lease
            .is_none_or(|peak| lease.held > peak.held)
        {
            self.stats.longest_lease = Some(lease);
        }
        let (Some(prior), Some(previous)) = (
            self.previous.replace(source),
            self.stats.last_lease.replace(lease),
        ) else {
            return;
        };
        let Some(elapsed) = source.received.checked_duration_since(prior.received) else {
            return;
        };
        if self
            .stats
            .peak_receipt_gap
            .is_some_and(|peak| peak.elapsed >= elapsed)
        {
            return;
        }
        let (Some(left), Some(right)) = (prior.timing, source.timing) else {
            return;
        };
        let (Some(first), Some(last)) = (left.pts, right.pts) else {
            return;
        };
        if right.discontinuity
            || first.ticks_per_second.get() != 1_000_000_000
            || first.ticks_per_second != last.ticks_per_second
            || last.ticks <= first.ticks
        {
            return;
        }
        self.stats.peak_receipt_gap = Some(ReceiptGap {
            index: self.stats.frames,
            elapsed,
            pts_step: Duration::from_nanos(last.ticks.abs_diff(first.ticks)),
            previous_conversion: previous.conversion,
            previous_held: previous.held,
            previous_buffers: previous.buffers,
        });
    }

    fn push(
        &mut self,
        image: Arc<SoftwareFrame>,
        cpu: Duration,
        runnable_wait: Option<Duration>,
        returned: ReturnedLease,
    ) {
        let now = Instant::now();
        self.stats.elapsed = now.duration_since(*self.first.get_or_insert(now));
        self.stats.source.get_or_insert(image.source);
        let lease = LeaseTiming {
            index: self.stats.frames,
            buffers: returned.buffers,
            conversion: image.conversion,
            held: returned.held,
            to_queue: now
                .saturating_duration_since(image.source.received)
                .saturating_sub(returned.held),
        };
        self.observe_receipt(image.source, lease);
        self.stats.frames += 1;
        self.stats.conversion.add(image.conversion, cpu);
        self.histogram.add(image.conversion);
        if self.frames.len() == READY {
            self.frames.pop_front();
            self.stats.dropped += 1;
        }
        self.frames.push_back(QueuedFrame {
            ready: now,
            image,
            lease,
            cpu,
            runnable_wait,
        });
    }
}

#[derive(Default)]
struct Pool(Vec<Arc<SoftwareFrame>>, RecordingMode, Yuv420Layout);

impl Pool {
    fn acquire(&mut self, source: FrameInfo) -> io::Result<&mut Arc<SoftwareFrame>> {
        if let Some(index) = self
            .0
            .iter_mut()
            .position(|image| Arc::get_mut(image).is_some())
        {
            return Ok(&mut self.0[index]);
        }
        if self.0.len() == POOL {
            return Err(io::Error::other("software video frame pool exhausted"));
        }
        let index = self.0.len();
        self.0.push(Arc::new(SoftwareFrame {
            source,
            layout: self.2,
            pixels: vec![0; self.1.nv12_bytes()],
            conversion: Duration::ZERO,
        }));
        Ok(&mut self.0[index])
    }
}

pub struct SoftwareFeed {
    queue: Arc<Mutex<Queue>>,
    stop: Arc<AtomicBool>,
}

impl SoftwareFeed {
    /// Nonblocking with respect to capture. Only the short queue mutation is
    /// serialized. Conversion and application processing happen outside it.
    pub fn try_next(&self) -> io::Result<Option<Arc<SoftwareFrame>>> {
        Ok(self.try_next_timed()?.map(|(image, _)| image))
    }

    /// Residence of this image in the ready queue, measured after conversion.
    /// The time before it entered the queue is deliberately excluded.
    pub fn try_next_timed(&self) -> io::Result<Option<(Arc<SoftwareFrame>, Duration)>> {
        Ok(self
            .pop_timed(None)?
            .map(|(image, time)| (image, time.queued)))
    }

    /// Surface worker failure even when the consumer has no room for a lease.
    pub fn check_health(&self) -> io::Result<()> {
        let queue = self
            .queue
            .lock()
            .map_err(|_| io::Error::other("video queue failed"))?;
        match &queue.failure {
            Some(error) => Err(copy_failure(error)),
            None => Ok(()),
        }
    }

    /// Drain only the pictures already available at the audio poll boundary.
    /// Measure residence at that same boundary. Processing a preceding image
    /// cannot explain a PTS offset already present when audio was observed.
    /// Do not hold a queue lock or reserve extra pool leases across iterations.
    /// The count bound also covers multiple enqueues in a single clock tick.
    pub fn ready_through(
        &self,
        cutoff: Instant,
    ) -> impl Iterator<Item = io::Result<(Arc<SoftwareFrame>, Duration)>> + '_ {
        self.ready_with_timing(cutoff)
            .map(|item| item.map(|(image, time)| (image, time.queued)))
    }

    /// Same cutoff and capacity as ready_through, with the original lease
    /// and thread costs even if a more recent frame is already available.
    pub fn ready_with_timing(
        &self,
        cutoff: Instant,
    ) -> impl Iterator<Item = io::Result<(Arc<SoftwareFrame>, ReadyTiming)>> + '_ {
        let mut failed = false;
        std::iter::from_fn(move || {
            if failed {
                return None;
            }
            let next = self.pop_timed(Some(cutoff));
            failed = next.is_err();
            next.transpose()
        })
        .take(READY)
        .fuse()
    }

    fn pop_timed(
        &self,
        cutoff: Option<Instant>,
    ) -> io::Result<Option<(Arc<SoftwareFrame>, ReadyTiming)>> {
        let mut queue = self
            .queue
            .lock()
            .map_err(|_| io::Error::other("video queue failed"))?;
        if let Some(error) = &queue.failure {
            return Err(copy_failure(error));
        }
        Ok(queue
            .frames
            .pop_front_if(|frame| cutoff.is_none_or(|end| frame.ready <= end))
            .map(|frame| {
                (
                    frame.image,
                    ReadyTiming {
                        lease: frame.lease,
                        cpu: frame.cpu,
                        runnable_wait: frame.runnable_wait,
                        queued: cutoff.unwrap_or_else(Instant::now) - frame.ready,
                    },
                )
            }))
    }

    pub fn dropped(&self) -> io::Result<u64> {
        Ok(self
            .queue
            .lock()
            .map_err(|_| io::Error::other("video queue failed"))?
            .stats
            .dropped)
    }

    pub fn stats(&self) -> io::Result<FeedStats> {
        let queue = self
            .queue
            .lock()
            .map_err(|_| io::Error::other("video queue failed"))?;
        let mut stats = queue.stats;
        stats.p95_upper = queue
            .histogram
            .p95_upper(stats.frames, stats.conversion.wall_max);
        Ok(stats)
    }
}

impl Drop for SoftwareFeed {
    fn drop(&mut self) {
        // Also signals the worker on unwinding, before scope joins it.
        self.stop.store(true, Ordering::Release);
    }
}

/// Keep the video loop and its portal fd strictly within the approved session.
/// The caller services audio or playout on its own thread. Retained images must
/// be released as they leave the bounded playout queue.
pub fn with_software_feed<T>(
    selection: &Selection,
    remote: BorrowedFd<'_>,
    consume: impl FnOnce(&SoftwareFeed) -> io::Result<T>,
) -> io::Result<T> {
    with_profile_feed(selection, remote, RecordingMode::default(), consume)
}

/// Convert every frame to the requested output dimensions before queueing it.
pub fn with_profile_feed<T>(
    selection: &Selection,
    remote: BorrowedFd<'_>,
    profile: impl Into<RecordingMode>,
    consume: impl FnOnce(&SoftwareFeed) -> io::Result<T>,
) -> io::Result<T> {
    with_layout_feed(
        selection,
        remote,
        profile.into(),
        Yuv420Layout::Nv12,
        consume,
    )
}

/// The layout is fixed for the lifetime of the pool, including repeated images.
pub fn with_layout_feed<T>(
    selection: &Selection,
    remote: BorrowedFd<'_>,
    profile: RecordingMode,
    layout: Yuv420Layout,
    consume: impl FnOnce(&SoftwareFeed) -> io::Result<T>,
) -> io::Result<T> {
    with_timed_layout_feed(selection, remote, profile, layout, false, consume)
}

/// Optionally sample the conversion worker's runnable wait. Ordinary feeds
/// perform no procfs reads. Missing scheduler counters never stop capture.
pub fn with_timed_layout_feed<T>(
    selection: &Selection,
    remote: BorrowedFd<'_>,
    profile: RecordingMode,
    layout: Yuv420Layout,
    trace_scheduler: bool,
    consume: impl FnOnce(&SoftwareFeed) -> io::Result<T>,
) -> io::Result<T> {
    thread::scope(|scope| {
        let feed = SoftwareFeed {
            queue: Arc::new(Mutex::new(Queue::default())),
            stop: Arc::new(AtomicBool::new(false)),
        };
        let stop = feed.stop.clone();
        let queue = feed.queue.clone();
        let worker = thread::Builder::new()
            .name("pipewire-video".into())
            .spawn_scoped(scope, move || {
                let mut pool = Pool(Vec::new(), profile, layout);
                let mut format = None;
                let producer = queue.clone();
                let scheduler = trace_scheduler
                    .then(crate::schedstat::Reader::current)
                    .flatten();
                let wait = move || scheduler.as_ref()?.sample().map(|counters| counters[1]);
                let outcome = receive_until(
                    selection,
                    remote,
                    Some(profile),
                    || stop.load(Ordering::Acquire).then_some(()),
                    move |frame| {
                        let info = frame.info;
                        let current = (info.width, info.height, info.format);
                        if *format.get_or_insert(current) != current {
                            return Err(io::Error::other("PipeWire source format changed"));
                        }
                        let image = pool.acquire(info)?;
                        let buffer = Arc::get_mut(image)
                            .ok_or_else(|| io::Error::other("video buffer still leased"))?;
                        buffer.source = info;
                        let before = wait();
                        let (wall, cpu) =
                            timed_conversion(frame, profile, layout, &mut buffer.pixels)?;
                        let runnable_wait = before
                            .and_then(|start| wait()?.checked_sub(start))
                            .map(Duration::from_nanos);
                        buffer.conversion = wall;
                        Ok((image.clone(), cpu, runnable_wait))
                    },
                    move |(image, cpu, runnable_wait), returned| {
                        producer
                            .lock()
                            .map_err(|_| io::Error::other("video queue failed"))?
                            .push(image, cpu, runnable_wait, returned);
                        Ok(None)
                    },
                );
                if let Err(error) = &outcome
                    && let Ok(mut state) = queue.lock()
                {
                    state.failure = Some(copy_failure(error));
                }
                outcome
            })?;
        let outcome = consume(&feed);
        drop(feed);
        let video = worker
            .join()
            .map_err(|_| io::Error::other("PipeWire video worker panicked"))?;
        // A simultaneous permission, audio shutdown or consumer error takes
        // priority over a retriable timeout from the video thread.
        if let Err(error) = video
            && (outcome.is_ok() || crate::DeliveryStall::from_error(&error).is_none())
        {
            return Err(error);
        }
        outcome
    })
}

fn copy_failure(error: &io::Error) -> io::Error {
    crate::DeliveryStall::from_error(error)
        .map(crate::DeliveryStall::pipewire)
        .unwrap_or_else(|| io::Error::new(error.kind(), error.to_string()))
}

#[cfg(test)]
mod tests {
    use super::super::Format;
    use super::*;

    const LEASE: ReturnedLease = ReturnedLease {
        buffers: 3,
        held: Duration::ZERO,
    };

    fn source() -> FrameInfo {
        FrameInfo {
            received: Instant::now(),
            width: 320,
            height: 240,
            format: Format::RGB,
            stride: 960,
            timing: None,
        }
    }

    #[test]
    fn peak_receipt_retains_the_same_timestamp_pair_across_missing_headers_and_resets() {
        use super::super::{MetaHeaderFlags, timing};
        let mut queue = Queue::default();
        let start = Instant::now();
        for (index, (received, pts, cost)) in [
            (0, Some(1), 2),
            (25, Some(11), 4),
            (60, Some(31), 7),
            (95, Some(41), 3),
            (140, None, 4),
            (200, Some(80), 8),
            (280, Some(120), 9),
            (390, Some(119), 1),
        ]
        .into_iter()
        .enumerate()
        {
            let mut info = source();
            info.received = start + Duration::from_millis(received);
            let flags = if index == 6 {
                MetaHeaderFlags::DISCONT
            } else {
                MetaHeaderFlags::empty()
            };
            info.timing = pts.and_then(|ms| timing(ms * 1_000_000, index as u64, flags));
            queue.push(
                Arc::new(SoftwareFrame {
                    source: info,
                    layout: Yuv420Layout::Nv12,
                    pixels: Vec::new(),
                    conversion: Duration::from_millis(cost),
                }),
                Duration::ZERO,
                None,
                ReturnedLease {
                    buffers: index as u32 + 3,
                    held: Duration::from_millis(cost + 1),
                },
            );
        }
        let gap = queue.stats.peak_receipt_gap.unwrap();
        assert_eq!(gap.index, 2);
        assert_eq!(gap.elapsed, Duration::from_millis(35));
        assert_eq!(gap.pts_step, Duration::from_millis(20));
        assert_eq!(gap.previous_conversion, Duration::from_millis(4));
        assert_eq!(gap.previous_buffers, 4);
        assert_eq!(gap.previous_held, Duration::from_millis(5));
    }

    #[test]
    fn last_and_longest_leases_survive_missing_pts_and_a_stopped_source() {
        let mut queue = Queue::default();
        let start = Instant::now() - Duration::from_millis(500);
        for (index, held) in [15, 35, 35, 9].into_iter().enumerate() {
            let mut info = source();
            info.received = start + Duration::from_millis(index as u64 * 100);
            let conversion = Duration::from_millis(held - 1);
            queue.push(
                Arc::new(SoftwareFrame {
                    source: info,
                    layout: Yuv420Layout::Nv12,
                    pixels: Vec::new(),
                    conversion,
                }),
                Duration::ZERO,
                None,
                ReturnedLease {
                    buffers: 2 + index as u32,
                    held: Duration::from_millis(held),
                },
            );
            let last = queue.stats.last_lease.unwrap();
            assert_eq!(last.index, index as u64);
            assert_eq!(last.buffers, 2 + index as u32);
            assert_eq!(last.conversion, conversion);
            assert_eq!(last.held, Duration::from_millis(held));
            assert!(last.to_queue >= Duration::from_millis(500 - 100 * index as u64 - held));
            assert!(queue.stats.peak_receipt_gap.is_none());
        }
        let peak = queue.stats.longest_lease.unwrap();
        assert_eq!((peak.index, peak.buffers), (1, 3));
        assert_eq!(peak.held, Duration::from_millis(35));
        assert_eq!(queue.stats.dropped, 1);
    }

    #[test]
    fn percentile_rounds_up_and_accounts_for_overflow() {
        let mut hist = Histogram::default();
        let peak = Duration::from_millis(111);
        assert_eq!(hist.p95_upper(0, Duration::ZERO), Duration::ZERO);
        for _ in 0..19 {
            hist.add(Duration::from_micros(2301));
        }
        hist.add(peak);
        assert_eq!(hist.p95_upper(20, peak), Duration::from_micros(2400));
        hist.add(peak);
        assert_eq!(hist.p95_upper(21, peak), peak);
    }

    #[test]
    fn discard_oldest_without_rewriting_retained_images() {
        let mut pool = Pool::default();
        let mut queue = Queue::default();
        for i in 0..5 {
            let image = pool.acquire(source()).unwrap();
            Arc::get_mut(image).unwrap().pixels[0] = i;
            queue.push(image.clone(), Duration::ZERO, None, LEASE);
        }
        assert_eq!(queue.stats.dropped, 2);
        assert_eq!(queue.stats.frames, 5);
        assert_eq!(
            queue
                .frames
                .iter()
                .map(|frame| frame.image.pixels[0])
                .collect::<Vec<_>>(),
            [2, 3, 4]
        );
        assert_eq!(pool.0.len(), READY + 1);
    }

    #[test]
    fn per_picture_costs_follow_queue_eviction_and_pool_reuse() {
        let mut pool = Pool::default();
        let mut queue = Queue::default();
        for n in 0..5 {
            let mut source = source();
            source.received -= Duration::from_millis(100);
            let image = pool.acquire(source).unwrap();
            let frame = Arc::get_mut(image).unwrap();
            frame.source = source;
            frame.conversion = Duration::from_millis(n);
            queue.push(
                image.clone(),
                Duration::from_micros(100 + n),
                (n != 3).then(|| Duration::from_nanos(20 + n)),
                ReturnedLease {
                    buffers: 6,
                    held: Duration::from_millis(n + 1),
                },
            );
        }
        let cutoff = queue.frames[1].ready;
        queue.frames[2].ready = cutoff + Duration::from_nanos(1);
        let feed = SoftwareFeed {
            queue: Arc::new(Mutex::new(queue)),
            stop: Arc::new(AtomicBool::default()),
        };
        let mut batch = feed.ready_with_timing(cutoff);
        for n in 2..=3 {
            let (frame, time) = batch.next().unwrap().unwrap();
            assert_eq!(time.lease.index, n);
            assert_eq!(time.lease.conversion, frame.conversion);
            assert_eq!(time.cpu, Duration::from_micros(100 + n));
            assert_eq!(
                time.runnable_wait,
                (n != 3).then(|| Duration::from_nanos(20 + n))
            );
            assert_eq!(
                time.lease.held + time.lease.to_queue + time.queued,
                cutoff - frame.source.received
            );
        }
        assert!(batch.next().is_none());
        assert_eq!(feed.dropped().unwrap(), 2);
        assert_eq!(feed.stats().unwrap().last_lease.unwrap().index, 4);
    }

    #[test]
    fn timed_dequeue_keeps_the_timestamp_with_its_image() {
        let mut pool = Pool::default();
        let mut queue = Queue::default();
        let mut original = source();
        original.received -= Duration::from_secs(1);
        let first = pool.acquire(original).unwrap().clone();
        queue.push(first.clone(), Duration::ZERO, None, LEASE);
        let age = Duration::from_millis(50);
        queue.frames[0].ready -= age;
        let second = pool.acquire(source()).unwrap().clone();
        queue.push(second.clone(), Duration::ZERO, None, LEASE);
        let feed = SoftwareFeed {
            queue: Arc::new(Mutex::new(queue)),
            stop: Arc::new(AtomicBool::default()),
        };
        let (image, elapsed) = feed.try_next_timed().unwrap().unwrap();
        assert!(elapsed >= age);
        assert!(Arc::ptr_eq(&first, &image));
        assert_eq!(image.source.received, original.received);
        assert!(second.source.received > original.received);
        assert!(Arc::ptr_eq(&second, &feed.try_next().unwrap().unwrap()));
        assert!(feed.try_next_timed().unwrap().is_none());
    }

    #[test]
    fn a_poll_only_reads_images_ready_at_its_boundary() {
        let mut pool = Pool::default();
        let mut queue = Queue::default();
        let cutoff = Instant::now() - Duration::from_millis(10);
        let first = pool.acquire(source()).unwrap().clone();
        let second = pool.acquire(source()).unwrap().clone();
        queue.push(first.clone(), Duration::ZERO, None, LEASE);
        queue.frames[0].ready = cutoff;
        queue.push(second.clone(), Duration::ZERO, None, LEASE);
        let feed = SoftwareFeed {
            queue: Arc::new(Mutex::new(queue)),
            stop: Arc::new(AtomicBool::default()),
        };
        let mut batch = feed.ready_through(cutoff);
        let (image, age) = batch.next().unwrap().unwrap();
        assert!(Arc::ptr_eq(&image, &first));
        assert_eq!(age, Duration::ZERO);
        assert!(batch.next().is_none());
        let (image, _) = feed.ready_through(Instant::now()).next().unwrap().unwrap();
        assert!(Arc::ptr_eq(&image, &second));
        assert_eq!(feed.dropped().unwrap(), 0);
    }

    #[test]
    fn continuous_refill_cannot_extend_a_poll_or_hide_errors() {
        let mut pool = Pool::default();
        let feed = SoftwareFeed {
            queue: Arc::new(Mutex::new(Queue::default())),
            stop: Arc::new(AtomicBool::default()),
        };
        let cutoff = Instant::now();
        let mut batch = feed.ready_through(cutoff);
        for i in 0..=READY {
            let mut queue = feed.queue.try_lock().unwrap();
            queue.push(
                pool.acquire(source()).unwrap().clone(),
                Duration::ZERO,
                None,
                LEASE,
            );
            queue.frames.back_mut().unwrap().ready = cutoff;
            drop(queue);
            assert_eq!(batch.next().transpose().unwrap().is_some(), i < READY);
        }
        assert_eq!(pool.0.len(), 1);
        feed.check_health().unwrap();
        feed.queue.lock().unwrap().failure = Some(io::ErrorKind::BrokenPipe.into());
        assert_eq!(
            feed.check_health().unwrap_err().kind(),
            io::ErrorKind::BrokenPipe
        );
        assert_eq!(feed.queue.lock().unwrap().frames.len(), 1);
        let mut next = feed.ready_through(cutoff);
        assert!(matches!(next.next(), Some(Err(e)) if e.kind() == io::ErrorKind::BrokenPipe));
        assert!(next.next().is_none());
        assert_eq!(feed.queue.lock().unwrap().frames.len(), 1);
    }

    #[test]
    fn planar_leases_keep_their_layout_when_reused() {
        let mut pool = Pool(Vec::new(), RecordingMode::Hd60, Yuv420Layout::I420);
        let pinned = pool.acquire(source()).unwrap().clone();
        let first = pinned.pixels().as_ptr();
        assert_eq!(pinned.pixels().len(), RecordingMode::Hd60.nv12_bytes());
        assert_eq!(pinned.layout(), Yuv420Layout::I420);
        assert!(pinned.nv12().is_none());
        assert_ne!(first, pool.acquire(source()).unwrap().pixels().as_ptr());
        drop(pinned);
        let reused = pool.acquire(source()).unwrap();
        assert_eq!(reused.pixels().as_ptr(), first);
        assert!(reused.nv12().is_none());
    }

    #[test]
    fn pool_has_a_hard_limit_and_reuses_released_images() {
        let mut pool = Pool::default();
        let mut held: Vec<_> = (0..POOL)
            .map(|_| pool.acquire(source()).unwrap().clone())
            .collect();
        assert!(pool.acquire(source()).is_err());
        let last = held.last().unwrap().pixels.as_ptr();
        held.pop();
        assert_eq!(pool.acquire(source()).unwrap().pixels.as_ptr(), last);
    }
}
