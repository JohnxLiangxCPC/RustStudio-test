//! Observe the existing bounded channel without locking either media thread.
use super::{AtomicU32, AtomicU64, Control, Duration, Instant, Ordering};

/// Approximate pending A/V intervals. A frame being encoded is no longer queued.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct EncoderBacklog {
    pub waiting: u32,
    pub capacity: u32,
}

pub(crate) struct ReceiverProgress {
    capacity: u32,
    received: AtomicU32,
    registered: Instant,
    // Relative nanoseconds plus one. Zero means no interval in progress.
    active_ns: AtomicU64,
    peak_window_ns: AtomicU64,
    report: std::sync::OnceLock<String>,
    recovered: std::sync::OnceLock<String>,
}

impl Control {
    /// Linux producer retries that eventually submitted the same mixed
    /// interval. A later failed send has a separate timeout report.
    pub fn encoder_recovery_report(&self) -> Option<&str> {
        self.0.queue.get()?.recovered.get().map(String::as_str)
    }

    #[cfg(any(
        test,
        all(
            target_os = "linux",
            feature = "linux-pipewire",
            feature = "linux-codecs"
        )
    ))]
    pub(crate) fn record_queue_recovery(&self, count: u32, longest: Duration) {
        if let Some(queue) = self.0.queue.get().filter(|_| count != 0) {
            queue.recovered.get_or_init(|| {
                format!(
                    "Encoder queue recovered on {count} intervals, longest retry {:.3} ms",
                    longest.as_secs_f64() * 1_000.0
                )
            });
        }
    }

    /// Final Linux encoder measurements for this attempt. Read after join.
    /// Completed intervals may include media that could not be published.
    pub fn encoder_report(&self) -> Option<&str> {
        self.0.queue.get()?.report.get().map(String::as_str)
    }

    /// Longest time spent processing 12 consecutive frames on the Linux
    /// recording worker, excluding queue wait. None until a full window exists.
    pub fn peak_encoder_window(&self) -> Option<Duration> {
        // This scalar is independent of the receiver and submitted counters.
        let value = self.0.queue.get()?.peak_window_ns.load(Ordering::Relaxed);
        value.checked_sub(1).map(Duration::from_nanos)
    }

    /// Time spent on the current recording interval since dequeue. Includes
    /// encoding, writing and scheduling waits, but excludes idle time.
    pub fn active_encoder_time(&self) -> Option<Duration> {
        let queue = self.0.queue.get()?;
        let start = queue.active_ns.load(Ordering::Acquire).checked_sub(1)?;
        Some(
            queue
                .registered
                .elapsed()
                .saturating_sub(Duration::from_nanos(start)),
        )
    }

    /// Available only for live recording with an asynchronous encoder.
    pub fn encoder_backlog(&self) -> Option<EncoderBacklog> {
        let queue = self.0.queue.get()?;
        // A receiver can already have taken a new interval before present()
        // publishes its frame number. Never expose negative or overfull counts.
        let waiting = self
            .frames()
            .saturating_sub(queue.received.load(Ordering::Acquire));
        Some(EncoderBacklog {
            waiting: waiting.min(queue.capacity),
            capacity: queue.capacity,
        })
    }
}

#[cfg(any(
    test,
    windows,
    all(
        target_os = "linux",
        feature = "linux-codecs",
        feature = "linux-pipewire"
    )
))]
impl Control {
    /// Sample once on the producer, before teardown can drain the queue.
    /// The receiver publishes its count before the timer, and clears the
    /// timer before taking another interval. Never mix two worker frames.
    pub(crate) fn queue_timeout_detail(&self, at: Instant, retry: Duration) -> Option<String> {
        let queue = self.0.queue.get()?;
        if let Some(publication) = self.0.publication.get() {
            publication.record_queue_timeout(at, retry);
        }
        let slot = self.frames();
        let received = queue.received.load(Ordering::Acquire);
        let start = queue.active_ns.load(Ordering::Acquire).checked_sub(1);
        if queue.received.load(Ordering::Acquire) != received {
            return None;
        }
        let pending = slot.checked_sub(received)?;
        if pending > queue.capacity {
            return None;
        }
        let active = start.and_then(|ns| {
            let elapsed = at.checked_duration_since(queue.registered)?;
            Some((
                received.checked_sub(1)?,
                elapsed.checked_sub(Duration::from_nanos(ns))?,
            ))
        });
        let worker = match active {
            Some((index, elapsed)) => format!(
                "frame {index} active for {:.3} ms",
                elapsed.as_secs_f64() * 1000.0
            ),
            None => "active frame unavailable".to_owned(),
        };
        Some(format!(
            "Encoder retry timeout: slot {slot} waited {:.3} ms, {pending}/{} frames pending, {worker}",
            retry.as_secs_f64() * 1000.0,
            queue.capacity
        ))
    }

