//! Time OpenH264 on the GStreamer streaming thread. The calling Rust worker
//! waits on an appsink, so measuring its own CPU time would miss this work.
use super::gst::{self, prelude::*};
use rustix::time::{ClockId, clock_gettime};
use std::{
    sync::{Arc, Mutex},
    thread::{self, ThreadId},
    time::{Duration, Instant},
};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct VideoTime {
    pub elapsed: Duration,
    /// CPU of the streaming thread only. Codec helper threads are excluded.
    pub thread_cpu: Duration,
    /// Runnable wait reported by Linux for this same streaming thread.
    /// None when probing is disabled or a counter cannot be compared.
    pub runqueue_wait: Option<Duration>,
}

fn runqueue_wait() -> Option<Duration> {
    let [_, wait, _] = crate::schedstat::Reader::current()?.sample()?;
    Some(Duration::from_nanos(wait))
}

#[derive(Clone, Copy)]
enum Boundary {
    Sink,
    Source,
}

struct Mark {
    pts: gst::ClockTime,
    thread: ThreadId,
    instant: Instant,
    cpu: Duration,
    wait: Option<Duration>,
}

impl Mark {
    fn read(
        pts: gst::ClockTime,
        boundary: Boundary,
        sample: impl FnOnce() -> Option<Duration>,
    ) -> Option<Self> {
        let cpu = || clock_gettime(ClockId::ThreadCPUTime).try_into().ok();
        // The scheduler may preempt us during either procfs read. Bracket
        // both reads with the CPU and wall clocks, so time spent reading
        // the closing counter cannot leak in from after the measured frame.
        let (instant, cpu, wait) = match boundary {
            Boundary::Sink => (Instant::now(), cpu()?, sample()),
            Boundary::Source => {
                let wait = sample();
                let cpu = cpu()?;
                (Instant::now(), cpu, wait)
            }
        };
        Some(Self {
            pts,
            thread: thread::current().id(),
            instant,
            cpu,
            wait,
        })
    }

    fn until(&self, end: &Self, pts: gst::ClockTime) -> Option<VideoTime> {
        if self.thread != end.thread || self.pts != pts || end.pts != pts {
            return None;
        }
        Some(VideoTime {
            elapsed: end.instant.checked_duration_since(self.instant)?,
            thread_cpu: end.cpu.checked_sub(self.cpu)?,
            runqueue_wait: end.wait.zip(self.wait).and_then(|(b, a)| b.checked_sub(a)),
        })
    }
}

#[derive(Default)]
pub(super) struct Probe {
    input: Arc<Mutex<Option<Mark>>>,
    output: Arc<Mutex<Option<Mark>>>,
}

impl Probe {
    pub fn install(pipeline: &gst::Pipeline, scheduler: bool) -> Option<Self> {
        let element = pipeline.by_name("avc")?;
        let probe = Self::default();
        for (name, slot, boundary) in [
            ("sink", probe.input.clone(), Boundary::Sink),
            ("src", probe.output.clone(), Boundary::Source),
        ] {
            element
                .static_pad(name)?
                .add_probe(gst::PadProbeType::BUFFER, move |_, info| {
                    if let Ok(mut mark) = slot.try_lock() {
                        *mark = info
                            .buffer()
                            .and_then(|buffer| buffer.pts())
                            .and_then(|pts| {
                                Mark::read(pts, boundary, || {
                                    scheduler.then(runqueue_wait).flatten()
                                })
                            });
                    }
                    gst::PadProbeReturn::Ok
                })?;
        }
        Some(probe)
    }

    // Only one frame can be in flight. Discard both readings after appsink
    // delivery, even if a plugin omitted timestamps or changed threads.
    pub fn take(&self, pts: gst::ClockTime) -> Option<VideoTime> {
        let start = self.input.try_lock().ok()?.take();
        let end = self.output.try_lock().ok()?.take();
        start?.until(&end?, pts)
    }
}

#[test]
fn measurements_require_one_matched_pair_per_frame() {
    let probe = Probe::default();
    let pts = gst::ClockTime::ZERO;
    let other = gst::ClockTime::from_seconds(1);
    let start = Instant::now();
    let mark = |millis| Mark {
        pts,
        thread: thread::current().id(),
        instant: start + Duration::from_millis(millis),
        cpu: Duration::from_millis(millis / 2),
        wait: Some(Duration::from_millis(millis / 3)),
    };
    let insert = |a, b| {
        *probe.input.lock().unwrap() = Some(a);
        *probe.output.lock().unwrap() = Some(b);
    };
    insert(mark(2), mark(12));
    assert_eq!(
        probe.take(pts),
        Some(VideoTime {
            elapsed: Duration::from_millis(10),
            thread_cpu: Duration::from_millis(5),
            runqueue_wait: Some(Duration::from_millis(4)),
        })
    );
    assert!(probe.take(pts).is_none());
    for wait in [None, Some(Duration::ZERO)] {
        insert(mark(6), Mark { wait, ..mark(12) });
        let timing = probe.take(pts).unwrap();
        assert_eq!(timing.runqueue_wait, None);
        assert_eq!(timing.elapsed, Duration::from_millis(6));
    }
    insert(mark(4), mark(3));
    assert!(probe.take(pts).is_none());
    insert(mark(2), mark(4));
    assert!(probe.take(other).is_none());
    insert(
        mark(2),
        Mark {
            pts: other,
            ..mark(4)
        },
    );
    assert!(probe.take(pts).is_none());
    let worker = thread::spawn(|| thread::current().id()).join().unwrap();
    insert(
        mark(2),
        Mark {
            thread: worker,
            ..mark(4)
        },
    );
    assert!(probe.take(pts).is_none());
}

#[test]
fn missing_scheduler_sample_remains_unavailable() {
    assert_eq!(
        Mark::read(gst::ClockTime::ZERO, Boundary::Sink, || None)
            .unwrap()
            .wait,
        None
    );
}

#[test]
fn elapsed_interval_contains_both_scheduler_counter_reads() {
    let pts = gst::ClockTime::ZERO;
    let mut observed = Vec::new();
    let mut read = |boundary| {
        Mark::read(pts, boundary, || {
            observed.push(Instant::now());
            Some(Duration::from_nanos(observed.len() as u64))
        })
        .unwrap()
    };
    let start = read(Boundary::Sink);
    let end = read(Boundary::Source);
    assert!(start.instant <= observed[0] && observed[1] <= end.instant);
    assert_eq!(
        start.until(&end, pts).unwrap().runqueue_wait,
        Some(Duration::from_nanos(1))
    );
}
