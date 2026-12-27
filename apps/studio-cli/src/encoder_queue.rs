//! On a short encoder stall retain only the interval already mixed. The
//! producer still services both audio inputs against the original deadline.
use std::{
    io,
    sync::mpsc::{Receiver, RecvTimeoutError, SyncSender, TrySendError, sync_channel},
    time::{Duration, Instant},
};

#[cfg(any(test, windows))]
pub(super) const WINDOWS_CAPACITY: usize = 6;

/// Only a bare channel disconnect is a consequence of the worker
/// exiting. Keep real input errors, including a failed cleanup.
pub(super) fn joined<T, U>(capture: &io::Result<T>, worker: io::Result<U>) -> io::Result<U> {
    match (capture, worker) {
        (Err(input), Err(error))
            if input.kind() != io::ErrorKind::BrokenPipe || input.get_ref().is_some() =>
        {
            Err(studio_core::recording::RecordingProgress::worker_failure(
                input, error,
            ))
        }
        (_, result) => result,
    }
}

#[cfg(any(windows, test))]
pub(super) fn windows_result(
    capture: io::Result<()>,
    worker: io::Result<Option<u32>>,
) -> io::Result<u32> {
    let result = joined(&capture, worker)?;
    match (capture, result) {
        (Err(error), Some(0))
            if error.kind() == io::ErrorKind::BrokenPipe && error.get_ref().is_none() =>
        {
            Ok(0)
        }
        (Err(error), _) => Err(error),
        (Ok(()), None) => Err(io::Error::other("capture ended without finalization")),
        (Ok(()), Some(count)) => Ok(count),
    }
}

/// An explicit end marker follows every accepted interval. A disconnected
/// producer still signals an abort and must not publish its partial file.
#[cfg(any(windows, test))]
pub(super) enum WindowsItem<T> {
    Frame(T),
    Finish,
    FinishPrefix(u32),
}

#[cfg(any(windows, test))]
impl<T> WindowsItem<T> {
    pub fn into_frame(self, received: u32) -> io::Result<Option<T>> {
        match self {
            Self::Frame(frame) => Ok(Some(frame)),
            Self::Finish => Ok(None),
            Self::FinishPrefix(n) if n == received && n != 0 => Ok(None),
            Self::FinishPrefix(_) => Err(io::Error::other("Incomplete Windows encoder drain")),
        }
    }
}

/// Called only after the producer has closed the capture devices. A cleanup
/// error strips the typed deadline and thus cannot request a prefix finish.
#[cfg(any(windows, test))]
pub(super) fn windows_stop<T>(
    mut capture: io::Result<()>,
    submitted: u32,
    tx: SyncSender<(Instant, WindowsItem<T>)>,
    join: impl FnOnce() -> io::Result<Option<u32>>,
) -> io::Result<u32> {
    let deadline = capture
        .as_mut()
        .err()
        .and_then(|error| error.get_mut())
        .and_then(|cause| cause.downcast_mut::<DrainableFailure>())
        .filter(|_| submitted > 0);
    if let Some(failure) = deadline {
        let sent = tx
            .send((Instant::now(), WindowsItem::FinishPrefix(submitted)))
            .is_ok();
        drop(tx);
        let worker = join();
        match worker {
            Ok(Some(1..)) if sent => failure.saved = Some(submitted),
            Ok(_) => {
                return windows_result(
                    capture,
                    Err(io::Error::other(
                        "Windows encoder did not finalize the submitted frames",
                    )),
                );
            }
            Err(_) => {}
        }
        return windows_result(capture, worker);
    }
    let capture = capture.and_then(|()| {
        tx.send((Instant::now(), WindowsItem::Finish))
            .map_err(|_| io::Error::from(io::ErrorKind::BrokenPipe))
    });
    drop(tx);
    windows_result(capture, join())
}

/// The encoder never waits on this channel. One pending notification is
/// sufficient since only one producer retries and try_send checks capacity.
pub(super) struct Vacancies(Receiver<()>);

pub(super) fn vacancies() -> (SyncSender<()>, Vacancies) {
    let (tx, rx) = sync_channel(1);
    (tx, Vacancies(rx))
}

