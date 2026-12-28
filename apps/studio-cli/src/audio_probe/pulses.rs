//! Measure a shared calibration signal after clock correction, before gain.
//! Retain only counters and relative 48 kHz sample positions, never audio.
use std::io;
use studio_core::audio::{BlockCoverage, FRAMES, MixBlock};
use studio_media::SAMPLE_RATE;

const SECOND: u64 = SAMPLE_RATE as u64;
const GUARD: u64 = SECOND / 200; // 5 ms of valid quiet on each side.
const THRESHOLD: f32 = 0.1;

// Count only received frames that cross the detector threshold. A reset
// belongs to the first missing frame, a short guard to the first active one,
// and an invalid burst to the quiet frame that completed its inspection.
#[derive(Clone, Copy, Default)]
struct Activity {
    active: u16,
    short_guards: u16,
    resets: u16,
    invalid: u16,
}

impl std::fmt::Display for Activity {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(
            f,
            "active {}, short guards {}, resets {}, invalid {}",
            self.active, self.short_guards, self.resets, self.invalid
        )
    }
}

#[derive(Default)]
struct Detector {
    quiet: u64,
    burst: Option<Burst>,
    // Only armed by a traced gap. The first threshold crossing after a
    // gap can arrive before enough valid quiet has been observed.
    last_missing: Option<u64>,
    short_guard: Option<(u64, u64)>,
}

struct Burst {
    start: u64,
    last: u64,
    channel: usize,
    positive: bool,
    transition: u64,
    changes: u64,
    active: u64,
    irregular: bool,
}

impl Burst {
    // Ten cycles of a 1 kHz bipolar signal, allowing for resampled crossings.
    // A match alone says nothing about the missing audio or the quiet guard.
    fn matches_waveform(&self) -> bool {
        !self.irregular
            && (432..=528).contains(&(self.last - self.start + 1))
            && (18..=20).contains(&self.changes)
            && self.active >= 240
    }
}

impl Detector {
    fn missing(&mut self, traced_at: Option<u64>) {
        self.quiet = 0;
        self.burst = None;
        self.last_missing = traced_at;
    }

    fn sample(&mut self, at: u64, frame: [f32; 2], activity: &mut Activity) -> Option<u64> {
        let channel = self.burst.as_ref().map_or_else(
            || usize::from(frame[1].abs() > frame[0].abs()),
            |b| b.channel,
        );
        let value = frame[channel];
        if value.abs() < THRESHOLD {
            self.quiet += 1;
            if self.quiet != GUARD {
                return None;
            }
            self.last_missing = None;
            let b = self.burst.take()?;
            let valid = b.matches_waveform();
            activity.invalid += u16::from(!valid);
            return valid.then_some(b.start);
        }
        activity.active += 1;
        let positive = value > 0.0;
        if let Some(b) = &mut self.burst {
            b.last = at;
            b.active += 1;
            if positive != b.positive {
                b.irregular |= !(19..=29).contains(&(at - b.transition));
                b.transition = at;
                b.positive = positive;
                b.changes += 1;
            }
        } else if self.quiet >= GUARD {
            self.burst = Some(Burst {
                start: at,
                last: at,
                channel,
                positive,
                transition: at,
                changes: 0,
                active: 1,
                irregular: false,
            });
        } else if let Some(missing) = self.last_missing.take() {
            activity.short_guards += 1;
            self.short_guard.get_or_insert((missing, at));
        }
        self.quiet = 0;
        None
    }
}

// Keep the first failed comparison. Later replacement markers must not
// turn the original failure into an apparent drift estimate.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum Rejection {
    Repeated(usize),
    Separation,
    Interval { input: usize, frames: u64 },
    Capacity,
    Unpaired(usize),
    TooFew,
    Count,
    Start,
    End,
}

impl std::fmt::Display for Rejection {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        let inputs = ["system", "microphone"];
        match *self {
            Self::Repeated(i) => write!(f, "repeated {} marker before pairing", inputs[i]),
            Self::Separation => f.write_str("markers more than 250 ms apart"),
            Self::Interval { input, frames } => write!(
                f,
                "{} interval {frames} frames outside {}..={}",
                inputs[input],
                SECOND - SECOND / 10,
                SECOND + SECOND / 10
            ),
            Self::Capacity => f.write_str("trace capacity exceeded"),
            Self::Unpaired(i) => write!(f, "unpaired {} marker at end", inputs[i]),
            Self::TooFew => f.write_str("fewer than two pairs"),
            Self::Count => f.write_str("pair count inconsistent with duration"),
            Self::Start => f.write_str("first marker too late"),
            Self::End => f.write_str("last marker too early"),
        }
    }
}

