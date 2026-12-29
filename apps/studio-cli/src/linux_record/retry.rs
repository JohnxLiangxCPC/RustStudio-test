//! Split an observed full-channel retry into vacancy waits and audio polls.
//! Keep just the longest recovery and the terminal timeout, without PCM.
use super::{Duration, Instant, io, queue};
use crate::audio_probe::Inputs;
use std::sync::mpsc::SyncSender;
use studio_platform::linux::audio::PollTiming;

/// A dequeue hint buys exactly one immediate send attempt. On success
/// play_active polls both inputs before mixing the next interval. On Full
/// the hint was stale, so drain audio before waiting on the worker again.
#[derive(Default)]
pub(super) struct Retry {
    pending_audio: bool,
}

impl Retry {
    pub(super) fn service_inputs(
        &mut self,
        deadline: Instant,
        vacancies: &queue::Vacancies,
        devices: &mut Inputs,
        activity: Option<&mut Activity>,
    ) -> io::Result<()> {
        self.service(
            deadline,
            || vacancies.receive(deadline),
            |now| devices.poll_until(Some(now)).map(|(_, timing)| timing),
            activity,
        )
    }

    pub(super) fn service(
        &mut self,
        deadline: Instant,
        wait: impl FnOnce() -> io::Result<bool>,
        poll: impl FnOnce(Instant) -> io::Result<PollTiming>,
        mut activity: Option<&mut Activity>,
    ) -> io::Result<()> {
        if !std::mem::take(&mut self.pending_audio) {
            let before = activity.as_ref().map(|_| Instant::now());
            self.pending_audio = wait()?;
            if let (Some(a), Some(start)) = (activity.as_deref_mut(), before) {
                a.wait(deadline, start, Instant::now(), self.pending_audio);
            }
            if self.pending_audio {
                return Ok(());
            }
        }
        let awake = Instant::now();
        let timing = poll(awake)?;
        if let Some(a) = activity {
            a.poll(deadline, awake, Instant::now(), timing);
        }
        Ok(())
    }
}

#[derive(Default)]
pub(super) struct Trace {
    recovered: Option<Sample>,
    timeout: Option<Sample>,
}

// Compare only the next unread 10 ms. During a full-queue retry we can
// push new packets but cannot advance either mixer cursor.
#[derive(Debug, PartialEq)]
struct Unread {
    before: usize,
    after: usize,
    gained: u16,
    expired: u16,
    invalidated: u16,
}

impl Unread {
    fn pair(
        before: &[studio_core::audio::BlockCoverage; 2],
        after: &[studio_core::audio::BlockCoverage; 2],
    ) -> Option<[Self; 2]> {
        let compare = |i: usize| {
            let changes = before[i].prefix_transitions(&after[i], studio_core::audio::FRAMES)?;
            Some(Self {
                before: before[i].received(),
                after: after[i].received(),
                gained: changes[1][0] + changes[2][0] + changes[3][0],
                expired: changes[0][1],
                invalidated: changes[0][2] + changes[0][3],
            })
        };
        Some([compare(0)?, compare(1)?])
    }
}

impl std::fmt::Display for Unread {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(
            f,
            "ready {} to {}, gained {}, expired {}, invalidated {}",
            self.before, self.after, self.gained, self.expired, self.invalidated
        )
    }
}

struct Sample {
    slot: u32,
    elapsed: Duration,
    budget: Duration,
    activity: Activity,
    delivered: [(u64, u64); 2],
}

#[derive(Default)]
pub(super) struct Activity {
    unread: Option<[Unread; 2]>,
    next_mix: Option<[Unread; 2]>,
    waits: u32,
    polls: u32,
    signals: u32,
    waiting: Duration,
    audio: Duration,
    lock: Duration,
    drain: Duration,
    crossing: Option<&'static str>,
}

impl Activity {
    fn wait(&mut self, deadline: Instant, before: Instant, awake: Instant, signaled: bool) {
        self.waits += 1;
        self.signals += u32::from(signaled);
        self.waiting += awake.duration_since(before);
        if before > deadline {
            self.crossing.get_or_insert("retry");
        } else if awake > deadline {
            self.crossing.get_or_insert("vacancy");
        }
    }