impl Vacancies {
    fn budget(now: Instant, deadline: Instant) -> Duration {
        deadline
            .saturating_duration_since(now)
            .min(Duration::from_millis(10))
    }

    /// Wake on a dequeue, but never wait longer than one audio block.
    /// Even on a timeout service the pending audio without a second wait.
    #[cfg(any(windows, test))]
    pub fn wait(
        &self,
        deadline: Instant,
        mut audio: impl FnMut(Instant) -> io::Result<()>,
    ) -> io::Result<()> {
        self.receive(deadline)?;
        audio(Instant::now())
    }

    /// A notification is a hint. Only a successful send reserves a slot.
    pub fn receive(&self, deadline: Instant) -> io::Result<bool> {
        let budget = Self::budget(Instant::now(), deadline);
        match self.0.recv_timeout(budget) {
            Ok(()) => Ok(true),
            Err(RecvTimeoutError::Timeout) => Ok(false),
            Err(RecvTimeoutError::Disconnected) => Err(io::ErrorKind::BrokenPipe.into()),
        }
    }
}

// Keep the exact failed handoff distinct from a late wake, input stall or
// teardown failure. Preserve the typed cause for an explicit quality retry.
#[derive(Debug)]
struct DrainableFailure {
    cause: io::Error,
    retry_detail: Option<String>,
    saved: Option<u32>,
}

impl std::error::Error for DrainableFailure {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        Some(&self.cause)
    }
}

impl std::fmt::Display for DrainableFailure {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        self.cause.fmt(f)?;
        if let Some(detail) = &self.retry_detail {
            write!(f, "\n{detail}")?;
        }
        if let Some(frames) = self.saved {
            write!(
                f,
                "\nRecording stopped early. Saved all {frames} submitted frames."
            )?;
        }
        Ok(())
    }
}

/// Mark a known interruption before the capture resources are closed.
/// A cleanup error replaces this marker and prevents finalization.
pub(super) fn preserve_submitted(cause: io::Error) -> io::Error {
    drainable(cause, None)
}

fn drainable(cause: io::Error, retry_detail: Option<String>) -> io::Error {
    io::Error::new(
        cause.kind(),
        DrainableFailure {
            cause,
            retry_detail,
            saved: None,
        },
    )
}

/// Mark only an overflow returned by the active mixer. An error first
/// observed while closing the devices must not authorize a final drain.
#[cfg(all(
    target_os = "linux",
    feature = "linux-codecs",
    feature = "linux-pipewire"
))]
pub(super) fn capture_failure(error: io::Error) -> io::Error {
    if error
        .get_ref()
        .is_some_and(|e| e.is::<studio_platform::linux::audio::DispatchOverflow>())
    {
        preserve_submitted(error)
    } else {
        error
    }
}

/// Only a marked interruption survives a clean capture shutdown.
/// Never turn an interrupted recording into a successful full take.
#[cfg(all(
    target_os = "linux",
    feature = "linux-codecs",
    feature = "linux-pipewire"
))]
pub(super) fn finish_accepted(
    mut failure: io::Error,
    submitted: u32,
    encoded: u32,
    finish: impl FnOnce(u32) -> io::Result<u32>,
) -> io::Error {
    let Some(queue) = failure
        .get_mut()
        .and_then(|e| e.downcast_mut::<DrainableFailure>())
    else {
        return failure;
    };
    if submitted != encoded {
        return studio_core::recording::RecordingProgress::worker_failure(
            &failure,
            io::Error::other("Incomplete encoder drain after capture interruption"),
        );
    }
    if submitted != 0 {
        if let Err(error) = finish(submitted) {
            return studio_core::recording::RecordingProgress::worker_failure(&failure, error);
        }
        queue.saved = Some(submitted);
    }
    failure
}

#[derive(Default)]
pub(super) struct Pressure<'a> {
    pub control: Option<&'a crate::Control>,
    pub mode: studio_core::recording::RecordingMode,
    pub hardware: Option<&'static str>,
    pub recovered: u32,
    pub longest: Duration,
}

