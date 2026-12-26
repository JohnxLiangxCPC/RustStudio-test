//! Keep only the most recent post-alignment discard and its first distinct
//! successor. No pixel lease, absolute timestamp or stream identifier escapes.
use std::{fmt, time::Instant};
use studio_platform::linux::video::ReadyTiming;

#[derive(Clone, Copy)]
pub(super) enum ClockEvent {
    Discarded,
    Rejected,
    Accepted { peak: bool },
}

impl ClockEvent {
    pub fn is_peak(self) -> bool {
        matches!(self, Self::Rejected | Self::Accepted { peak: true })
    }
}

#[derive(Clone, Copy)]
struct Picture {
    stamp: u64,
    audio: u64,
    received: Instant,
    polled: Instant,
    cost: ReadyTiming,
}

impl Picture {
    fn report(self, label: &str, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let lease = self.cost.lease;
        write!(
            f,
            "\nLag {label}: video minus audio {} samples, conversion {} ns, CPU {} ns, held {} ns, handoff {} ns, queued {} ns, runnable wait ",
            i128::from(self.stamp) - i128::from(self.audio),
            lease.conversion.as_nanos(),
            self.cost.cpu.as_nanos(),
            lease.held.as_nanos(),
            lease.to_queue.as_nanos(),
            self.cost.queued.as_nanos(),
        )?;
        match self.cost.runnable_wait {
            Some(wait) => write!(f, "{} ns", wait.as_nanos()),
            None => f.write_str("unavailable"),
        }
    }
}

#[derive(Clone, Copy, Default)]
pub(super) struct LagTrace {
    discarded: Option<Picture>,
    successor: Option<(Picture, bool)>,
}

impl LagTrace {
    pub fn observe(
        &mut self,
        event: ClockEvent,
        stamp: u64,
        audio: u64,
        received: Instant,
        polled: Instant,
        cost: ReadyTiming,
    ) {
        let picture = Picture {
            stamp,
            audio,
            received,
            polled,
            cost,
        };
        match event {
            ClockEvent::Discarded => {
                self.discarded = Some(picture);
                self.successor = None;
            }
            _ if self.discarded.is_some() && self.successor.is_none() => {
                self.successor = Some((picture, matches!(event, ClockEvent::Rejected)));
            }
            _ => {}
        }
    }
}

impl fmt::Display for LagTrace {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let (Some(first), Some((next, rejected))) = (self.discarded, self.successor) else {
            return Ok(());
        };
        let outcome = if rejected { "rejected" } else { "recovered" };
        write!(
            f,
            "\nLag pair: {outcome}, frame step {}, PTS step {} samples, audio step {} samples, receipt step {} ns, poll step {} ns",
            next.cost.lease.index - first.cost.lease.index,
            next.stamp - first.stamp,
            i128::from(next.audio) - i128::from(first.audio),
            next.received.duration_since(first.received).as_nanos(),
            next.polled.duration_since(first.polled).as_nanos(),
        )?;
        first.report("discard", f)?;
        next.report("successor", f)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::linux_av::{Delivery, RecordingMode, SyncClock, VideoPoll};
    use std::{io, num::NonZeroU32, time::Duration};
    use studio_media::frame::Timestamp;
    use studio_platform::linux::video::{FrameTiming, LeaseTiming};

    fn observe(
        sync: &mut SyncClock,
        lag: &mut LagTrace,
        poll: &mut VideoPoll,
        polled: Instant,
        index: u64,
        ms: u64,
        slow: bool,
    ) -> io::Result<Option<u64>> {
        let header = FrameTiming {
            pts: Some(Timestamp {
                ticks: ms as i64 * 1_000_000,
                ticks_per_second: NonZeroU32::new(1_000_000_000).unwrap(),
            }),
            sequence: index,
            discontinuity: false,
        };
        let delivery = Delivery {
            conversion: Duration::from_millis(if slow { 60 } else { 1 }),
            queued: Duration::from_millis(if slow { 20 } else { 1 }),
        };
        let cost = ReadyTiming {
            lease: LeaseTiming {
                index,
                buffers: 6,
                conversion: delivery.conversion,
                held: delivery.conversion + Duration::from_millis(1),
                to_queue: Duration::from_millis(1),
            },
            queued: delivery.queued,
            cpu: Duration::from_micros(if slow { 10000 } else { 1010 }),
            runnable_wait: slow.then_some(Duration::from_millis(45)),
        };
        let received = polled - cost.lease.held - cost.lease.to_queue - cost.queued;
        let audio = poll.audio;
        sync.observe_timed(Some(header), poll, delivery, |stamp, event| {
            lag.observe(event, stamp, audio, received, polled, cost);
        })
    }

