//! Measure a shared calibration signal after clock correction, before gain.
//! Retain only counters and relative 48 kHz sample positions, never audio.
use std::io;
use studio_core::audio::{BlockCoverage, FRAMES, MixBlock};
use studio_media::SAMPLE_RATE;

const SECOND: u64 = SAMPLE_RATE as u64;
const GUARD: u64 = SECOND / 200; // 5 ms of valid quiet on each side.
const THRESHOLD: f32 = 0.1;

#[derive(Default)]
struct Detector {
    quiet: u64,
    burst: Option<Burst>,
    last_missing: Option<u64>,
    short_guard: Option<(u64, u64)>,
    first_reset: Option<(u64, u64, u64, bool)>,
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
    fn matches_waveform(&self) -> bool {
        let b = self;
        !b.irregular
            && (432..=528).contains(&(b.last - b.start + 1))
            && (18..=20).contains(&b.changes)
            && b.active >= 240
    }
}

impl Detector {
    fn sample(&mut self, at: u64, frame: [f32; 2]) -> Option<u64> {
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
            // Ten cycles of a 1 kHz bipolar signal. Allow small rounding
            // differences when a crossing straddles resampled packets.
            return b.matches_waveform().then_some(b.start);
        }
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
            self.short_guard.get_or_insert((missing, at));
        }
        self.quiet = 0;
        None
    }
}

#[derive(Default)]
pub(super) struct Comparison {
    detectors: [Detector; 2],
    pending: [Option<u64>; 2],
    invalid: bool,
    pairs: u64,
    first: [u64; 2],
    last: [u64; 2],
    minimum: i64,
    maximum: i64,
    trace: Option<Trace>,
}

// Only explicit dual-input traces opt in. Each second can contain at
// most 48,000 missing frames per input, and fewer marker onsets.
// Reserve all three arrays before polling, including one extra edge pair.
struct Trace {
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    mix_age: mix_age::Clock,
    pairs: Vec<[u64; 2]>,
    missing: Vec<[u16; 3]>,
    markers: Vec<[u16; 2]>,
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
        for (i, [system, mic, both]) in self.missing.iter().enumerate() {
            write!(
                output,
                "\nPulse second {i}: system missing {system}, microphone missing {mic}, both missing {both}"
            )
            .unwrap();
        }
    }
}

