//! Deterministic video startup and queue pressure, without a portal or devices.
use super::*;
use crate::encoder_queue::Pressure;
use std::{cell::Cell, sync::mpsc::sync_channel};
use studio_core::audio::{ClockedInput, FRAMES};
use studio_media::frame::Timestamp;
use studio_platform::linux::video::ENCODER_QUEUE_CAPACITY;

const ORIGIN: u64 = 48_000;
const PACKETS: [usize; 2] = [512, 2048];

fn signal(at: u64) -> f32 {
    ((at % 4096) + 1) as f32 / 8192.0
}

struct Inputs {
    tracks: [ClockedInput; 2],
    next: [u64; 2],
}

impl Inputs {
    fn deliver(&mut self, latest: u64) {
        for (i, size) in PACKETS.into_iter().enumerate() {
            while self.next[i] <= latest {
                let first = self.next[i];
                let packet: Vec<_> = (first..first + size as u64)
                    .map(|n| [signal(n); 2])
                    .collect();
                self.tracks[i].push(first, &packet, false).unwrap();
                self.next[i] += size as u64;
            }
        }
    }

    // Only this uninterrupted fixture has a contiguous input history.
    // The lower bound alone cannot establish loss in live gapped audio.
    fn oldest(&self) -> [u64; 2] {
        self.tracks
            .each_ref()
            .map(|input| input.unread_coverage().unwrap().retention_bounds().0)
    }

    fn expired(&self) -> [u64; 2] {
        self.tracks.each_ref().map(|input| {
            let gaps = input.gaps();
            assert_eq!(
                (gaps.holes, gaps.underrun, input.late_frames().total()),
                (0, 0, 0)
            );
            gaps.expired
        })
    }
}

fn target(mode: RecordingMode, slot: u32, latest: u64) -> Duration {
    // The public baseline has only the initial adjustment. Model the bounded
    // catch-up schedule in this test: never remove more than 1/4 of elapsed time.
    let initial = startup_advance(mode, ORIGIN, [Some(latest); 2]);
    let total = Duration::from_nanos((latest - ORIGIN) * 1_000_000_000 / 48_000);
    let normal = playout_offset(mode, slot);
    normal - initial - (total - initial).min((normal - playout_offset(mode, 0)) / 4)
}

#[derive(Debug)]
struct Outcome {
    before: [u64; 2],
    expired: [u64; 2],
    admitted: u32,
    during_retry: [u64; 2],
    after_retry: [u64; 2],
}