    #[test]
    fn same_poll_duplicates_preserve_the_discard_until_a_rejected_or_nonpeak_successor() {
        let now = Instant::now();
        for mode in RecordingMode::ALL {
            for recovered in [true, false] {
                let mut sync = SyncClock {
                    audio_start: Some(48000),
                    ..SyncClock::new(mode)
                };
                let mut lag = LagTrace::default();
                observe(
                    &mut sync,
                    &mut lag,
                    &mut VideoPoll::new(55200, 0),
                    now,
                    101,
                    1000,
                    false,
                )
                .unwrap();
                let mut poll = VideoPoll::new(64800, 10);
                let cutoff = now + Duration::from_millis(200);
                observe(&mut sync, &mut lag, &mut poll, cutoff, 102, 1100, true).unwrap();
                observe(&mut sync, &mut lag, &mut poll, cutoff, 103, 1100, false).unwrap();
                assert!(lag.to_string().is_empty());
                let result = observe(
                    &mut sync,
                    &mut lag,
                    &mut poll,
                    cutoff,
                    104,
                    if recovered { 1220 } else { 1150 },
                    false,
                );
                assert_eq!(sync.expired, 1);
                let report = lag.to_string();
                assert!(report.contains("receipt step 78000000 ns, poll step 0 ns"));
                assert!(report.contains("Lag discard: video minus audio -12000 samples, conversion 60000000 ns, CPU 10000000 ns, held 61000000 ns, handoff 1000000 ns, queued 20000000 ns, runnable wait 45000000 ns"));
                assert!(report.ends_with("runnable wait unavailable"));
                if recovered {
                    assert_eq!(result.unwrap(), Some(10560));
                    assert_eq!(sync.peak_offset, -7200);
                    assert!(report.contains(
                        "recovered, frame step 2, PTS step 5760 samples, audio step 0 samples"
                    ));
                    assert!(report.contains("Lag successor: video minus audio -6240 samples"));
                    observe(
                        &mut sync,
                        &mut lag,
                        &mut VideoPoll::new(73300, 16),
                        cutoff + Duration::from_millis(190),
                        105,
                        1340,
                        false,
                    )
                    .unwrap();
                    assert_eq!(lag.to_string(), report);
                } else {
                    assert!(
                        result
                            .unwrap_err()
                            .to_string()
                            .contains("already discarded")
                    );
                    assert!(report.contains(
                        "rejected, frame step 2, PTS step 2400 samples, audio step 0 samples"
                    ));
                    assert!(report.contains("Lag successor: video minus audio -9600 samples"));
                }
            }
        }
    }

    #[test]
    fn a_new_discard_replaces_the_old_pair_and_preview_reset_removes_it() {
        let mut sync = SyncClock::new(RecordingMode::Hd60);
        let mut lag = LagTrace::default();
        let now = Instant::now();
        for (index, ms, audio, slow) in [
            (0, 1000, 48000, false),
            (1, 1100, 64800, true),
            (2, 1300, 67200, false),
            (3, 1400, 79200, true),
            (4, 1420, 80160, false),
        ] {
            let result = observe(
                &mut sync,
                &mut lag,
                &mut VideoPoll::new(audio, 30),
                now + Duration::from_millis(100 * index),
                index,
                ms,
                slow,
            );
            assert_eq!(result.is_err(), index == 4);
            assert_eq!(lag.to_string().is_empty(), index < 2 || index == 3);
        }
        assert!(lag.to_string().contains("rejected, frame step 1, PTS step 960 samples, audio step 960 samples, receipt step 178000000 ns, poll step 100000000 ns"));
        assert!(
            crate::linux_av::Timing::new(RecordingMode::Hd60)
                .lag
                .to_string()
                .is_empty()
        );
    }
}
