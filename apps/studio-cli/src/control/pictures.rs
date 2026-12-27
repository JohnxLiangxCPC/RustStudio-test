//! Count source selections on the producer. No pixel comparisons, per-frame
//! allocations or cross-thread synchronization on the recording path.
use super::Control;

/// Complete picture intervals accepted by the encoder, excluding any
/// codec lead-in. Unconfirmed frames can still be in a partial file.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct SubmittedVideo {
    submitted: u32,
    published: u32,
}

impl SubmittedVideo {
    /// Both counts refer to submitted picture intervals, without lead-in.
    pub fn new(submitted: u32, published: u32) -> Option<Self> {
        (submitted > 0 && published <= submitted).then_some(Self {
            submitted,
            published,
        })
    }

    pub fn published(self) -> u32 {
        self.published
    }

    pub fn unconfirmed(self) -> u32 {
        self.submitted - self.published
    }
}

impl std::fmt::Display for SubmittedVideo {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(
            f,
            "Video frames  ·  {} submitted, {} saved, {} unconfirmed",
            self.submitted,
            self.published,
            self.unconfirmed()
        )
    }
}

/// Source pictures used by submitted intervals. Reuse says nothing about
/// why a new image was unavailable or which frames reached the final file.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct PictureUse {
    pub submitted: u32,
    pub repeated: u32,
    longest: u32,
    start: u32,
}

impl PictureUse {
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