    pub(crate) fn track_queue(
        &self,
        capacity: usize,
    ) -> std::io::Result<std::sync::Arc<ReceiverProgress>> {
        self.track_queue_at(capacity, Instant::now())
    }

    pub(crate) fn track_queue_at(
        &self,
        capacity: usize,
        registered: Instant,
    ) -> std::io::Result<std::sync::Arc<ReceiverProgress>> {
        let progress = std::sync::Arc::new(ReceiverProgress {
            registered,
            active_ns: AtomicU64::new(0),
            capacity: u32::try_from(capacity).expect("bounded encoder capacity"),
            received: AtomicU32::new(0),
            peak_window_ns: AtomicU64::new(0),
            report: Default::default(),
            recovered: Default::default(),
        });
        self.0.queue.set(progress.clone()).map_err(|_| {
            std::io::Error::new(
                std::io::ErrorKind::InvalidInput,
                "Encoder queue already registered for this recording.",
            )
        })?;
        Ok(progress)
    }
}

#[cfg(any(
    test,
    windows,
    all(
        target_os = "linux",
        feature = "linux-codecs",
        feature = "linux-pipewire"
    )
))]
impl ReceiverProgress {
    #[cfg(any(
        test,
        all(
            target_os = "linux",
            feature = "linux-codecs",
            feature = "linux-pipewire"
        )
    ))]
    pub(crate) fn publish_report(&self, completed: u32, timing: &impl std::fmt::Display) {
        if completed > 0 {
            self.report.get_or_init(|| timing.to_string());
        }
    }

    #[cfg(any(
        test,
        all(
            target_os = "linux",
            feature = "linux-codecs",
            feature = "linux-pipewire"
        )
    ))]
    pub(crate) fn publish_peak(&self, peak: Duration) {
        // A single writer publishes an already accumulated, monotonic peak.
        let ns = u64::try_from(peak.as_nanos()).unwrap_or(u64::MAX);
        self.peak_window_ns
            .store(ns.saturating_add(1), Ordering::Relaxed);
    }

    /// The sole receiver holds this guard through the whole interval.
    /// Early returns must clear the timer before reporting a worker error.
    #[must_use]
    pub(crate) fn received(&self) -> impl Drop + '_ {
        self.received_at(Instant::now())
    }

    pub(crate) fn received_at(&self, now: Instant) -> impl Drop + '_ {
        struct Active<'a>(&'a AtomicU64);
        impl Drop for Active<'_> {
            fn drop(&mut self) {
                self.0.store(0, Ordering::Release);
            }
        }

        self.received.fetch_add(1, Ordering::Release);
        let ns = u64::try_from(now.duration_since(self.registered).as_nanos()).unwrap_or(u64::MAX);
        self.active_ns
            .store(ns.saturating_add(1), Ordering::Release);
        Active(&self.active_ns)
    }
}

#[cfg(test)]
use studio_platform::Yuv420Layout::Nv12;

#[test]
fn recovered_sends_belong_to_one_attempt_including_a_measured_zero() {
    let first = Control::with_preview();
    let prior = first.clone();
    let _worker = first.track_queue(12).unwrap();
    first.record_queue_recovery(0, Duration::ZERO);
    assert_eq!(prior.encoder_recovery_report(), None);
    first.record_queue_recovery(2, Duration::from_micros(43_217));
    let expected = "Encoder queue recovered on 2 intervals, longest retry 43.217 ms";
    assert_eq!(prior.encoder_recovery_report(), Some(expected));
    let retry = first.next_attempt();
    let _worker = retry.track_queue(12).unwrap();
    assert_eq!(retry.encoder_recovery_report(), None);
    retry.record_queue_recovery(1, Duration::ZERO);
    assert_eq!(
        retry.encoder_recovery_report(),
        Some("Encoder queue recovered on 1 intervals, longest retry 0.000 ms")
    );
    assert_eq!(prior.encoder_recovery_report(), Some(expected));
}

