//! Count source selections on the producer. No pixel comparisons, per-frame
//! allocations or cross-thread synchronization on the recording path.
use super::Control;

/// Source pictures used by submitted intervals. Reuse says nothing about
/// why a new image was unavailable or which frames reached the final file.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct PictureUse {
    pub submitted: u32,
    pub repeated: u32,
    longest: u32,
    start: u32,
    runs: u32,
    spacing: Option<(u32, u32)>,
}

impl PictureUse {
    /// Selection rate on the submitted output timeline, independent of wall
    /// time, codec lead-in and how much of a partial take was published.
    pub fn cadence_report(self, mode: crate::RecordingMode) -> Option<String> {
        if self.runs == 0 || self.runs > self.repeated || self.repeated >= self.submitted {
            return None;
        }
        let fresh = self.submitted - self.repeated;
        let unit = if fresh == 1 { "selection" } else { "selections" };
        let fps = mode.fps();
        let rate = f64::from(fresh) * f64::from(fps) / f64::from(self.submitted);
        let spacing = match self.spacing {
            None => String::new(),
            Some((lo, hi)) if lo == hi => format!(", starts {lo} frames apart"),
            Some((lo, hi)) => format!(", starts {lo}–{hi} frames apart"),
        };
        Some(format!(
            "Picture cadence  ·  {fresh} new {unit} in {} submitted frames ({rate:.2}/s at {fps} fps)  ·  Repeat runs {}{spacing}",
            self.submitted, self.runs
        ))
    }

    /// First longest run of repeats. Excludes the original selection and
    /// the encoder lead-in. Zero-based, end exclusive.
    pub fn longest_repeat(self) -> Option<std::ops::Range<u32>> {
        (self.longest > 0).then(|| self.start..self.start + self.longest)
    }
}

impl std::fmt::Display for PictureUse {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(
            f,
            "Source pictures: {} submitted, repeats {}",
            self.submitted, self.repeated
        )?;
        if let Some(run) = self.longest_repeat() {
            write!(f, ", longest {} from frame {}", run.len(), run.start)?;
        }
        Ok(())
    }
}

impl Control {
    /// Read after the recording attempt exits, including on interruption.
    pub fn picture_use(&self) -> Option<PictureUse> {
        self.0.pictures.get().copied()
    }
}

#[cfg(any(
    test,
    windows,
    all(target_os = "linux", feature = "linux-pipewire"),
    all(target_os = "macos", feature = "macos-capture")
))]
mod producer {
    use super::*;

    #[derive(Default)]
    pub(crate) struct PictureTracker {
        control: Option<Control>,
        previous: Option<u64>,
        run: u32,
        last_run: Option<u32>,
        pub(crate) stats: PictureUse,
    }

    impl PictureTracker {
        pub(crate) fn new(control: &Control) -> Self {
            let mut tracker = Self::default();
            tracker.control = Some(control.clone());
            tracker
        }

        /// Only call after successful submission, using the selected
        /// picture's media timestamp, never its arrival time or output PTS.
        pub(crate) fn observe(&mut self, stamp: u64) -> bool {
            let repeated = self.previous.replace(stamp) == Some(stamp);
            self.stats.submitted += 1;
            if repeated {
                if self.run == 0 {
                    self.stats.runs += 1;
                    if let Some(last) = self.last_run.replace(self.stats.submitted) {
                        let step = self.stats.submitted - last;
                        let (min, max) = self.stats.spacing.get_or_insert((step, step));
                        *min = (*min).min(step);
                        *max = (*max).max(step);
                    }
                }
                self.stats.repeated += 1;
                self.run += 1;
                if self.run > self.stats.longest {
                    self.stats.longest = self.run;
                    self.stats.start = self.stats.submitted - self.run;
                }
            } else {
                self.run = 0;
            }
            repeated
        }
    }

    impl Drop for PictureTracker {
        fn drop(&mut self) {
            if let Some(control) = &self.control
                && self.stats.submitted != 0
                && self.stats.submitted == control.frames()
            {
                let _ = control.0.pictures.set(self.stats);
            }
        }
    }
}

#[cfg(any(
    test,
    windows,
    all(target_os = "linux", feature = "linux-pipewire"),
    all(target_os = "macos", feature = "macos-capture")
))]
pub(crate) use producer::PictureTracker;

#[test]
fn cadence_measures_regular_repeats_in_output_frames() {
    use crate::RecordingMode;
    let mut tracker = PictureTracker::default();
    for slot in 0..90 {
        tracker.observe((slot * 5 + 4) / 6);
    }
    let stats = tracker.stats;
    assert_eq!(stats.longest_repeat(), Some(5..6));
    assert_eq!(
        stats.cadence_report(RecordingMode::Hd30).unwrap(),
        "Picture cadence  ·  75 new selections in 90 submitted frames (25.00/s at 30 fps)  ·  Repeat runs 15, starts 6 frames apart"
    );
    assert!(
        stats
            .cadence_report(RecordingMode::FullHd60)
            .unwrap()
            .contains("50.00/s at 60 fps")
    );
}

#[test]
fn cadence_counts_a_freeze_once_and_omits_unmeasured_spacing() {
    let mode = crate::RecordingMode::FullHd30;
    let mut tracker = PictureTracker::default();
    assert!(tracker.stats.cadence_report(mode).is_none());
    tracker.observe(0);
    tracker.observe(1);
    assert!(tracker.stats.cadence_report(mode).is_none());
    for stamp in [1, 1, 1] {
        tracker.observe(stamp);
    }
    assert!(
        tracker
            .stats
            .cadence_report(mode)
            .unwrap()
            .ends_with("Repeat runs 1")
    );
    for stamp in [2, 2, 3, 3] {
        tracker.observe(stamp);
    }
    assert!(
        tracker
            .stats
            .cadence_report(mode)
            .unwrap()
            .ends_with("Repeat runs 3, starts 2–4 frames apart")
    );
}

#[test]
fn repeated_source_counts_exclude_the_original_and_keep_the_first_tie() {
    let control = Control::default();
    let mut tracker = PictureTracker::new(&control);
    for stamp in [10, 10, 11, 11, 11, 12, 12, 12] {
        tracker.observe(stamp);
    }
    control.submitted(8);
    assert!(control.picture_use().is_none());
    drop(tracker);
    let stats = control.picture_use().unwrap();
    assert_eq!((stats.submitted, stats.repeated), (8, 5));
    assert_eq!(stats.longest_repeat(), Some(3..5));
    assert_eq!(
        stats.to_string(),
        "Source pictures: 8 submitted, repeats 5, longest 2 from frame 3"
    );
    assert!(control.next_attempt().picture_use().is_none());
}

#[test]
fn empty_or_inconsistent_observations_are_not_a_clean_take() {
    let control = Control::default();
    drop(PictureTracker::new(&control));
    assert!(control.picture_use().is_none());
    let mut tracker = PictureTracker::new(&control);
    tracker.observe(0);
    drop(tracker);
    assert!(control.picture_use().is_none());
    let mut tracker = PictureTracker::new(&control);
    tracker.observe(0);
    tracker.observe(1);
    control.submitted(2);
    drop(tracker);
    assert_eq!(control.picture_use().unwrap().longest_repeat(), None);
    assert_eq!(
        control.picture_use().unwrap().to_string(),
        "Source pictures: 2 submitted, repeats 0"
    );
}