fn run(mode: RecordingMode, lead: u64, stall_ms: u64) -> Outcome {
    let mut sync = SyncClock {
        mode,
        ..Default::default()
    };
    let picture = |ticks| {
        Some(FrameTiming {
            pts: Some(Timestamp {
                ticks,
                ticks_per_second: NonZeroU32::new(SAMPLE_RATE).unwrap(),
            }),
            discontinuity: false,
            sequence: 0,
        })
    };
    let latest = ORIGIN + lead;
    let start = latest - 10_240;
    let mut inputs = Inputs {
        tracks: Default::default(),
        next: [start; 2],
    };
    // An early picture is older than the common audio clock. The next picture
    // must keep its own timestamp even though its conversion finished late.
    assert_eq!(
        sync.observe(picture(start as i64 - 1), start, Delivery::default(), 0)
            .unwrap(),
        None
    );
    inputs.deliver(latest);
    assert_eq!(
        sync.observe(picture(ORIGIN as i64), latest, Delivery::default(), 0)
            .unwrap(),
        Some(0)
    );
    let origin = sync.origin.unwrap();
    assert_eq!(origin, ORIGIN);
    let mut audio = Audio::new(origin);
    let epoch = Instant::now();
    let now = Cell::new(Duration::ZERO);
    let (tx, rx) = sync_channel(ENCODER_QUEUE_CAPACITY);
    let mut pressure = Pressure {
        mode,
        ..Default::default()
    };
    let mut admitted = 0;
    let mut drained = 0;
    let mut zeros = [0u64; 2];
    let mut before = [0; 2];
    let mut entered = [0; 2];
    let mut released = [0; 2];
    let mut during_retry = [0; 2];
    let mut after_retry = [0; 2];
    let mut one_second = None;
    let step = mode.ticks_per_frame() as usize;
    let until = |elapsed: Duration| latest + (elapsed.as_nanos() * 48_000 / 1_000_000_000) as u64;
    for slot in 0..mode.fps() * 2 {
        let due = target(mode, slot, latest);
        now.set(now.get().max(due));
        inputs.deliver(until(now.get()));
        if slot as usize == ENCODER_QUEUE_CAPACITY + 1 {
            let next = inputs.oldest();
            after_retry = std::array::from_fn(|i| next[i] - released[i]);
        }
        let mut pcm = vec![[0.0; 2]; step];
        audio
            .fill(&mut pcm, |first| {
                let mut block = [[0.; 2]; FRAMES];
                let mut other = [[0.; 2]; FRAMES];
                inputs.tracks[0].read(first, &mut block);
                inputs.tracks[1].read(first, &mut other);
                for (sample, mic) in block.iter_mut().zip(other) {
                    sample[1] = mic[1];
                }
                Ok(block)
            })
            .unwrap();
        for (index, sample) in pcm.iter().enumerate() {
            let expected = signal(origin + (slot as usize * step + index) as u64);
            for i in 0..2 {
                if sample[i] == 0.0 {
                    zeros[i] += 1;
                } else {
                    assert_eq!(sample[i], expected);
                }
            }
        }
        if slot as usize == ENCODER_QUEUE_CAPACITY {
            before = inputs.expired();
            entered = inputs.oldest();
            // The mixer has already read the tail it carries into the next slot.
            let blocks = ((slot as usize + 1) * step).div_ceil(FRAMES);
            assert_eq!(entered, [origin + (blocks * FRAMES) as u64; 2]);
        }
        let release = due + Duration::from_millis(stall_ms);
        let result = pressure.submit(
            &tx,
            slot,
            epoch + due + MAX_LATENESS,
            || epoch + now.get(),
            || {
                assert_eq!(slot as usize, ENCODER_QUEUE_CAPACITY);
                now.set(release.min(now.get() + Duration::from_millis(10)));
                if now.get() == release {
                    assert_eq!(rx.try_recv().unwrap().1, drained);
                    drained += 1;
                } else {
                    inputs.deliver(until(now.get()));
                }
                Ok(())
            },
        );
        if slot as usize == ENCODER_QUEUE_CAPACITY {
            released = inputs.oldest();
            during_retry = std::array::from_fn(|i| released[i] - entered[i]);
        }
        if let Err(error) = result {
            assert_eq!(
                crate::PlayoutDeadline::from_error(&error),
                Some(crate::PlayoutDeadline::EncoderQueue)
            );
            assert!(stall_ms > 100);
            break;
        }
        admitted += 1;
        if slot as usize >= ENCODER_QUEUE_CAPACITY {
            while let Ok((_, index)) = rx.try_recv() {
                assert_eq!(index, drained);
                drained += 1;
            }
        }
        if slot + 1 == mode.fps() {
            one_second = Some(inputs.expired());
        }
    }
    drop(tx);
    for (_, index) in rx {
        assert_eq!(index, drained);
        drained += 1;
    }
    assert_eq!(drained, admitted);
    if stall_ms <= 100 {
        assert_eq!(pressure.recovered, 1);
        assert_eq!(pressure.longest, Duration::from_millis(stall_ms));
        assert_eq!(admitted, mode.fps() * 2);
        assert_eq!(one_second, Some(inputs.expired()));
        assert_eq!(zeros, inputs.expired());
        assert_eq!(
            zeros,
            std::array::from_fn(|i| before[i] + during_retry[i] + after_retry[i])
        );
    } else {
        assert_eq!(pressure.recovered, 0);
        assert_eq!(admitted as usize, ENCODER_QUEUE_CAPACITY);
    }
    Outcome {
        before,
        expired: inputs.expired(),
        admitted,
        during_retry,
        after_retry,
    }
}

#[test]
fn video_start_and_backpressure() {
    for mode in [RecordingMode::Hd30, RecordingMode::Hd60] {
        for lead in [0, 7200, 9224] {
            let baseline = run(mode, lead, 0);
            for stall in [50, 100, 101] {
                let result = run(mode, lead, stall);
                assert_eq!(result.before, baseline.before);
                let extra = if mode.fps() == 60 && lead == 9224 && stall == 100 {
                    1352
                } else {
                    0
                };
                if lead <= 7200 {
                    assert_eq!(baseline.expired, [0; 2]);
                }
                assert_eq!(result.expired, baseline.expired.map(|n| n + extra));
                println!(
                    "queue-trial fps={} lead={lead} stall={stall} admitted={} initial={:?} baseline={:?} final={:?}",
                    mode.fps(),
                    result.admitted,
                    result.before,
                    baseline.expired,
                    result.expired
                );
            }
        }
    }
}

#[test]
fn locate_first_expiry_around_queue_release() {
    let mut first_poll = [None; 2];
    let mut first_read = [None; 2];
    for ms in 1..=100 {
        let result = run(RecordingMode::Hd60, 9224, ms);
        for i in 0..2 {
            if result.during_retry[i] > 0 {
                first_poll[i].get_or_insert(ms);
            }
            if result.expired[i] > result.before[i] {
                first_read[i].get_or_insert(ms);
            }
        }
        if ms == 100 {
            println!(
                "queue-boundary first-poll={first_poll:?} first-read={first_read:?} during={:?} after={:?}",
                result.during_retry, result.after_retry
            );
        }
    }
    for (poll, read) in first_poll.into_iter().zip(first_read) {
        assert!(read.unwrap() <= poll.unwrap());
    }
}