#[test]
fn receiver_can_outrun_the_capture_counter_without_leaking_into_a_retry() {
    let control = Control::with_preview();
    assert_eq!(control.encoder_backlog(), None);
    let worker = control.track_queue(6).unwrap();
    assert!(control.track_queue(12).is_err());
    let ui = control.clone();
    drop(worker.received());
    assert_eq!(ui.encoder_backlog().unwrap().waiting, 0);
    control.submitted(1);
    assert_eq!(ui.encoder_backlog().unwrap().waiting, 0);
    control.submitted(7);
    assert_eq!(
        ui.encoder_backlog(),
        Some(EncoderBacklog {
            waiting: 6,
            capacity: 6
        })
    );
    let retry = control.next_attempt();
    assert_eq!(retry.encoder_backlog(), None);
    let _new_worker = retry.track_queue(12).unwrap();
    drop(worker.received());
    assert_eq!(ui.encoder_backlog().unwrap().waiting, 5);
    assert_eq!(
        retry.encoder_backlog(),
        Some(EncoderBacklog {
            waiting: 0,
            capacity: 12
        })
    );
}

#[test]
fn preview_yields_at_half_capacity_and_resumes_on_fresh_delivery() {
    use std::time::{Duration, Instant};
    for capacity in [6, 12] {
        let control = Control::with_preview();
        let worker = control.track_queue(capacity).unwrap();
        let threshold = capacity as u32 / 2;
        let picture = vec![128; 1280 * 720 * 3 / 2];
        control.start();
        control.submitted(threshold - 1);
        control.show(0, (Nv12, &picture), Instant::now(), || Duration::ZERO);
        control.submitted(threshold);
        control.show(3, (Nv12, &[]), Instant::now(), || Duration::ZERO); // unread image
        assert!(control.take_preview().is_some());
        control.show(4, (Nv12, &[]), Instant::now(), || Duration::ZERO); // off cadence
        control.show(6, (Nv12, &[]), Instant::now(), || Duration::from_millis(34)); // already late
        assert_eq!(control.preview_skips(), 0);
        assert_eq!(control.preview_pause(), Some(super::PreviewPause::Deadline));
        assert_eq!(control.preview_deadline_skips(), 1);
        control.show(9, (Nv12, &[]), Instant::now(), || Duration::ZERO); // would panic on conversion
        assert_eq!(control.preview_pause(), Some(super::PreviewPause::Encoder));
        assert!(control.take_preview().is_none());
        drop(worker.received());
        control.show(12, (Nv12, &picture), Instant::now(), || Duration::ZERO);
        let mut pending = control.0.preview.as_ref().unwrap().lock().unwrap();
        pending.as_mut().unwrap().conversion_started = Instant::now() - Duration::from_secs(1);
        drop(pending);
        assert!(control.take_preview().is_none());
        assert!(control.preview_paused());
        control.show(15, (Nv12, &picture), Instant::now(), || Duration::ZERO);
        assert!(control.take_preview().is_some());
        assert!(!control.preview_paused());
        assert_eq!(control.preview_skips(), 1);
        assert_eq!(control.early_encoder_skips(), 0);
        assert_eq!(control.next_attempt().preview_skips(), 0);
    }
}

#[test]
fn final_report_excludes_empty_attempts_and_does_not_follow_retries() {
    let take = Control::with_preview();
    assert_eq!(take.encoder_report(), None);
    let worker = take.track_queue(12).unwrap();
    let ui = take.clone();
    worker.publish_report(0, &"preview");
    assert_eq!(ui.encoder_report(), None);
    let retry = take.next_attempt();
    let other = retry.track_queue(12).unwrap();
    worker.publish_report(1, &"original");
    worker.publish_report(2, &"duplicate");
    drop(worker);
    assert_eq!(ui.encoder_report(), Some("original"));
    assert_eq!(retry.encoder_report(), None);
    other.publish_report(3, &"retry");
    assert_eq!(ui.encoder_report(), Some("original"));
    assert_eq!(retry.encoder_report(), Some("retry"));
}