#[derive(Default)]
pub(super) struct Comparison {
    detectors: [Detector; 2],
    pending: [Option<u64>; 2],
    invalid: Option<Rejection>,
    pairs: u64,
    first: [u64; 2],
    last: [u64; 2],
    minimum: i64,
    maximum: i64,
    trace: Option<Trace>,
}

struct CandidateReset {
    start: u64,
    last: u64,
    missing: u64,
    matches_waveform: bool,
}

// Only explicit dual-input traces opt in. Each second can contain at
// most 48,000 missing frames per input, and fewer marker onsets.
// Reserve all three arrays before polling, including one extra edge pair.
struct Trace {
    // Record only the first gap that discards an in-progress candidate on
    // each input. An incomplete candidate is never counted as a marker.
    resets: [Option<CandidateReset>; 2],
    pairs: Vec<[u64; 2]>,
    missing: Vec<[u16; 2]>,
    markers: Vec<[u16; 2]>,
    activity: Vec<[Activity; 2]>,
}

impl Trace {
    fn append(&self, output: &mut String) {
        use std::fmt::Write;
        for (i, [system, mic]) in self.pairs.iter().enumerate() {
            write!(
                output,
                "\nPulse pair {i}: system {system}, microphone {mic}"
            )
            .unwrap();
        }
        for (i, [system, mic]) in self.missing.iter().enumerate() {
            write!(
                output,
                "\nPulse second {i}: system missing {system}, microphone missing {mic}"
            )
            .unwrap();
        }
    }
}

/// The pairs can be valid even when input was lost between or outside them.
/// Shared missing positions count once on the mixed timeline.
pub(super) fn continuity_warning([system, microphone]: [u64; 2], shared: u64) -> Option<String> {
    let missing = system + microphone - shared;
    (missing != 0).then(|| {
        format!(
            "Warning: pulses paired, but audio was incomplete. At least one input was missing for {missing} stereo frames at 48000 Hz ({shared} missing on both)."
        )
    })
}

#[test]
fn calibration_warning_counts_overlapping_losses_once() {
    assert!(continuity_warning([0, 0], 0).is_none());
    for (lost, shared, total) in [
        ([480, 240], 0, 720),
        ([480, 240], 120, 600),
        ([480, 480], 480, 480),
    ] {
        let warning = continuity_warning(lost, shared).unwrap();
        assert!(warning.contains(&format!("for {total} stereo frames")));
        assert!(warning.contains(&format!("({shared} missing on both)")));
    }
}

fn offset([system, mic]: [u64; 2]) -> i64 {
    mic as i64 - system as i64
}