impl Pressure<'_> {
    pub fn submit<T>(
        &mut self,
        tx: &SyncSender<(Instant, T)>,
        mut interval: T,
        deadline: Instant,
        mut now: impl FnMut() -> Instant,
        mut poll: impl FnMut() -> io::Result<()>,
    ) -> io::Result<()> {
        let start = now();
        let mut sent = start;
        let mut retried = false;
        loop {
            if sent > deadline {
                // The effective retry includes audio polling and scheduling.
                // A late first attempt never encountered a full channel.
                let detail = self.control.filter(|_| retried).and_then(|control| {
                    control.queue_timeout_detail(sent, sent.duration_since(start))
                });
                let error = crate::playout::deadline_error(
                    self.mode,
                    self.hardware,
                    if retried {
                        crate::PlayoutDeadline::EncoderQueue
                    } else {
                        crate::PlayoutDeadline::BeforeSubmission
                    },
                    sent.duration_since(deadline),
                );
                // Whether the channel was full or the first attempt was
                // already late, this interval never reached the encoder.
                // Only a fully drained worker may finish the earlier intervals.
                return Err(drainable(error, detail));
            }
            match tx.try_send((sent, interval)) {
                Ok(()) => {
                    if retried {
                        self.recovered += 1;
                        self.longest = self.longest.max(sent.duration_since(start));
                    }
                    return Ok(());
                }
                Err(TrySendError::Disconnected(_)) => return Err(io::ErrorKind::BrokenPipe.into()),
                Err(TrySendError::Full((_, pending))) => interval = pending,
            }
            retried = true;
            poll()?;
            sent = now();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::Cell;

    use crate::playout::MAX_LATENESS;

    #[test]
    fn encoder_wakeup_is_bounded_by_the_original_deadline_and_one_audio_block() {
        let now = Instant::now();
        let ms = Duration::from_millis;
        assert_eq!(Vacancies::budget(now, now + ms(50)), ms(10));
        assert_eq!(Vacancies::budget(now, now + ms(3)), ms(3));
        assert_eq!(Vacancies::budget(now, now - ms(1)), Duration::ZERO);
        let (notify, slots) = vacancies();
        notify.try_send(()).unwrap();
        assert!(matches!(notify.try_send(()), Err(TrySendError::Full(()))));
        let mut polls = 0;
        for _ in 0..2 {
            slots
                .wait(now, |deadline| {
                    assert!(deadline <= Instant::now());
                    polls += 1;
                    Ok(())
                })
                .unwrap();
        }
        assert_eq!(polls, 2);
        assert!(!slots.receive(now).unwrap());
        notify.try_send(()).unwrap();
        assert!(slots.receive(now).unwrap());
        drop(notify);
        assert_eq!(
            slots.wait(now, |_| panic!()).unwrap_err().kind(),
            io::ErrorKind::BrokenPipe
        );
    }

    #[test]
    fn a_coalesced_notification_cannot_bypass_queue_capacity() {
        let (tx, rx) = sync_channel(1);
        let (notify, slots) = vacancies();
        let start = Instant::now();
        tx.send((start, 1)).unwrap();
        notify.try_send(()).unwrap(); // Left over from a previous interval.
        let mut pressure = Pressure::default();
        let mut polls = 0;
        pressure
            .submit(
                &tx,
                2,
                start + Duration::from_millis(100),
                || start,
                || {
                    slots.wait(start, |_| {
                        polls += 1;
                        if polls == 2 {
                            assert_eq!(rx.try_recv().unwrap().1, 1);
                            notify.try_send(()).unwrap();
                        }
                        Ok(())
                    })
                },
            )
            .unwrap();
        assert_eq!((polls, pressure.recovered), (2, 1));
        assert_eq!(rx.try_recv().unwrap().1, 2);
    }

    // Hold the consumer until the specified time, then release one slot.
    // Feed 30 fps up to and including the first blocked submission.
    fn burst(capacity: usize, stall_ms: u64) -> io::Result<Pressure<'static>> {
        let (tx, rx) = sync_channel(capacity);
        let start = Instant::now();
        let resume = start + Duration::from_millis(stall_ms);
        let mut pressure = Pressure::default();
        for slot in 0..=capacity {
            let due = start + Duration::from_nanos(slot as u64 * 1_000_000_000 / 30);
            let clock = Cell::new(due);
            pressure.submit(
                &tx,
                slot,
                due + MAX_LATENESS,
                || clock.get(),
                || {
                    clock.set(clock.get() + Duration::from_millis(1));
                    if clock.get() == resume {
                        assert_eq!(rx.try_recv().unwrap().1, 0);
                    }
                    Ok(())
                },
            )?;
        }
        drop(tx);
        assert!(rx.into_iter().map(|(_, slot)| slot).eq(1..=capacity));
        Ok(pressure)
    }

    #[test]
    fn windows_six_slot_queue_can_wait_only_until_the_original_deadline() {
        let recovered = burst(WINDOWS_CAPACITY, 250).unwrap();
        assert_eq!(recovered.recovered, 1);
        assert_eq!(recovered.longest, Duration::from_millis(50));
        assert_eq!(burst(WINDOWS_CAPACITY, 300).unwrap().longest, MAX_LATENESS);
        assert_eq!(
            burst(WINDOWS_CAPACITY, 301).err().unwrap().kind(),
            io::ErrorKind::TimedOut
        );
    }

    #[cfg(all(
        target_os = "linux",
        feature = "linux-pipewire",
        feature = "linux-codecs"
    ))]
    #[test]
    fn absorb_a_short_burst_without_extending_the_playout_deadline() {
        use studio_platform::linux::video::ENCODER_QUEUE_CAPACITY;
        assert_eq!(burst(6, 450).err().unwrap().kind(), io::ErrorKind::TimedOut);
        let recovered = burst(ENCODER_QUEUE_CAPACITY, 450).unwrap();
        assert_eq!(recovered.recovered, 1);
        assert_eq!(recovered.longest, Duration::from_millis(50));
        assert_eq!(
            burst(ENCODER_QUEUE_CAPACITY, 501).err().unwrap().kind(),
            io::ErrorKind::TimedOut
        );
    }

    #[test]
    fn only_a_successful_retry_advances_the_recording_clock() {
        for delay in [100, 101] {
            let control = crate::Control::with_profile(crate::RecordingProfile::FullHd30);
            let (tx, rx) = sync_channel(WINDOWS_CAPACITY);
            let due = Instant::now();
            for index in 0..WINDOWS_CAPACITY as u32 {
                tx.send((due, Some(index))).unwrap();
                control.submitted(index + 1);
            }
            let clock = Cell::new(due);
            let mut pressure = Pressure {
                mode: control.profile().mode(),
                ..Pressure::default()
            };
            let slot = control.frames();
            let result = control.present(
                slot,
                (studio_platform::Yuv420Layout::Nv12, &[]),
                clock.get(),
                || due,
                false,
                || {
                    pressure.submit(
                        &tx,
                        Some(slot),
                        due + MAX_LATENESS,
                        || clock.get(),
                        || {
                            assert_eq!(control.frames(), slot);
                            assert_eq!(rx.try_recv().unwrap().1, Some(0));
                            clock.set(due + Duration::from_millis(delay));
                            Ok(())
                        },
                    )
                },
            );
            if delay == 100 {
                result.unwrap();
                assert_eq!(control.frames(), slot + 1);
                assert_eq!(pressure.recovered, 1);
            } else {
                let error = result.unwrap_err();
                assert_eq!(control.frames(), slot);
                assert_eq!(pressure.recovered, 0);
                assert_eq!(
                    crate::suggested_profile(&error),
                    Some(crate::RecordingProfile::Hd30)
                );
                assert!(error.to_string().contains("queue full"));
            }
            drop(tx);
            assert!(
                rx.into_iter()
                    .map(|(_, n)| n.unwrap())
                    .eq(1..control.frames())
            );
        }
    }

    #[test]
    fn retry_the_same_interval_in_order_while_servicing_audio() {
        let (tx, rx) = sync_channel(6);
        let start = Instant::now();
        for i in 0..6 {
            tx.send((start, Box::new(i))).unwrap();
        }
        let clock = Cell::new(start);
        let mut pressure = Pressure::default();
        let deadline = start + Duration::from_millis(30);
        let pending = Box::new(6);
        let address = std::ptr::from_ref(&*pending);
        pressure
            .submit(
                &tx,
                pending,
                deadline,
                || clock.get(),
                || {
                    clock.set(clock.get() + Duration::from_millis(10));
                    if clock.get() == deadline {
                        assert_eq!(*rx.try_recv().unwrap().1, 0);
                    }
                    Ok(())
                },
            )
            .unwrap();
        assert_eq!(pressure.recovered, 1);
        assert_eq!(pressure.longest, Duration::from_millis(30));
        for i in 1..6 {
            assert_eq!(*rx.try_recv().unwrap().1, i);
        }
        let (sent, received) = rx.try_recv().unwrap();
        assert_eq!(sent, deadline);
        assert_eq!(std::ptr::from_ref(&*received), address);
        assert!(rx.try_recv().is_err());
    }

    #[test]
    #[cfg(target_os = "linux")]
    fn a_hardware_queue_timeout_never_claims_a_software_failure() {
        let (tx, _rx) = sync_channel(1);
        let start = Instant::now();
        tx.send((start, 0)).unwrap();
        let clock = Cell::new(start);
        let mut pressure = Pressure {
            mode: studio_core::recording::RecordingMode::FullHd30,
            hardware: Some("vah264enc"),
            ..Pressure::default()
        };
        let error = pressure
            .submit(
                &tx,
                1,
                start,
                || clock.get(),
                || {
                    clock.set(start + Duration::from_millis(1));
                    Ok(())
                },
            )
            .unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::TimedOut);
        assert!(error.to_string().contains("hardware encoder queue full"));
        assert!(
            error
                .to_string()
                .contains("vah264enc 1080p30 missed the 100 ms")
        );
        assert_eq!(crate::suggested_profile(&error), None);
    }

    #[test]
    fn no_deadline_extension_or_late_delivery_even_if_space_appears() {
        let (tx, rx) = sync_channel(1);
        let start = Instant::now();
        tx.send((start, 0)).unwrap();
        let clock = Cell::new(start);
        let mut pressure = Pressure::default();
        let error = pressure
            .submit(
                &tx,
                1,
                start + Duration::from_millis(4),
                || clock.get(),
                || {
                    rx.try_recv().unwrap();
                    clock.set(start + Duration::from_millis(10));
                    Ok(())
                },
            )
            .unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::TimedOut);
        assert!(error.to_string().contains("queue full"));
        assert!(
            error
                .to_string()
                .contains("100 ms playout limit by 6.000 ms")
        );
        assert!(!error.to_string().contains("select 720p30"));
        assert!(rx.try_recv().is_err());
        assert_eq!(pressure.recovered, 0);
    }

    #[test]
    fn high_rate_queue_deadlines_keep_the_selected_mode_and_backend() {
        use studio_core::recording::RecordingMode;
        for mode in [RecordingMode::Hd60, RecordingMode::FullHd60] {
            for hardware in [None, Some("vah264enc")] {
                let (tx, rx) = sync_channel(1);
                let start = Instant::now();
                tx.send((start, 0)).unwrap();
                let mut pressure = Pressure {
                    mode,
                    hardware,
                    ..Default::default()
                };
                let mut times = [start, start + Duration::from_millis(1)].into_iter();
                let error = pressure
                    .submit(&tx, 1, start, || times.next().unwrap(), || Ok(()))
                    .unwrap_err();
                assert_eq!(error.kind(), io::ErrorKind::TimedOut);
                let message = error.to_string();
                assert_eq!(
                    crate::PlayoutDeadline::from_error(&error),
                    Some(crate::PlayoutDeadline::EncoderQueue)
                );
                assert_eq!(
                    crate::PlayoutDeadline::from_error(&io::Error::new(
                        io::ErrorKind::TimedOut,
                        message.clone()
                    )),
                    None
                );
                assert!(message.contains(mode.name()) && message.contains("queue full"));
                assert!(message.contains(hardware.unwrap_or("Software")));
                assert_eq!(message.contains("try 30 fps"), hardware.is_none());
                assert_eq!(crate::suggested_profile(&error), None);
                assert_eq!(rx.try_recv().unwrap(), (start, 0));
                assert!(rx.try_recv().is_err());
            }
        }
    }

    #[test]
    fn retry_timeout_remembers_the_active_worker_before_drain() {
        for capacity in [WINDOWS_CAPACITY, 12] {
            let control = crate::Control::default();
            let start = Instant::now();
            let worker = control.track_queue_at(capacity, start).unwrap();
            let (tx, rx) = sync_channel(capacity);
            let mut pressure = Pressure {
                control: Some(&control),
                ..Default::default()
            };
            tx.try_send((start, 0)).unwrap();
            let (_, 0) = rx.try_recv().unwrap() else {
                unreachable!()
            };
            let active = worker.received_at(start);
            for slot in 1..=capacity {
                tx.try_send((start, slot)).unwrap();
            }
            let refused = capacity + 1;
            control.submitted(refused as u32);
            let deadline = start + Duration::from_millis(500);
            let mut times = [
                deadline - Duration::from_millis(80),
                deadline + Duration::from_micros(250),
            ]
            .into_iter();
            let failure = pressure
                .submit(&tx, refused, deadline, || times.next().unwrap(), || Ok(()))
                .unwrap_err();
            drop(active);
            for slot in 1..=capacity {
                let _next = worker.received_at(deadline + Duration::from_secs(1));
                assert_eq!(rx.try_recv().unwrap().1, slot);
            }
            assert!(rx.try_recv().is_err());
            assert_eq!(control.encoder_backlog().unwrap().waiting, 0);
            assert_eq!(pressure.recovered, 0);
            assert!(failure.to_string().contains(&format!(
                "\nEncoder retry timeout: slot {refused} waited 80.250 ms, {capacity}/{capacity} frames pending, frame 0 active for 500.250 ms"
            )));
        }
    }

    #[test]
    fn retry_timeout_can_follow_a_dequeue_during_the_final_poll() {
        let control = crate::Control::default();
        let start = Instant::now();
        let worker = control.track_queue_at(1, start).unwrap();
        let (tx, rx) = sync_channel(1);
        tx.try_send((start, 0)).unwrap();
        control.submitted(1);
        let mut times = [start, start + Duration::from_millis(101)].into_iter();
        let failure = Pressure {
            control: Some(&control),
            ..Default::default()
        }
        .submit(
            &tx,
            1,
            start + MAX_LATENESS,
            || times.next().unwrap(),
            || {
                rx.try_recv().unwrap();
                drop(worker.received_at(start + MAX_LATENESS));
                Ok(())
            },
        )
        .unwrap_err();
        assert!(failure.to_string().contains(
            "Encoder retry timeout: slot 1 waited 101.000 ms, 0/1 frames pending, active frame unavailable"
        ));
        assert!(rx.try_recv().is_err());
    }

    #[test]
    fn expired_first_attempt_reports_profile_without_blame_on_queue() {
        let (tx, rx) = sync_channel(1);
        let start = Instant::now();
        let control = crate::Control::default();
        control.track_queue(1).unwrap();
        let mut pressure = Pressure {
            control: Some(&control),
            mode: studio_core::recording::RecordingMode::FullHd30,
            ..Pressure::default()
        };
        let error = pressure
            .submit(
                &tx,
                1,
                start,
                || start + Duration::from_micros(1500),
                || panic!(),
            )
            .unwrap_err();
        let message = error.to_string();
        assert!(message.contains("before encoder submission"));
        assert!(!message.contains("Encoder retry timeout"));
        assert!(message.contains("1080p30 missed the 100 ms playout limit by 1.500 ms"));
        assert!(message.contains("select 720p30"));
        assert_eq!(
            crate::suggested_profile(&error),
            Some(crate::RecordingProfile::Hd30)
        );
        assert!(rx.try_recv().is_err());
    }

    #[test]
    fn audio_and_worker_failures_stop_retrying() {
        let (tx, rx) = sync_channel(1);
        let start = Instant::now();
        tx.send((start, 0)).unwrap();
        let mut pressure = Pressure::default();
        let error = pressure
            .submit(
                &tx,
                1,
                start,
                || start,
                || Err(io::Error::other("audio stopped")),
            )
            .unwrap_err();
        assert_eq!(error.to_string(), "audio stopped");
        drop(rx);
        let error = pressure
            .submit(&tx, 1, start, || start, || panic!("worker gone"))
            .unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::BrokenPipe);
    }
}