#[test]
fn encoder_peak_only_belongs_to_the_registered_attempt() {
    let take = Control::with_preview();
    assert_eq!(take.peak_encoder_window(), None);
    let worker = take.track_queue(12).unwrap();
    let ui = take.clone();
    assert_eq!(ui.peak_encoder_window(), None);
    worker.publish_peak(Duration::ZERO);
    assert_eq!(ui.peak_encoder_window(), Some(Duration::ZERO));
    let retry = take.next_attempt();
    let _new_worker = retry.track_queue(12).unwrap();
    let peak = Duration::from_nanos(400_000_001);
    worker.publish_peak(peak);
    assert_eq!(ui.peak_encoder_window(), Some(peak));
    assert_eq!(retry.peak_encoder_window(), None);
}

#[test]
fn worker_timer_excludes_idle_and_clears_on_failure_and_retry() {
    let take = Control::with_preview();
    assert_eq!(take.active_encoder_time(), None);
    let start = Instant::now() - Duration::from_millis(250);
    let worker = take.track_queue_at(12, start).unwrap();
    let ui = take.clone();
    assert_eq!(ui.active_encoder_time(), None);
    let fail = || -> Result<(), ()> {
        let _active = worker.received_at(start);
        assert!(ui.active_encoder_time().unwrap() >= Duration::from_millis(250));
        let retry = take.next_attempt();
        let _other = retry.track_queue(12).unwrap();
        assert_eq!(retry.active_encoder_time(), None);
        Err(())
    };
    assert!(fail().is_err());
    assert_eq!(ui.active_encoder_time(), None);
    let active = worker.received();
    assert!(ui.active_encoder_time().is_some());
    drop(active);
    assert_eq!(ui.active_encoder_time(), None);
}

#[test]
fn one_busy_interval_yields_only_eligible_thumbnails_with_waiting_media() {
    use super::{PreviewImage, PreviewPause, Shared};
    use crate::RecordingMode::{Hd30, Hd60};
    for (mode, capacity) in [(Hd30, 6), (Hd30, 12), (Hd60, 12)] {
        let take = Control(std::sync::Arc::new(Shared::preview(mode)));
        let start = Instant::now() - PreviewImage::INTERVAL;
        let worker = take.track_queue_at(capacity, start).unwrap();
        let step = mode.fps() / PreviewImage::FPS;
        let picture = vec![128; 1280 * 720 * 3 / 2];
        let show =
            |slot, pixels: &[u8], late| take.show(slot, (Nv12, pixels), Instant::now(), || late);
        take.start();
        take.submitted(1);
        let active = worker.received_at(start);
        // No pending media yet. Retain this thumbnail until it is read.
        assert!(show(0, &picture, Duration::ZERO).is_some());
        take.submitted(2);
        assert!(show(step, &[], Duration::ZERO).is_none());
        assert!(take.take_preview().is_some());
        assert!(show(step + 1, &[], Duration::ZERO).is_none());
        assert!(show(2 * step, &[], Duration::from_millis(34)).is_none());
        assert_eq!(take.preview_pause(), Some(PreviewPause::Deadline));
        assert_eq!(take.early_encoder_skips(), 0);
        assert!(show(3 * step, &[], Duration::ZERO).is_none());
        assert_eq!(take.preview_pause(), Some(PreviewPause::Encoder));
        assert_eq!(take.encoder_backlog().unwrap().waiting, 1);
        assert_eq!(take.early_encoder_skips(), 1);
        assert_eq!(take.preview_skips(), 1);
        assert_eq!(take.preview_deadline_skips(), 1);
        assert_eq!(take.next_attempt().early_encoder_skips(), 0);
        drop(active);
        assert!(show(4 * step, &picture, Duration::ZERO).is_some());
        assert!(take.preview_paused());
        assert!(take.take_preview().is_some());
        assert!(!take.preview_paused());
    }
}