    fn poll(&mut self, deadline: Instant, awake: Instant, done: Instant, timing: PollTiming) {
        self.polls += 1;
        self.audio += done.duration_since(awake);
        self.lock += timing.lock;
        self.drain += timing.drain;
        // poll_until receives an already reached deadline.
        debug_assert!(timing.budget.is_zero() && timing.wait.is_zero());
        if awake > deadline {
            self.crossing.get_or_insert("retry");
        } else if done > deadline {
            self.crossing.get_or_insert("audio");
        }
    }
}

impl Trace {
    pub(super) fn submit<T>(
        &mut self,
        pressure: &mut queue::Pressure<'_>,
        tx: &SyncSender<(Instant, T)>,
        interval: T,
        deadline: Instant,
        vacancies: &queue::Vacancies,
        devices: &mut Inputs,
    ) -> io::Result<()> {
        if let Some(read) = devices.retry_read.take()
            && let Some(control) = pressure.control
        {
            self.observe_mix(control.frames(), read);
        }
        let mut first = None;
        let mut last = deadline;
        let mut activity = Activity::default();
        let mut counts = None;
        let mut retry = Retry::default();
        let result = pressure.submit(
            tx,
            interval,
            deadline,
            || {
                // Reuse the producer clock at the exact try_send boundaries.
                last = Instant::now();
                first.get_or_insert(last);
                last
            },
            || {
                counts
                    .get_or_insert_with(|| (devices.delivery_counts(), devices.unread_coverage()));
                retry.service_inputs(deadline, vacancies, devices, Some(&mut activity))
            },
        );
        // A failed poll or broken channel is not a queue timeout. Those
        // errors return without another producer timestamp past the limit.
        if let (Some(start), Some((initial, before)), Some(control)) =
            (first, counts, pressure.control)
            && (result.is_ok() || last > deadline)
        {
            let released = devices.unread_coverage();
            if let (Some(before), Some(after)) = (before, &released) {
                activity.unread = Unread::pair(&before, after);
            }
            let end = devices.delivery_counts();
            let delivered =
                std::array::from_fn(|i| (end[i].0 - initial[i].0, end[i].1 - initial[i].1));
            self.record(Sample {
                slot: control.frames(),
                elapsed: last.duration_since(start),
                budget: deadline.duration_since(start),
                activity,
                delivered,
            });
            if result.is_ok()
                && let Some(sample) = &self.recovered
                && sample.slot == control.frames()
                && sample.activity.unread.is_some()
                && let Some(released) = released
            {
                devices.retry_read = Some(crate::audio_probe::RetryRead {
                    slot: sample.slot,
                    released,
                    mixed: None,
                });
            }
        }
        result
    }

    fn observe_mix(&mut self, slot: u32, read: crate::audio_probe::RetryRead) {
        if let Some(sample) = &mut self.recovered
            && sample.slot == read.slot
            && read.slot.checked_add(1) == Some(slot)
            && let Some(mixed) = read.mixed
        {
            sample.activity.next_mix = Unread::pair(&read.released, &mixed);
        }
    }

    fn record(&mut self, item: Sample) {
        if item.elapsed > item.budget {
            self.timeout = Some(item);
        } else if self
            .recovered
            .as_ref()
            .is_none_or(|prior| item.elapsed > prior.elapsed)
        {
            self.recovered = Some(item);
        }
    }