#[test]
fn windows_deadline_marker_follows_the_accepted_prefix_and_requires_publication() {
    use studio_core::recording::RecordingMode;
    let timeout = || {
        let (tx, _rx) = sync_channel(1);
        let due = Instant::now();
        Pressure {
            mode: RecordingMode::FullHd30,
            ..Default::default()
        }
        .submit(
            &tx,
            (),
            due,
            || due + Duration::from_millis(2),
            || panic!("no retry"),
        )
        .unwrap_err()
    };
    for (received, published) in [(2, true), (1, true), (3, true), (2, false)] {
        let (tx, rx) = sync_channel(WINDOWS_CAPACITY);
        for i in 0..received {
            tx.send((Instant::now(), WindowsItem::Frame(i))).unwrap();
        }
        let failure = windows_stop(Err(timeout()), 2, tx, || {
            for i in 0..received {
                assert_eq!(rx.recv().unwrap().1.into_frame(i)?, Some(i));
            }
            assert_eq!(rx.recv().unwrap().1.into_frame(received)?, None);
            assert!(rx.recv().is_err());
            if !published {
                return Err(io::ErrorKind::StorageFull.into());
            }
            Ok(Some(1))
        })
        .unwrap_err();
        let saved = received == 2 && published;
        assert_eq!(
            failure
                .to_string()
                .contains("Saved all 2 submitted frames."),
            saved
        );
        assert_eq!(crate::suggested_profile(&failure).is_some(), saved);
        if !published {
            assert_eq!(failure.kind(), io::ErrorKind::StorageFull);
        } else if !saved {
            assert!(
                failure
                    .to_string()
                    .contains("Incomplete Windows encoder drain")
            );
        } else {
            assert_eq!(failure.kind(), io::ErrorKind::TimedOut);
        }
    }
    for result in [
        Ok(None),
        Ok(Some(0)),
        Err(io::Error::other("encoder failed")),
    ] {
        let (tx, _rx) = sync_channel::<(Instant, WindowsItem<()>)>(1);
        let error = windows_stop(Err(timeout()), 2, tx, || result).unwrap_err();
        assert!(!error.to_string().contains("Saved"));
        assert_eq!(crate::suggested_profile(&error), None);
    }
    let (tx, rx) = sync_channel::<(Instant, WindowsItem<()>)>(1);
    drop(rx);
    let closed = windows_stop(Err(timeout()), 2, tx, || Ok(Some(1))).unwrap_err();
    assert!(!closed.to_string().contains("Saved"));
}

