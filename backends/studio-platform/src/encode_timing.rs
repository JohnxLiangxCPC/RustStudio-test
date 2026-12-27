use std::time::Duration;

/// Wall time for successful 30 fps video input calls, excluding final drain.
/// A buffered encoder may return pictures from earlier submissions.
#[derive(Clone, Copy, Debug, Default)]
pub struct EncodeTiming {
    pub frames: u32,
    pub copied_bytes: u64,
    /// Preparing the native input sample, including one packed NV12 copy.
    pub prepare: Duration,
    /// Submission through collection of all currently available output.
    pub encode: Duration,
    /// Maximum combined duration observed on one picture.
    pub peak: Duration,
    pub over_budget: u32,
}

#[cfg(any(test, windows, all(target_os = "macos", feature = "macos-codecs")))]
impl EncodeTiming {
    pub(crate) fn complete(&mut self, bytes: usize, prepare: Duration, encode: Duration) {
        let elapsed = prepare + encode;
        self.frames += 1;
        self.copied_bytes += bytes as u64;
        self.prepare += prepare;
        self.encode += encode;
        self.peak = self.peak.max(elapsed);
        self.over_budget += u32::from(elapsed > Duration::from_secs(1) / 30);
    }
}

#[test]
fn picture_budget_uses_combined_time_and_one_copy_per_frame() {
    let mut timing = EncodeTiming::default();
    let limit = Duration::from_secs(1) / 30;
    timing.complete(
        12,
        Duration::from_millis(30),
        limit - Duration::from_millis(30),
    );
    assert_eq!(timing.over_budget, 0);
    timing.complete(12, Duration::from_nanos(1), limit);
    timing.complete(12, Duration::ZERO, Duration::from_millis(20));
    assert_eq!(timing.frames, 3);
    assert_eq!(timing.copied_bytes, 36);
    assert_eq!(timing.prepare.as_nanos(), 30_000_001);
    assert_eq!(timing.encode.as_nanos(), 56_666_666);
    assert_eq!(timing.peak.as_nanos(), 33_333_334);
    assert_eq!(timing.over_budget, 1);
}
