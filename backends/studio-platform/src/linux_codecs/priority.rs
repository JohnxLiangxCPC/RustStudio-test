//! Linux-only, single-process trials. A GStreamer task can return to a pool
//! with its new nice value, so do not reuse the process for another take.
use super::{RecordingCodecs, RecordingMode, VideoEncoder, gst};
use gst::prelude::*;
use rustix::process::{getpriority_process, setpriority_process};
use std::{
    io,
    sync::{
        Arc, OnceLock,
        atomic::{AtomicBool, AtomicU32, Ordering},
    },
    thread::{self, ThreadId},
};

/// Start at nice 0 in both groups. Only the second group lowers priority.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum EncoderNice {
    Baseline,
    Lower,
}

impl EncoderNice {
    pub fn value(self) -> i32 {
        match self {
            Self::Baseline => 0,
            Self::Lower => 5,
        }
    }
}

#[derive(Default)]
struct Samples {
    owner: OnceLock<ThreadId>,
    failed: AtomicBool,
    verified: AtomicU32,
}

impl Samples {
    fn observe(&self, mode: EncoderNice) {
        if self.failed.load(Ordering::Relaxed) {
            return;
        }
        let current = thread::current().id();
        let valid = if let Some(owner) = self.owner.get() {
            *owner == current
        } else {
            // On Linux PRIO_PROCESS with id zero targets the calling thread.
            // Never increase its priority, including for the baseline.
            self.owner.set(current).is_ok()
                && getpriority_process(None) == Ok(0)
                && (mode == EncoderNice::Baseline
                    || setpriority_process(None, mode.value()).is_ok())
        };
        if valid && getpriority_process(None) == Ok(mode.value()) {
            self.verified.fetch_add(1, Ordering::Release);
        } else {
            self.failed.store(true, Ordering::Release);
        }
    }
}

/// Count only buffers seen on the original OpenH264 input thread at the
/// requested nice value. Include lead pictures in the expected count.
pub struct PriorityTrial(Arc<Samples>);

impl PriorityTrial {
    pub fn verified(&self, expected: u32) -> bool {
        expected != 0
            && self.0.verified.load(Ordering::Acquire) == expected
            && !self.0.failed.load(Ordering::Acquire)
    }
}

impl RecordingCodecs {
    /// Open a fresh default-slice trial in a disposable CLI process. The
    /// Rust worker and AAC and capture threads keep their own priorities.
    pub fn priority_trial(
        profile: RecordingMode,
        mode: EncoderNice,
    ) -> io::Result<(Self, PriorityTrial)> {
        let codecs = Self::scheduler_trial(profile)?;
        let VideoEncoder::OpenH264(video) = &codecs.video else {
            return Err(io::Error::other("nice trial requires OpenH264"));
        };
        let samples = Arc::new(Samples::default());
        let sink = samples.clone();
        video
            .video
            .pipeline
            .by_name("avc")
            .and_then(|avc| avc.static_pad("sink"))
            .and_then(|pad| {
                pad.add_probe(gst::PadProbeType::BUFFER, move |_, _| {
                    sink.observe(mode);
                    gst::PadProbeReturn::Ok
                })
            })
            .ok_or_else(|| io::Error::other("missing OpenH264 input probe"))?;
        Ok((codecs, PriorityTrial(samples)))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reject_missing_buffers_and_thread_changes() {
        let samples = Arc::new(Samples::default());
        let probe = PriorityTrial(samples.clone());
        assert!(!probe.verified(0));
        samples.verified.store(1, Ordering::Release);
        assert!(!probe.verified(2));
        samples.owner.set(thread::current().id()).unwrap();
        thread::spawn(move || samples.observe(EncoderNice::Baseline))
            .join()
            .unwrap();
        assert!(!probe.verified(1));
    }

    #[test]
    #[ignore = "requires an isolated Linux thread starting at nice 0"]
    fn lower_only_the_disposable_thread_and_never_raise_it() {
        let parent = getpriority_process(None).unwrap();
        thread::spawn(|| {
            for mode in [EncoderNice::Baseline, EncoderNice::Lower] {
                let probe = PriorityTrial(Arc::default());
                for i in 1..=3 {
                    probe.0.observe(mode);
                    assert!(probe.verified(i));
                    assert_eq!(getpriority_process(None), Ok(mode.value()));
                }
            }
            let fresh = PriorityTrial(Arc::default());
            fresh.0.observe(EncoderNice::Baseline);
            assert!(!fresh.verified(1));
            assert_eq!(getpriority_process(None), Ok(5));
        })
        .join()
        .unwrap();
        assert_eq!(getpriority_process(None), Ok(parent));
    }
}