#[test]
fn windows_closes_without_end_marker_on_cleanup_failure_stall_or_empty_timeout() {
    use studio_platform::DeliveryStall;
    let timeout = || preserve_submitted(io::Error::new(io::ErrorKind::TimedOut, "deadline"));
    let cleanup = studio_platform::after_capture_cleanup::<(), 1>(
        Err(timeout()),
        [Err(io::Error::other("source close failed"))],
    )
    .unwrap_err();
    for (submitted, failure) in [
        (0, timeout()),
        (3, cleanup),
        (3, io::Error::new(io::ErrorKind::TimedOut, "deadline")),
        (
            3,
            io::Error::new(io::ErrorKind::TimedOut, DeliveryStall::Screen),
        ),
    ] {
        let stall = DeliveryStall::from_error(&failure);
        let (tx, rx) = sync_channel::<(Instant, WindowsItem<()>)>(1);
        let result = windows_stop(Err(failure), submitted, tx, || {
            assert!(rx.recv().is_err());
            Ok(None)
        })
        .unwrap_err();
        assert!(!result.to_string().contains("Saved"));
        assert_eq!(DeliveryStall::from_error(&result), stall);
    }
    let (tx, rx) = sync_channel::<(Instant, WindowsItem<()>)>(1);
    assert_eq!(
        windows_stop(Ok(()), 0, tx, || {
            assert!(matches!(rx.recv().unwrap().1, WindowsItem::Finish));
            Ok(Some(0))
        })
        .unwrap(),
        0
    );
}