impl Comparison {
    #[cfg(any(test, windows, all(target_os = "linux", feature = "linux-pipewire")))]
    pub(super) fn traced(seconds: u32) -> io::Result<Self> {
        if !(3..=28800).contains(&seconds) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "pulse trace requires 3 through 28800 seconds",
            ));
        }
        Ok(Self::with_trace_capacity(seconds))
    }

    pub(super) fn with_trace_capacity(seconds: u32) -> Self {
        Self {
            trace: Some(Trace {
                resets: [None, None],
                pairs: Vec::with_capacity(seconds as usize + 1),
                missing: vec![[0; 2]; seconds as usize],
                markers: vec![[0; 2]; seconds as usize],
                activity: vec![[Activity::default(); 2]; seconds as usize],
            }),
            ..Self::default()
        }
    }

    #[cfg(any(test, all(target_os = "macos", feature = "macos-capture")))]
    pub(super) fn check_block(&self, start: u64) -> io::Result<()> {
        if let Some(trace) = &self.trace
            && start / SECOND >= trace.missing.len() as u64
        {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "Host pulse trace exceeded its time budget.",
            ));
        }
        Ok(())
    }

    #[cfg(any(test, all(target_os = "macos", feature = "macos-capture")))]
    pub(super) fn trim_host_trace(&mut self, frames: u64) {
        if let Some(trace) = &mut self.trace {
            let seconds = frames.div_ceil(SECOND) as usize;
            trace.missing.truncate(seconds);
            trace.markers.truncate(seconds);
            trace.activity.truncate(seconds);
        }
    }

    pub(super) fn observe(
        &mut self,
        index: usize,
        start: u64,
        block: &MixBlock,
        coverage: &BlockCoverage,
    ) {
        let second = (start / SECOND) as usize;
        let mut activity = Activity::default();
        if let Some(trace) = &mut self.trace {
            // All observations are aligned 10 ms blocks starting at mix offset zero.
            activity = trace.activity[second][index];
            let bucket = &mut trace.missing[second];
            bucket[index] += (FRAMES - coverage.received()) as u16;
        }
        let mut gaps = coverage.missing_offsets().peekable();
        for (i, &sample) in block.iter().enumerate() {
            if gaps.next_if_eq(&i).is_some() {
                // Missing PCM cannot serve as the quiet guard or split a burst.
                if let Some(burst) = &self.detectors[index].burst
                    && let Some(trace) = &mut self.trace
                {
                    activity.resets += 1;
                    trace.resets[index].get_or_insert(CandidateReset {
                        start: burst.start,
                        last: burst.last,
                        missing: start + i as u64,
                        matches_waveform: burst.matches_waveform(),
                    });
                }
                self.detectors[index].missing(self.trace.is_some().then_some(start + i as u64));
            } else if let Some(onset) =
                self.detectors[index].sample(start + i as u64, sample, &mut activity)
            {
                if let Some(trace) = &mut self.trace {
                    // A marker crossing a second belongs to its onset, not the end of its guard.
                    trace.markers[(onset / SECOND) as usize][index] += 1;
                }
                self.accept(index, onset);
            }
        }
        if let Some(trace) = &mut self.trace {
            trace.activity[second][index] = activity;
        }
    }

    fn accept(&mut self, index: usize, onset: u64) {
        if self.pending[index].replace(onset).is_some() {
            self.invalid.get_or_insert(Rejection::Repeated(index));
        }
        let [Some(system), Some(mic)] = self.pending else {
            return;
        };
        self.pending = [None; 2];
        let pair = [system, mic];
        if system.abs_diff(mic) > SECOND / 4 {
            self.invalid.get_or_insert(Rejection::Separation);
        }
        let delta = offset(pair);
        if self.pairs == 0 {
            self.first = pair;
            self.minimum = delta;
            self.maximum = delta;
        } else {
            for (input, (now, prev)) in pair.into_iter().zip(self.last).enumerate() {
                let frames = now.saturating_sub(prev);
                if frames.abs_diff(SECOND) > SECOND / 10 {
                    self.invalid
                        .get_or_insert(Rejection::Interval { input, frames });
                }
            }
            self.minimum = self.minimum.min(delta);
            self.maximum = self.maximum.max(delta);
        }
        if let Some(trace) = &mut self.trace {
            if trace.pairs.len() <= trace.missing.len() {
                trace.pairs.push(pair);
            } else {
                self.invalid.get_or_insert(Rejection::Capacity);
            }
        }
        self.last = pair;
        self.pairs += 1;
    }

    fn rejection(&self, frames: u64) -> Option<Rejection> {
        let edge = SECOND + 2 * FRAMES as u64;
        if self.invalid.is_some() {
            self.invalid
        } else if let Some(input) = self.pending.iter().position(Option::is_some) {
            Some(Rejection::Unpaired(input))
        } else if self.pairs < 2 {
            Some(Rejection::TooFew)
        } else if self.pairs.abs_diff(frames / SECOND) > 1 {
            Some(Rejection::Count)
        } else if self.first.iter().any(|&t| t > edge) {
            Some(Rejection::Start)
        } else if self.last.iter().any(|&t| frames.saturating_sub(t) > edge) {
            Some(Rejection::End)
        } else {
            None
        }
    }

    /// On input loss, include the measured part of the last second without
    /// counting unobserved time as silence or validating a shortened train.
    #[cfg(any(test, all(target_os = "linux", feature = "linux-pipewire")))]
    pub(super) fn write_interrupted(&self, frames: u64, mut out: impl io::Write) -> io::Result<()> {
        let Some(trace) = &self.trace else {
            return Ok(());
        };
        let requested = trace.missing.len() as u64 * SECOND;
        if frames == 0 || frames >= requested || !frames.is_multiple_of(FRAMES as u64) {
            return Ok(());
        }
        writeln!(
            out,
            "Interrupted pulse probe: {frames} of {requested} frames at {SECOND} Hz"
        )?;
        for i in 0..frames.div_ceil(SECOND) as usize {
            let [left, right] = trace.missing[i];
            let [system, mic] = trace.markers[i];
            writeln!(
                out,
                "Interrupted pulse second {i}: system missing {left}, markers {system}, microphone missing {right}, markers {mic}"
            )?;
        }
        Ok(())
    }

    /// Preserve detector counts and the failed check without publishing pairs.
    pub(super) fn rejection_counts(&self, frames: u64) -> Option<String> {
        let trace = self.trace.as_ref()?;
        let reason = self.rejection(frames)?;
        let mut lines = Vec::with_capacity(2 * trace.missing.len() + 5);
        for (i, ([left, right], [system, mic])) in
            trace.missing.iter().zip(&trace.markers).enumerate()
        {
            lines.push(format!("Rejected pulse second {i}: system missing {left}, markers {system}, microphone missing {right}, markers {mic}"));
        }
        for (i, [system, mic]) in trace.activity.iter().enumerate() {
            lines.push(format!(
                "Rejected pulse activity {i}: system {system}, microphone {mic}"
            ));
        }
        for (name, reset) in ["system", "microphone"].into_iter().zip(&trace.resets) {
            let prefix = format!("Rejected pulse reset {name}:");
            lines.push(match reset {
                Some(r) => format!(
                    "{prefix} candidate {}, last active {}, first missing {}, waveform {}, quiet {} of {GUARD}",
                    r.start, r.last, r.missing,
                    if r.matches_waveform { "matched" } else { "unmatched" },
                    r.missing - r.last - 1
                ),
                None => format!("{prefix} none"),
            });
        }
        for (name, detector) in ["system", "microphone"].into_iter().zip(&self.detectors) {
            let prefix = format!("Rejected pulse guard {name}:");
            lines.push(match detector.short_guard {
                Some((missing, active)) => {
                    format!("{prefix} last missing {missing}, first active {active}")
                }
                None => format!("{prefix} none"),
            });
        }
        lines.push(format!("Rejected pulse check: {reason}"));
        Some(lines.join("\n"))
    }

    pub(super) fn report(&self, frames: u64) -> io::Result<String> {
        // Do not estimate drift across absent, extra or cycle-shifted markers.
        if let Some(reason) = self.rejection(frames) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                format!(
                    "Incomplete or ambiguous pulse train ({reason}). Supply one shared 10 ms, 1 kHz pulse per second on both inputs."
                ),
            ));
        }
        let first = offset(self.first);
        let last = offset(self.last);
        let mut report = format!(
            "Input pulses: {} pairs at 48000 Hz, system {}..{}, mic minus system first {first}, last {last}, min {}, max {}, change {} frames",
            self.pairs,
            self.first[0],
            self.last[0],
            self.minimum,
            self.maximum,
            last - first
        );
        if let Some(trace) = &self.trace {
            trace.append(&mut report);
        }
        Ok(report)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use studio_core::audio::{ClockedInput, TimelineBuffer};

    // Offset both streams from zero and straddle mix blocks. Send opposite
    // polarities on the two channels so a mono sum would erase each marker.
    fn compare(deltas: [i64; 4], missing: Option<(usize, u64)>, period: u64) -> io::Result<String> {
        compare_with(Comparison::default(), deltas, missing, period)
    }

    fn compare_with(
        mut comparison: Comparison,
        deltas: [i64; 4],
        missing: Option<(usize, u64)>,
        period: u64,
    ) -> io::Result<String> {
        let mut inputs = [ClockedInput::default(), ClockedInput::default()];
        let mut levels = super::super::Levels::default();
        for block in 0..400 {
            let relative = block * FRAMES as u64;
            let at = 10_000_000 + relative;
            for (i, input) in inputs.iter_mut().enumerate() {
                let mut pcm = [[0.0; 2]; FRAMES];
                let second = relative / SECOND;
                let delta = if i == 1 { deltas[second as usize] } else { 0 };
                let start = (second * SECOND + 12_123)
                    .checked_add_signed(delta)
                    .unwrap();
                for (j, frame) in pcm.iter_mut().enumerate() {
                    let pos = relative + j as u64;
                    if (start..start + 480).contains(&pos) {
                        let s = if ((pos - start) % period) < period / 2 {
                            0.5
                        } else {
                            -0.5
                        };
                        *frame = if i == 0 { [s, -s] } else { [0.0, -s] };
                    }
                }
                if missing != Some((i, block)) {
                    input.push(at, &pcm, false).unwrap();
                }
            }
            levels
                .sum_observed(&mut inputs, at, |i, pcm, coverage| {
                    comparison.observe(i, relative, pcm, coverage);
                })
                .unwrap();
        }
        comparison.report(4 * SECOND)
    }

    #[test]
    fn short_trace_counts_missing_frames_separately_from_marker_timing() {
        for seconds in [0, 2, 28801, u32::MAX] {
            assert!(Comparison::traced(seconds).is_err());
        }
        let report = compare_with(
            Comparison::traced(4).unwrap(),
            [-96, 240, -192, 48],
            Some((1, 150)),
            48,
        )
        .unwrap();
        assert_eq!(report.lines().count(), 9);
        assert!(report.contains("Pulse pair 2: system 108123, microphone 107931"));
        assert!(report.contains("Pulse second 1: system missing 0, microphone missing 480"));
        assert!(report.ends_with("Pulse second 3: system missing 0, microphone missing 0"));
        assert!(compare_with(Comparison::traced(4).unwrap(), [0; 4], Some((1, 125)), 48).is_err());
    }

    #[test]
    fn rejected_trace_counts_independent_markers_by_onset_without_claiming_a_pair() {
        let mut cmp = Comparison::traced(3).unwrap();
        let mut inputs = [ClockedInput::default(), ClockedInput::default()];
        let mut levels = super::super::Levels::default();
        for block in 0..300 {
            let start = block * FRAMES as u64;
            let mut frames = [[0.0; 2]; FRAMES];
            for (i, frame) in frames.iter_mut().enumerate() {
                let at = start + i as u64;
                if (SECOND - 240..SECOND + 240).contains(&at) {
                    *frame = [if at % 48 < 24 { 0.5 } else { -0.5 }; 2];
                }
            }
            inputs[0].push(start, &frames, false).unwrap();
            levels
                .sum_observed(&mut inputs, start, |i, pcm, coverage| {
                    cmp.observe(i, start, pcm, coverage);
                })
                .unwrap();
        }
        assert!(cmp.report(3 * SECOND).is_err());
        let counts = cmp.rejection_counts(3 * SECOND).unwrap();
        assert_eq!(counts.lines().count(), 11);
        assert!(counts.contains("Rejected pulse reset system: none"));
        assert!(counts.contains("Rejected pulse reset microphone: none"));
        assert!(counts.ends_with("Rejected pulse check: unpaired system marker at end"));
        assert!(counts.starts_with("Rejected pulse second 0: system missing 0, markers 1, microphone missing 48000, markers 0"));
        assert!(counts.contains("second 1: system missing 0, markers 0"));
        assert!(!counts.contains("Pulse pair"));
        assert!(Comparison::default().rejection_counts(3 * SECOND).is_none());
    }

    #[test]
    fn first_candidate_reset_is_per_input_and_can_interrupt_the_quiet_guard() {
        let mut cmp = Comparison::traced(3).unwrap();
        let mut inputs = [ClockedInput::default(), ClockedInput::default()];
        let mut levels = super::super::Levels::default();
        for block in 0..300 {
            let start = block * FRAMES as u64;
            for (index, input) in inputs.iter_mut().enumerate() {
                // The first missing block starts on a second boundary.
                // The second interruption must not overwrite the first.
                if block == 100 || block == 200 {
                    continue;
                }
                let mut samples = [[0.0; 2]; FRAMES];
                let onset = SECOND - [321, 600][index];
                for (i, frame) in samples.iter_mut().enumerate() {
                    let at = start + i as u64;
                    if (onset..onset + 480).contains(&at)
                        || (onset + SECOND..onset + SECOND + 480).contains(&at)
                    {
                        *frame = [if at % 48 < 24 { 0.5 } else { -0.5 }; 2];
                    }
                }
                input.push(start, &samples, false).unwrap();
            }
            levels
                .sum_observed(&mut inputs, start, |i, pcm, coverage| {
                    cmp.observe(i, start, pcm, coverage);
                })
                .unwrap();
        }
        let text = cmp.rejection_counts(3 * SECOND).unwrap();
        assert!(text.contains(
            "Rejected pulse reset system: candidate 47679, last active 47999, first missing 48000, waveform unmatched, quiet 0 of 240"
        ));
        let activity = &cmp.trace.as_ref().unwrap().activity;
        assert_eq!(activity[0][0].resets, 0);
        assert_eq!(activity[1][0].resets, 1);
        assert_eq!(activity[1][1].resets, 1);
        assert!(text.contains("Rejected pulse reset microphone: candidate 47400, last active 47879, first missing 48000, waveform matched, quiet 120 of 240"));
        assert!(text.ends_with("Rejected pulse check: fewer than two pairs"));
        assert!(!text.contains("Pulse pair"));
        assert_eq!(cmp.pairs, 0);
    }

    fn shared_gap_trial(onsets: [u64; 2], gap: std::ops::Range<u64>) -> Comparison {
        let mut cmp = Comparison::traced(3).unwrap();
        let mut inputs = [TimelineBuffer::default(), TimelineBuffer::default()];
        for block in 0..300 {
            let start = block * FRAMES as u64;
            for (index, input) in inputs.iter_mut().enumerate() {
                let onset = onsets[index];
                let mut samples = [[0.0; 2]; FRAMES];
                for (i, frame) in samples.iter_mut().enumerate() {
                    let at = (start + i as u64) % SECOND;
                    if (onset..onset + 477).contains(&at) {
                        *frame = [if (at - onset) % 48 < 24 { 0.5 } else { -0.5 }; 2];
                    }
                }
                let before = gap.start.saturating_sub(start).min(FRAMES as u64) as usize;
                let after = gap.end.saturating_sub(start).min(FRAMES as u64) as usize;
                input.push(start, &samples[..before]);
                input.push(start + after as u64, &samples[after..]);
                let coverage = input.read_coverage(start, &mut samples);
                cmp.observe(index, start, &samples, &coverage);
            }
        }
        cmp
    }

    #[test]
    fn leading_quiet_after_shared_gap_is_counted_independently() {
        // The system crosses threshold first. The microphone follows
        // 120 frames later, with enough quiet even in the 120-frame case.
        for quiet in [0_u64, 119, 120, 239, 240, 241] {
            let end = 73_538 - quiet;
            let cmp = shared_gap_trial([25_538, 25_658], end - 512..end);
            let trace = cmp.trace.as_ref().unwrap();
            assert_eq!(trace.missing[1], [512, 512]);
            assert!(trace.resets.iter().all(Option::is_none));
            assert_eq!(
                trace.markers[1],
                [u16::from(quiet >= 240), u16::from(quiet >= 120)]
            );
            for (detector, onset) in cmp.detectors.iter().zip([73_538, 73_658]) {
                assert_eq!(
                    detector.short_guard,
                    (onset - end < GUARD).then_some((end - 1, onset))
                );
            }
            if quiet >= 240 {
                assert!(cmp.report(3 * SECOND).is_ok());
                assert!(cmp.rejection_counts(3 * SECOND).is_none());
            } else {
                let text = cmp.rejection_counts(3 * SECOND).unwrap();
                assert!(text.contains(&format!(
                    "Rejected pulse guard system: last missing {}, first active 73538",
                    end - 1
                )));
                assert!(!text.contains("Pulse pair"));
                if quiet >= 120 {
                    assert!(text.contains("Rejected pulse guard microphone: none"));
                    assert_eq!(cmp.rejection(3 * SECOND), Some(Rejection::Separation));
                }
            }
        }
    }

    #[test]
    fn rejected_activity_keeps_later_guards_and_malformed_bursts_separate() {
        let mut cmp = Comparison::traced(4).unwrap();
        let mut inputs = [ClockedInput::default(), ClockedInput::default()];
        let mut levels = super::super::Levels::default();
        for block in 0..400 {
            let at = block * FRAMES as u64;
            // Each of the first two seconds has a gap followed immediately
            // by a threshold crossing. Only the first is in the guard detail.
            if !matches!(block, 10 | 110) {
                let value = if matches!(block, 11 | 111 | 299) {
                    THRESHOLD
                } else {
                    0.0
                };
                inputs[0].push(at, &[[value; 2]; FRAMES], false).unwrap();
            }
            inputs[1].push(at, &[[0.0; 2]; FRAMES], false).unwrap();
            levels
                .sum_observed(&mut inputs, at, |i, pcm, coverage| {
                    cmp.observe(i, at, pcm, coverage);
                })
                .unwrap();
        }
        let text = cmp.rejection_counts(4 * SECOND).unwrap();
        for second in 0..2 {
            assert!(text.contains(&format!("Rejected pulse activity {second}: system active 480, short guards 1, resets 0, invalid 0")));
        }
        // Constant polarity fails when the trailing quiet guard completes.
        assert!(
            text.contains("activity 2: system active 480, short guards 0, resets 0, invalid 0")
        );
        assert!(text.contains("activity 3: system active 0, short guards 0, resets 0, invalid 1"));
        assert!(!text.contains("Pulse pair"));
    }

    #[test]
    fn first_short_guard_survives_later_silence_and_missing_frames() {
        let mut detector = Detector::default();
        let mut activity = Activity::default();
        detector.sample(0, [0.5; 2], &mut activity);
        assert!(detector.short_guard.is_none());
        for last in [SECOND - 1, 2 * SECOND - 1] {
            detector.missing(Some(last));
            for i in 1..=239 {
                detector.sample(last + i, [0.0; 2], &mut activity);
            }
            detector.sample(last + 240, [0.0, THRESHOLD], &mut activity);
            detector.sample(last + 241, [0.5; 2], &mut activity);
            assert_eq!(detector.short_guard, Some((SECOND - 1, SECOND + 239)));
        }
        assert_eq!(activity.short_guards, 2);
        assert_eq!(activity.active, 5);
    }

    #[test]
    fn waveform_match_alone_never_rescues_a_candidate_at_a_gap() {
        // The 18th polarity change is enough to match before the end of
        // this generated 477-frame signal. Neither gap has a quiet prefix.
        for (width, expected) in [(432, "unmatched"), (433, "matched"), (477, "matched")] {
            let gap = SECOND + 24_000 + width;
            let cmp = shared_gap_trial([24_000, 22_000], gap..gap + 1024);
            let trace = cmp.trace.as_ref().unwrap();
            assert_eq!(trace.markers[1], [0, 1]);
            assert!(cmp.rejection_counts(3 * SECOND).unwrap().contains(&format!(
                "first missing {gap}, waveform {expected}, quiet 0 of 240"
            )));
            assert!(cmp.report(3 * SECOND).is_err());
        }
    }

    #[test]
    fn shared_gap_rejects_only_the_marker_still_waiting_for_quiet() {
        // Recreate the private -120 frame control with generated samples.
        // The last active system sample is 74526. Move the gap through
        // the last 15 frames of its guard without changing the pulses.
        for gap in [74_752_u64, 74_766, 74_767] {
            let cmp = shared_gap_trial([26_050, 25_930], gap..gap + 1024);
            let trace = cmp.trace.as_ref().unwrap();
            assert_eq!(trace.missing[1], [1024, 1024]);
            assert!(trace.resets[1].is_none());
            if gap == 74_767 {
                assert_eq!(trace.markers[1], [1, 1]);
                assert!(trace.resets[0].is_none());
                assert!(cmp.report(3 * SECOND).is_ok());
            } else {
                assert_eq!(trace.markers[1], [0, 1]);
                assert_eq!(trace.resets[0].as_ref().unwrap().missing, gap);
                assert!(
                    cmp.rejection_counts(3 * SECOND)
                        .unwrap()
                        .contains(&format!("waveform matched, quiet {} of 240", gap - 74_527))
                );
                assert_eq!(cmp.rejection(3 * SECOND), Some(Rejection::Separation));
            }
        }
    }

    #[test]
    fn eight_hour_trace_preserves_interior_excursions_without_growing() {
        let mut comparison = Comparison::traced(28_800).unwrap();
        let trace = comparison.trace.as_ref().unwrap();
        let capacity = trace.pairs.capacity();
        assert_eq!(trace.missing.len(), 28_800);
        for i in 0..28_800 {
            let system = i * SECOND + SECOND / 2;
            comparison.accept(0, system);
            comparison.accept(1, system + if i == 14_400 { 480 } else { 0 });
        }
        assert_eq!(
            comparison.trace.as_ref().unwrap().pairs.capacity(),
            capacity
        );
        let report = comparison.report(28_800 * SECOND).unwrap();
        assert_eq!(report.lines().count(), 57_601);
        assert!(report.contains("min 0, max 480, change 0 frames"));
        assert!(report.contains("Pulse pair 14400: system 691224000, microphone 691224480"));
        assert!(report.ends_with("Pulse second 28799: system missing 0, microphone missing 0"));
    }

    #[test]
    fn interrupted_probe_keeps_only_measured_buckets_even_across_a_partial_second() {
        let mut cmp = Comparison::traced(3).unwrap();
        let trace = cmp.trace.as_mut().unwrap();
        trace.missing[0] = [0, 512];
        trace.missing[1] = [480, 23];
        trace.markers[0] = [1, 1];
        cmp.accept(0, 12000);
        cmp.accept(1, 12000);
        let mut out = Vec::new();
        for invalid in [0, SECOND + 1, 3 * SECOND, 4 * SECOND] {
            cmp.write_interrupted(invalid, &mut out).unwrap();
        }
        Comparison::default()
            .write_interrupted(SECOND, &mut out)
            .unwrap();
        assert!(out.is_empty());
        cmp.write_interrupted(SECOND, &mut out).unwrap();
        let complete = std::str::from_utf8(&out).unwrap();
        assert_eq!(complete.lines().count(), 2);
        assert!(complete.ends_with("microphone missing 512, markers 1\n"));
        out.clear();
        cmp.write_interrupted(SECOND + 480, &mut out).unwrap();
        let text = std::str::from_utf8(&out).unwrap();
        assert_eq!(text.lines().count(), 3);
        assert!(text.starts_with("Interrupted pulse probe: 48480 of 144000 frames at 48000 Hz\n"));
        assert!(text.ends_with(
            "second 1: system missing 480, markers 0, microphone missing 23, markers 0\n"
        ));
        assert!(!text.contains("Pulse pair") && !text.contains("Rejected pulse"));
        assert!(cmp.write_interrupted(SECOND, &mut [0; 1][..]).is_err());
    }

    #[test]
    fn one_marker_each_second_can_still_fail_the_interval_check() {
        for (delta, expected) in [(4800, true), (-4800, true), (4801, false), (-4801, false)] {
            let report = compare_with(Comparison::traced(4).unwrap(), [0, delta, 0, 0], None, 48);
            if expected {
                assert!(report.is_ok());
            } else {
                let error = report.unwrap_err().to_string();
                let interval = 48_000 + delta;
                assert!(error.contains(&format!(
                    "microphone interval {interval} frames outside 43200..=52800"
                )));
                assert!(!error.contains("mic minus system"));
            }
        }
    }

    #[test]
    fn first_rejection_survives_replacement_and_later_failures() {
        let mut cmp = Comparison::traced(3).unwrap();
        cmp.accept(1, 0);
        cmp.accept(1, 48000);
        cmp.accept(0, 0);
        cmp.accept(0, 99000);
        assert_eq!(cmp.rejection(3 * SECOND), Some(Rejection::Repeated(1)));
        let trace = cmp.rejection_counts(3 * SECOND).unwrap();
        assert!(trace.ends_with("Rejected pulse check: repeated microphone marker before pairing"));
        assert!(!trace.contains("Pulse pair"));
        let mut cmp = Comparison::default();
        cmp.accept(0, 0);
        cmp.accept(1, 12001);
        assert_eq!(cmp.rejection(SECOND), Some(Rejection::Separation));
    }

    #[test]
    fn final_checks_explain_edge_and_count_failures_without_changing_thresholds() {
        let train = |start: u64, pairs: u64| {
            let mut cmp = Comparison::traced(4).unwrap();
            for i in 0..pairs {
                for input in 0..2 {
                    cmp.accept(input, start + i * SECOND);
                }
            }
            cmp.rejection(4 * SECOND)
        };
        assert_eq!(train(0, 1), Some(Rejection::TooFew));
        assert_eq!(train(0, 2), Some(Rejection::Count));
        assert_eq!(train(0, 3), Some(Rejection::End));
        assert_eq!(train(SECOND + 961, 3), Some(Rejection::Start));
        for start in [SECOND - 960, SECOND + 960] {
            assert_eq!(train(start, 3), None);
        }
    }

    #[test]
    fn extra_onsets_do_not_grow_the_trace() {
        let mut comparison = Comparison::traced(3).unwrap();
        for at in 0..1000 {
            comparison.accept(0, at);
            comparison.accept(1, at);
        }
        assert!(comparison.report(3 * SECOND).is_err());
        assert_eq!(comparison.trace.unwrap().pairs.len(), 4);
    }

    #[test]
    fn aligned_frames_measure_signed_change_before_mixing() {
        let report = compare([-96, 240, -192, 48], None, 48).unwrap();
        assert_eq!(
            report,
            "Input pulses: 4 pairs at 48000 Hz, system 12123..156123, mic minus system first -96, last 48, min -192, max 240, change 144 frames"
        );
    }

    #[test]
    fn incomplete_pulse_or_quiet_guard_is_not_a_marker() {
        for block in [124, 125, 126] {
            assert!(compare([0; 4], Some((1, block)), 48).is_err());
        }
        assert!(compare([0; 4], Some((0, 150)), 48).is_ok());
        assert!(compare([0; 4], None, 96).is_err());
        assert!(compare([12001; 4], None, 48).is_err());
    }

    #[test]
    fn missing_both_repeated_and_unpaired_onsets_cannot_measure_drift() {
        for pairs in [&[][..], &[0, 1, 3], &[0, 1, 1, 2, 3], &[0, 1], &[2, 3]] {
            let mut cmp = Comparison::default();
            for sec in pairs {
                for index in 0..2 {
                    cmp.accept(index, sec * SECOND + 12000);
                }
            }
            assert!(cmp.report(4 * SECOND).is_err());
        }
        let mut cmp = Comparison::default();
        for sec in 0..=2 {
            cmp.accept(1, sec * SECOND + 12000);
            if sec < 2 {
                cmp.accept(0, sec * SECOND + 12000);
            }
        }
        assert!(cmp.report(3 * SECOND).is_err());
    }

    #[test]
    fn eight_hours_of_markers_keep_first_last_and_extremes() {
        let mut cmp = Comparison::default();
        for sec in 0..28_800 {
            let at = sec * SECOND + 12000;
            cmp.accept(0, at);
            cmp.accept(1, at + sec / 10);
        }
        let report = cmp.report(28800 * SECOND).unwrap();
        assert!(report.contains("28800 pairs"));
        assert!(report.ends_with("min 0, max 2879, change 2879 frames"));
    }
}
