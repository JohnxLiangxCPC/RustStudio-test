//! Application receipt through egui texture submission or cache hit.
//! This excludes upstream device buffering, GPU execution and display scanout.
use std::time::{Duration, Instant};

const LIMIT: Duration = Duration::from_millis(150);
const LAST_BIN: usize = 1000;

#[derive(Default)]
pub(super) struct Delivery {
    pub reads: super::preview_poll::Reads,
    last: Option<Instant>,
    preview: Phase,
    recording: Phase,
    #[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
    pub trial: Trial,
}

impl Delivery {
    pub(super) fn observe(&mut self, recording: bool, points: [Instant; 5]) {
        let received = points[0];
        let phase = if recording {
            &mut self.recording
        } else {
            &mut self.preview
        };
        // A static source can span Start. Count held pictures separately
        // even when the previous delivery belonged to the other phase.
        if self.last.replace(received) == Some(received) {
            phase.held += 1;
            return;
        }
        phase.add(std::array::from_fn(|i| points[i + 1] - points[i]));
        #[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
        if recording {
            self.trial.image(phase.samples, points);
        }
    }

    #[cfg(test)]
    pub(super) fn synthetic(&mut self, received: Instant, recording: bool, delivered: Instant) {
        self.observe(
            recording,
            [received, delivered, delivered, delivered, delivered],
        );
    }

    pub(super) fn phases(&self) -> [(&'static str, &Phase); 2] {
        [("Preview", &self.preview), ("Recording", &self.recording)]
    }
}

#[derive(Default)]
pub(super) struct Phase {
    bins: Vec<u64>,
    pub samples: u64,
    pub held: u64,
    /// Count the first crossing only, in order from source receipt to UI.
    pub crossings: [u64; 4],
    /// Keep the four adjacent spans of one frame, never independent maxima.
    pub peak: [Duration; 4],
    pub peak_index: u64,
}

impl Phase {
    pub(super) fn over_limit(&self) -> u64 {
        self.crossings.iter().sum()
    }

    pub(super) fn peak_ms(&self) -> u128 {
        self.peak
            .iter()
            .sum::<Duration>()
            .as_nanos()
            .div_ceil(1_000_000)
    }

    fn add(&mut self, spans: [Duration; 4]) {
        self.samples += 1;
        let mut age = Duration::ZERO;
        for (count, span) in self.crossings.iter_mut().zip(spans) {
            let previous = age;
            age += span;
            *count += u64::from(previous <= LIMIT && age > LIMIT);
        }
        if self.samples == 1 || age > self.peak.iter().sum() {
            self.peak = spans;
            self.peak_index = self.samples;
        }
        let ms = age.as_nanos().div_ceil(1_000_000);
        if ms <= LAST_BIN as u128 {
            if self.bins.is_empty() {
                self.bins.resize(LAST_BIN + 1, 0);
            }
            self.bins[ms as usize] += 1;
        }
    }

    /// Nearest rank, rounded up to whole milliseconds. If the percentile
    /// falls outside the histogram, the peak remains a conservative bound.
    pub(super) fn p95_upper_ms(&self) -> Option<u128> {
        if self.samples == 0 {
            return None;
        }
        let mut rank = self.samples - self.samples / 20;
        for (ms, &count) in self.bins.iter().enumerate() {
            if rank <= count {
                return Some(ms as u128);
            }
            rank -= count;
        }
        Some(self.peak_ms())
    }
}

#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
#[derive(Default)]
pub(super) struct Trial {
    pub hidden: bool,
    pub timers: [Option<Duration>; 2],
    samples: [Option<(u64, Duration, Duration)>; 2],
}

#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
impl Trial {
    fn image(&mut self, index: u64, [receipt, _, ready, taken, end]: [Instant; 5]) {
        // A loaded worker might not deliver a new recording picture until
        // the window is restored. Report that sample only once by index.
        let sample = (index, end - receipt, taken - ready);
        self.samples[0].get_or_insert(sample);
        if self.hidden {
            self.samples[1].get_or_insert(sample);
        }
    }