#[test]
fn windows_capture_abort_retains_a_stall_only_when_the_worker_had_no_other_error() {
    use studio_platform::DeliveryStall;
    let stall = || io::Error::new(io::ErrorKind::TimedOut, DeliveryStall::Screen);
    let aborted = windows_result(Err(stall()), Ok(None)).unwrap_err();
    assert_eq!(
        DeliveryStall::from_error(&aborted),
        Some(DeliveryStall::Screen)
    );
    for message in ["codec failed", "disk full", "encoder worker panicked"] {
        let both = windows_result(Err(stall()), Err(io::Error::other(message))).unwrap_err();
        assert!(both.to_string().contains(&stall().to_string()));
        assert!(both.to_string().contains(message));
        assert_eq!(DeliveryStall::from_error(&both), None);
    }
    assert!(windows_result(Ok(()), Ok(None)).is_err());
    assert_eq!(windows_result(Ok(()), Ok(Some(3))).unwrap(), 3);
}

#[test]
fn windows_startup_disconnect_preserves_cancellation_or_reports_the_worker_error() {
    let closed = || Err(io::Error::from(io::ErrorKind::BrokenPipe));
    assert_eq!(windows_result(closed(), Ok(Some(0))).unwrap(), 0);
    assert_eq!(
        windows_result(closed(), Err(io::Error::other("preflight failed")))
            .unwrap_err()
            .to_string(),
        "preflight failed"
    );
    assert!(windows_result(closed(), Ok(None)).is_err());
    assert!(windows_result(closed(), Ok(Some(1))).is_err());
}