    pub(super) fn write(&self, out: &mut impl io::Write) -> io::Result<()> {
        for (kind, sample) in [("recovered", &self.recovered), ("timeout", &self.timeout)] {
            let Some(sample) = sample else { continue };
            let a = &sample.activity;
            if let Some([system, mic]) = &a.unread {
                writeln!(
                    out,
                    "Encoder retry unread: {kind} slot {}, system {system}, microphone {mic}",
                    sample.slot
                )?;
            }
            if let Some([system, mic]) = &a.next_mix {
                writeln!(
                    out,
                    "Encoder retry next mix: {kind} slot {}, system {system}, microphone {mic}",
                    sample.slot
                )?;
            }
            let [(system, system_gaps), (mic, mic_gaps)] = sample.delivered;
            let crossing = a.crossing.unwrap_or(if sample.elapsed > sample.budget {
                "retry"
            } else {
                "none"
            });
            writeln!(
                out,
                "Encoder retry phases: {kind} slot {}, elapsed {} ns, budget {} ns, {} waits, {} polls, {} signals, vacancy {} ns, audio {} ns (lock {}, drain {}), system {system} packets {system_gaps} gaps, microphone {mic} packets {mic_gaps} gaps, crossed {crossing}",
                sample.slot,
                sample.elapsed.as_nanos(),
                sample.budget.as_nanos(),
                a.waits,
                a.polls,
                a.signals,
                a.waiting.as_nanos(),
                a.audio.as_nanos(),
                a.lock.as_nanos(),
                a.drain.as_nanos()
            )?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{cell::Cell, sync::mpsc::sync_channel};

    #[test]
    fn vacancy_at_limit_can_preserve_the_pending_interval() {
        let start = Instant::now();
        let limit = start + Duration::from_millis(10);
        for late in [false, true] {
            let clock = Cell::new(start);
            let (tx, rx) = sync_channel(1);
            tx.try_send((start, Box::new(1))).unwrap();
            let pending = Box::new(2);
            let address = std::ptr::from_ref(&*pending);
            let mut pressure = queue::Pressure::default();
            let mut retry = Retry::default();
            let mut activity = Activity::default();
            let result = pressure.submit(
                &tx,
                pending,
                limit,
                || clock.get(),
                || {
                    retry.service(
                        limit,
                        || {
                            assert_eq!(*rx.try_recv().unwrap().1, 1);
                            clock.set(limit + Duration::from_nanos(u64::from(late)));
                            Ok(true)
                        },
                        |_| panic!("audio would delay the signaled send"),
                        Some(&mut activity),
                    )
                },
            );
            assert_eq!(
                (activity.waits, activity.signals, activity.polls),
                (1, 1, 0)
            );
            assert_eq!(activity.audio, Duration::ZERO);
            if late {
                assert!(result.unwrap_err().to_string().contains("queue full"));
                assert_eq!(pressure.recovered, 0);
                assert!(rx.try_recv().is_err());
            } else {
                result.unwrap();
                assert_eq!(pressure.recovered, 1);
                assert_eq!(pressure.longest, limit.duration_since(start));
                let (at, sent) = rx.try_recv().unwrap();
                assert_eq!(at, limit);
                assert_eq!(address, std::ptr::from_ref(&*sent));
                assert_eq!(*sent, 2);
            }
        }
    }

    #[test]
    fn stale_hints_and_expired_waits_drain_before_another_wait() {
        let start = Instant::now();
        let limit = start + Duration::from_secs(1);
        let (tx, rx) = sync_channel(1);
        tx.try_send((start, 0)).unwrap();
        let mut retry = Retry::default();
        let mut activity = Activity::default();
        let mut waits = 0;
        let polls = Cell::new(0);
        queue::Pressure::default()
            .submit(
                &tx,
                1,
                limit,
                || start,
                || {
                    retry.service(
                        limit,
                        || {
                            assert_eq!(polls.get(), waits);
                            waits += 1;
                            if waits == 4 {
                                assert_eq!(rx.try_recv().unwrap().1, 0);
                            }
                            Ok(waits != 3)
                        },
                        |_| {
                            polls.set(polls.get() + 1);
                            Ok(PollTiming::default())
                        },
                        Some(&mut activity),
                    )
                },
            )
            .unwrap();
        assert_eq!(
            (activity.waits, activity.signals, activity.polls),
            (4, 3, 3)
        );
        assert_eq!(rx.try_recv().unwrap().1, 1);
    }

    #[test]
    fn stale_hint_preserves_input_errors_and_worker_disconnects() {
        let deadline = Instant::now();
        let mut retry = Retry::default();
        retry
            .service(deadline, || Ok(true), |_| unreachable!(), None)
            .unwrap();
        let input = retry.service(
            deadline,
            || unreachable!(),
            |_| Err(io::Error::other("input")),
            None,
        );
        assert_eq!(input.unwrap_err().to_string(), "input");
        let worker = retry.service(
            deadline,
            || Err(io::ErrorKind::BrokenPipe.into()),
            |_| unreachable!(),
            None,
        );
        assert_eq!(worker.unwrap_err().kind(), io::ErrorKind::BrokenPipe);
    }

    #[test]
    fn crossing_uses_first_boundary_strictly_after_limit() {
        let start = Instant::now();
        let ms = |n| start + Duration::from_millis(n);
        for (before, awake, done, expected) in [
            (0, 8, 10, None),
            (0, 10, 11, Some("audio")),
            (10, 11, 12, Some("vacancy")),
            (11, 11, 12, Some("retry")),
        ] {
            let mut a = Activity::default();
            a.wait(ms(10), ms(before), ms(awake), false);
            a.poll(ms(10), ms(awake), ms(done), PollTiming::default());
            assert_eq!(a.crossing, expected);
            assert_eq!(a.waiting + a.audio, ms(done).duration_since(ms(before)));
        }
    }

    #[test]
    fn longest_recovery_and_timeout_have_independent_audio_and_wait_totals() {
        let mut trace = Trace::default();
        let mut out = Vec::new();
        trace.write(&mut out).unwrap();
        assert!(out.is_empty());
        let base = Instant::now();
        let ns = |n| base + Duration::from_nanos(n);
        for (slot, end) in [(13, 80), (15, 90), (16, 90), (18, 70), (20, 110)] {
            let mut activity = Activity::default();
            for (before, awake, done, signal) in [(1, 31, 40, false), (42, 50, 60, true)] {
                let poll = PollTiming {
                    lock: Duration::from_nanos(2),
                    drain: Duration::from_nanos(5),
                    ..Default::default()
                };
                activity.wait(ns(100), ns(before), ns(awake), signal);
                activity.poll(ns(100), ns(awake), ns(done), poll);
            }
            trace.record(Sample {
                slot,
                elapsed: Duration::from_nanos(end),
                budget: Duration::from_nanos(100),
                activity,
                delivered: [(2, 1), (3, 0)],
            });
        }
        trace.write(&mut out).unwrap();
        let report = String::from_utf8(out).unwrap();
        let rows: Vec<_> = report.lines().collect();
        assert_eq!(rows.len(), 2);
        assert!(rows[0].starts_with("Encoder retry phases: recovered slot 15, elapsed 90 ns"));
        assert!(rows[0].ends_with("crossed none"));
        assert!(rows[1].starts_with("Encoder retry phases: timeout slot 20, elapsed 110 ns"));
        assert!(rows[1].ends_with("crossed retry"));
        for row in rows {
            assert!(row.contains(
                "2 waits, 2 polls, 1 signals, vacancy 38 ns, audio 19 ns (lock 4, drain 10)"
            ));
            assert!(row.contains("system 2 packets 1 gaps, microphone 3 packets 0 gaps"));
        }
    }
}

#[cfg(test)]
mod unread_tests {
    use super::*;
    use studio_core::audio::{ClockedInput, FRAMES};

    #[test]
    fn retry_snapshots_distinguish_eviction_from_arrival_without_consuming_pcm() {
        let mut tracks = [ClockedInput::default(), ClockedInput::default()];
        for (track, length) in tracks.iter_mut().zip([960, 480]) {
            track.push(0, &vec![[0.25; 2]; length], false).unwrap();
            assert!(track.unread_coverage().is_none());
            assert_eq!(track.read(0, &mut [[0.; 2]; FRAMES]), FRAMES);
        }
        let before = tracks.each_ref().map(|t| t.unread_coverage().unwrap());
        tracks[0].push(960, &vec![[0.5; 2]; 9360], false).unwrap();
        tracks[1].push(480, &[[0.5; 2]; FRAMES], false).unwrap();
        let after = tracks.each_ref().map(|t| t.unread_coverage().unwrap());
        let mut trace = Trace::default();
        trace.record(Sample {
            slot: 12,
            elapsed: Duration::from_millis(10),
            budget: Duration::from_millis(100),
            activity: Activity {
                unread: Unread::pair(&before, &after),
                ..Default::default()
            },
            delivered: [(1, 0); 2],
        });
        let mut out = Vec::new();
        trace.write(&mut out).unwrap();
        assert!(String::from_utf8(out).unwrap().lines().any(|line| line ==
            "Encoder retry unread: recovered slot 12, system ready 480 to 240, gained 0, expired 240, invalidated 0, microphone ready 0 to 480, gained 480, expired 0, invalidated 0"));
        assert_eq!(tracks[0].gaps().expired, 0);
        let mut pcm = [[0.; 2]; FRAMES];
        assert_eq!(tracks[0].read(480, &mut pcm), 240);
        assert_eq!(tracks[0].gaps().expired, 240);
        assert_eq!(pcm[240..], [[0.25; 2]; 240]);
        assert_eq!(tracks[1].read(480, &mut pcm), FRAMES);
        assert_eq!(pcm, [[0.5; 2]; FRAMES]);
        let shifted = tracks.each_ref().map(|t| t.unread_coverage().unwrap());
        assert!(Unread::pair(&before, &shifted).is_none());
    }

    #[test]
    fn follow_only_the_first_mix_block_after_a_matching_recovery() {
        let mut tracks = [ClockedInput::default(), ClockedInput::default()];
        for track in &mut tracks {
            track.push(0, &[[0.25; 2]; 960], false).unwrap();
            track.read(0, &mut [[0.; 2]; FRAMES]);
        }
        let snapshots = || tracks.each_ref().map(|t| t.unread_coverage().unwrap());
        let mut trace = Trace::default();
        trace.record(Sample {
            slot: 12,
            elapsed: Duration::from_millis(10),
            budget: Duration::from_millis(100),
            activity: Activity {
                unread: Unread::pair(&snapshots(), &snapshots()),
                ..Default::default()
            },
            delivered: [(0, 0); 2],
        });
        let watch = |slot| crate::audio_probe::RetryRead {
            slot,
            released: snapshots(),
            mixed: None,
        };
        let mut observations = [watch(11), watch(12), watch(12), watch(12)];
        tracks[0].push(960, &vec![[0.5; 2]; 9600], false).unwrap();
        for (i, read) in observations.iter_mut().enumerate() {
            if i != 2 {
                read.observe(&tracks, 480);
            }
            read.observe(&tracks, 960);
        }
        let [stale, skipped, shifted, current] = observations;
        trace.observe_mix(12, stale);
        trace.observe_mix(14, skipped);
        trace.observe_mix(13, shifted);
        assert!(
            trace
                .recovered
                .as_ref()
                .unwrap()
                .activity
                .next_mix
                .is_none()
        );
        trace.observe_mix(13, current);
        let mut out = Vec::new();
        trace.write(&mut out).unwrap();
        assert!(String::from_utf8(out).unwrap().lines().any(|line| line ==
            "Encoder retry next mix: recovered slot 12, system ready 480 to 0, gained 0, expired 480, invalidated 0, microphone ready 480 to 480, gained 0, expired 0, invalidated 0"));
        assert_eq!(tracks[0].gaps().expired, 0);
    }

    #[test]
    fn discontinuity_can_shorten_a_sequence_without_expiry() {
        let mut track = ClockedInput::default();
        track.push(0, &[[0.5; 2]; 960], false).unwrap();
        track.read(0, &mut [[0.; 2]; FRAMES]);
        let before = std::array::from_fn(|_| track.unread_coverage().unwrap());
        track.push(480, &[[0.25; 2]; 120], true).unwrap();
        let after = std::array::from_fn(|_| track.unread_coverage().unwrap());
        let changes = Unread::pair(&before, &after).unwrap();
        assert_eq!(changes[0].invalidated, 360);
        assert_eq!(changes[0].expired, 0);
    }
}