    pub(super) fn report(&self) {
        for (i, event) in ["start", "restore"].into_iter().enumerate() {
            let delay = self.timers[i].expect("missing transition timer");
            let (index, age, wait) = self.samples[i].expect("missing new recording picture");
            println!(
                "Lite reacquire {event}: poll {} ns, sample #{index}, age {} ns, wait {} ns",
                delay.as_nanos(),
                age.as_nanos(),
                wait.as_nanos()
            );
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn nearest_rank_keeps_the_exact_limit_and_rounds_up_submillisecond_excess() {
        let mut phase = Phase::default();
        let source_only = |age| [age, Duration::ZERO, Duration::ZERO, Duration::ZERO];
        assert_eq!(phase.p95_upper_ms(), None);
        phase.add(source_only(Duration::ZERO));
        assert_eq!(phase.p95_upper_ms(), Some(0));
        for _ in 1..19 {
            phase.add(source_only(Duration::from_millis(150)));
        }
        phase.add(source_only(
            Duration::from_millis(150) + Duration::from_nanos(1),
        ));
        assert_eq!(phase.p95_upper_ms(), Some(150));
        assert_eq!(phase.over_limit(), 1);
        phase.add(source_only(Duration::from_secs(2)));
        assert_eq!(phase.p95_upper_ms(), Some(151));
        assert_eq!(phase.over_limit(), 2);
        phase.add(source_only(Duration::from_millis(1001)));
        assert_eq!(phase.p95_upper_ms(), Some(2000));
        assert_eq!(phase.bins.len(), LAST_BIN + 1);
    }

    #[test]
    fn attribute_each_crossing_once_and_keep_the_exact_worst_frame() {
        let mut phase = Phase::default();
        let ms = Duration::from_millis;
        let ns = Duration::from_nanos(1);
        for spans in [
            [ms(150), ms(0), ms(0), ms(0)],
            [ms(150) + ns, ns, ns, ns],
            [ms(150), ns, ms(1), ms(0)],
            [ms(80), ms(5), ms(66), ns * 2],
            [ms(100), ms(0), ms(50), ns],
        ] {
            phase.add(spans);
        }
        assert_eq!(phase.crossings, [1; 4]);
        assert_eq!(phase.over_limit(), 4);
        assert_eq!(phase.peak_index, 4);
        assert_eq!(phase.peak, [ms(80), ms(5), ms(66), ns * 2]);
        assert_eq!(phase.peak_ms(), 152);
        phase.add([ms(151), ns, ns, ms(0)]);
        assert_eq!(phase.peak_index, 4);
        assert_eq!(phase.crossings, [2, 1, 1, 1]);
    }

    #[test]
    fn held_screen_does_not_distort_either_phase_and_new_selection_starts_empty() {
        let mut app = super::super::Desktop::new(false);
        let source = Instant::now();
        let tick = Duration::from_millis(100);
        app.delivery.synthetic(source, false, source + tick);
        app.delivery.synthetic(source, false, source + tick * 2);
        app.delivery.synthetic(source, true, source + tick * 3);
        assert_eq!(app.delivery.recording.p95_upper_ms(), None);
        app.delivery
            .synthetic(source + tick * 3, true, source + tick * 5);
        app.clear_preview();
        for ((_, phase), ms) in app.delivery.phases().into_iter().zip([100, 200]) {
            assert_eq!((phase.samples, phase.held), (1, 1));
            assert_eq!(phase.p95_upper_ms(), Some(ms));
            assert_eq!(phase.peak_index, 1);
            assert_eq!(phase.over_limit(), u64::from(ms > 150));
        }
        app.folder.clear();
        app.select_source();
        assert!(
            app.delivery
                .phases()
                .iter()
                .all(|(_, p)| p.samples + p.held == 0)
        );
        assert!(app.delivery.last.is_none());
    }
}