fn offset([system, mic]: [u64; 2]) -> i64 {
    mic as i64 - system as i64
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
mod mix_age;

impl Comparison {
    #[cfg(any(test, windows, all(target_os = "linux", feature = "linux-pipewire")))]
    pub(super) fn is_traced(&self) -> bool {
        self.trace.is_some()
    }

    /// On input loss, include the measured part of the last second without
    /// counting unobserved time as silence or validating a shortened train.
    /// Return true only when a prefix was written so callers can append
    /// the matching device counts without emitting an orphaned report.
    #[cfg(any(test, windows, all(target_os = "linux", feature = "linux-pipewire")))]
    pub(super) fn write_interrupted(
        &self,
        frames: u64,
        [system_tail, mic_tail]: [u64; 2],
        mut out: impl io::Write,
    ) -> io::Result<bool> {
        let Some(trace) = &self.trace else {
            return Ok(false);
        };
        let requested = trace.missing.len() as u64 * SECOND;
        if frames == 0 || frames >= requested || !frames.is_multiple_of(FRAMES as u64) {
            return Ok(false);
        }
        writeln!(
            out,
            "Interrupted pulse probe: {frames} of {requested} frames at {SECOND} Hz"
        )?;
        for i in 0..frames.div_ceil(SECOND) as usize {
            let [left, right, both] = trace.missing[i];
            let [system, mic] = trace.markers[i];
            writeln!(
                out,
                "Interrupted pulse second {i}: system missing {left}, markers {system}, microphone missing {right}, markers {mic}, both missing {both}"
            )?;
        }
        // Both runs end on the last mixed frame. Any shared suffix is
        // their intersection, independent of when either device timed out.
        writeln!(
            out,
            "Interrupted pulse ending: system missing {system_tail}, microphone missing {mic_tail} frames"
        )?;
        Ok(true)
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub(super) fn interruptions(&self, index: usize) -> [Option<u64>; 2] {
        let detector = &self.detectors[index];
        [
            detector.first_reset.map(|r| r.2),
            detector.short_guard.map(|(missing, _)| missing),
        ]
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub(super) fn begin_mix(&mut self, first: u64, offset: u64) {
        if let Some(trace) = &mut self.trace {
            let now = studio_platform::linux::audio::GraphTime::monotonic_ns();
            trace.mix_age.begin(offset, first, now);
        }
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub(super) fn write_mix_age(&self, out: impl io::Write) -> io::Result<()> {
        if let Some(trace) = &self.trace {
            trace.mix_age.write(out)?;
        }
        Ok(())
    }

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
                #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
                mix_age: mix_age::Clock::new(seconds),
                pairs: Vec::with_capacity(seconds as usize + 1),
                missing: vec![[0; 3]; seconds as usize],
                markers: vec![[0; 2]; seconds as usize],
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
        }
    }

    pub(super) fn add_shared(&mut self, start: u64, shared: u64) {
        if let Some(trace) = &mut self.trace {
            trace.missing[(start/SECOND) as usize][2] += shared as u16;
        }
    }

    pub(super) fn observe(
        &mut self,
        index: usize,
        start: u64,
        block: &MixBlock,
        coverage: &BlockCoverage,
    ) {
        if let Some(trace) = &mut self.trace {
            // All observations are aligned 10 ms blocks starting at mix offset zero.
            trace.missing[(start / SECOND) as usize][index] +=
                (FRAMES - coverage.received()) as u16;
        }
        let mut gaps = coverage.missing_offsets().peekable();
        for (i, &sample) in block.iter().enumerate() {
            if gaps.next_if_eq(&i).is_some() {
                // Missing PCM cannot serve as the quiet guard or split a burst.
                let d = &mut self.detectors[index];
                let missing = start + i as u64;
                if let Some(b) = d.burst.take() {
                    d.first_reset
                        .get_or_insert((b.start, b.last, missing, b.matches_waveform()));
                }
                d.quiet = 0;
                d.last_missing = Some(missing);
            } else if let Some(onset) = self.detectors[index].sample(start + i as u64, sample) {
                if let Some(trace) = &mut self.trace {
                    // A marker crossing a second belongs to its onset, not the end of its guard.
                    trace.markers[(onset / SECOND) as usize][index] += 1;
                }
                self.accept(index, onset);
            }
        }
    }

    fn accept(&mut self, index: usize, onset: u64) {
        self.invalid |= self.pending[index].replace(onset).is_some();
        let [Some(system), Some(mic)] = self.pending else {
            return;
        };
        self.pending = [None; 2];
        let pair = [system, mic];
        self.invalid |= system.abs_diff(mic) > SECOND / 4;
        let delta = offset(pair);
        if self.pairs == 0 {
            self.first = pair;
            self.minimum = delta;
            self.maximum = delta;
        } else {
            for (now, prev) in pair.into_iter().zip(self.last) {
                self.invalid |= now.saturating_sub(prev).abs_diff(SECOND) > SECOND / 10;
            }
            self.minimum = self.minimum.min(delta);
            self.maximum = self.maximum.max(delta);
        }
        if let Some(trace) = &mut self.trace {
            if trace.pairs.len() <= trace.missing.len() {
                #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
                trace.mix_age.accept(pair);
                trace.pairs.push(pair);
            } else {
                self.invalid = true;
            }
        }
        self.last = pair;
        self.pairs += 1;
    }

    /// After a rejected train, report only independent detector counts and losses.
    pub(super) fn rejection_counts(&self) -> Option<String> {
        let trace = self.trace.as_ref()?;
        let mut lines = Vec::with_capacity(trace.missing.len());
        for (i, ([left, right, both], [system, mic])) in
            trace.missing.iter().zip(&trace.markers).enumerate()
        {
            lines.push(format!("Rejected pulse second {i}: system missing {left}, markers {system}, microphone missing {right}, markers {mic}, both missing {both}"));
        }
        for (name, d) in ["system", "microphone"].into_iter().zip(&self.detectors) {
            lines.push(match d.first_reset {
                Some((start,last,missing,matched)) => format!("Rejected pulse reset {name}: candidate {start}, last active {last}, first missing {missing}, waveform {}, quiet {} of 240",
                    if matched {"matched"} else {"unmatched"},missing-last-1),
                None => format!("Rejected pulse reset {name}: none")
            });
            lines.push(match d.short_guard {
                Some((missing, active)) => format!(
                    "Rejected pulse guard {name}: last missing {missing}, first active {active}"
                ),
                None => format!("Rejected pulse guard {name}: none"),
            });
        }
        Some(lines.join("\n"))
    }

    pub(super) fn report(&self, frames: u64) -> io::Result<String> {
        // Do not estimate drift across absent, extra or cycle-shifted markers.
        let edge = SECOND + 2 * FRAMES as u64;
        if self.invalid
            || self.pairs < 2
            || self.pairs.abs_diff(frames / SECOND) > 1
            || self.pending != [None; 2]
            || self.first.iter().any(|&t| t > edge)
            || self.last.iter().any(|&t| frames.saturating_sub(t) > edge)
        {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "Incomplete or ambiguous pulse train. Supply one shared 10 ms, 1 kHz pulse per second on both inputs.",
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
    use studio_core::audio::ClockedInput;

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
        assert!(report.ends_with("Pulse second 3: system missing 0, microphone missing 0, both missing 0"));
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
        let counts = cmp.rejection_counts().unwrap();
        assert_eq!(counts.lines().count(), 7);
        assert!(counts.starts_with("Rejected pulse second 0: system missing 0, markers 1, microphone missing 48000, markers 0"));
        assert!(counts.contains("second 1: system missing 0, markers 0"));
        assert!(!counts.contains("Pulse pair"));
        assert!(Comparison::default().rejection_counts().is_none());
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
        assert!(report.ends_with("Pulse second 28799: system missing 0, microphone missing 0, both missing 0"));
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