#[test]
fn concurrent_capture_failure_preserves_the_capacity_reading_without_retrying() {
    use studio_core::recording::{RecordingSession, StorageIssue, StorageShortfall};
    let path = std::env::temp_dir().join(format!("studio-shortfall-{}", std::process::id()));
    let session = RecordingSession::new(&path).unwrap();
    let progress = session.progress();
    let mode = crate::RecordingMode::FullHd30;
    let timeout = crate::playout::deadline_error(
        mode,
        None,
        crate::PlayoutDeadline::EncoderQueue,
        Duration::ZERO,
    );
    let input = timeout.to_string();
    let capture: io::Result<()> = Err(timeout);
    let worker = session
        .preflight(30, |_| Ok(17))
        .map_err(|e| progress.storage_failure(e));
    let error = progress.failure(joined(&capture, worker).unwrap_err());
    let reading = StorageShortfall::from_error(&error).expect("retain original capacity");
    assert_eq!(reading.available, 17);
    assert_eq!(reading.parent, path.parent().unwrap());
    assert_eq!(StorageIssue::from_error(&error), Some(StorageIssue::Space));
    assert_eq!(crate::suggested_profile(&error), None);
    let report = error.to_string();
    assert!(report.starts_with(&input));
    for line in [
        "Encoder worker failed:",
        "only 17 available",
        "No MP4 published.",
        "Free space",
    ] {
        assert_eq!(report.matches(line).count(), 1, "{report}");
    }
    assert!(!path.exists());
}

#[test]
fn worker_failure_vetoes_quality_retry_and_keeps_cleanup_errors() {
    let mode = crate::RecordingMode::FullHd30;
    let timeout = crate::playout::deadline_error(
        mode,
        None,
        crate::PlayoutDeadline::EncoderQueue,
        Duration::ZERO,
    );
    assert!(crate::suggested_profile(&timeout).is_some());
    for problem in [
        timeout,
        io::Error::new(io::ErrorKind::BrokenPipe, "cleanup failed"),
    ] {
        let text = problem.to_string();
        let capture: io::Result<()> = Err(problem);
        let worker: io::Result<()> = Err(io::Error::from(io::ErrorKind::StorageFull));
        let both = joined(&capture, worker).unwrap_err();
        assert_eq!(both.kind(), io::ErrorKind::StorageFull);
        assert_eq!(crate::suggested_profile(&both), None);
        assert_eq!(crate::PlayoutDeadline::from_error(&both), None);
        assert!(both.to_string().starts_with(&text));
    }
    let cleanup = io::Error::new(io::ErrorKind::BrokenPipe, "cleanup failed");
    assert!(windows_result(Err(cleanup), Ok(Some(0))).is_err());
}
