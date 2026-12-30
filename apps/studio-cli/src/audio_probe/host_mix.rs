//! Mix the shared part of two host-timed streams, independent of callback order.
//! A new packet start on both tracks confirms the preceding interval.
use super::Levels;
use crate::PulseMode;
use std::{fmt, io};
use studio_core::audio::{ClockedInput, FRAMES, GapStats, MixBlock};
use studio_media::{SAMPLE_RATE, Stereo};

#[derive(Clone, Copy)]
pub enum Input {
    Playback,
    Microphone,
}

#[derive(Default)]
struct Track {
    first: Option<u64>,
    last: Option<u64>,
    expected: Option<u64>,
    timing: crate::InputTiming,
    rate: Option<f64>,
    resets: u64,
}

#[derive(Default)]
pub struct HostMix {
    inputs: [ClockedInput; 2],
    tracks: [Track; 2],
    levels: Levels,
    mixed: u64,
    energy: f64,
    failed: bool,
    pulses: Option<Box<super::pulses::Comparison>>,
}

#[derive(Debug)]
pub struct MixReport {
    pub mixed: u64,
    pub missing: [u64; 2],
    pub shared: u64,
    pub shared_totals: studio_core::audio::SharedLoss,
    pub shared_breakdown: [studio_core::audio::GapBreakdown; 2],
    pub longest_incomplete_gap: Option<std::ops::Range<u64>>,
    pub longest_shared_gap: Option<std::ops::Range<u64>>,
    pub gaps: [GapStats; 2],
    /// Adjacent host packet timestamps, before clock correction or mixing.
    pub timing: [crate::InputTiming; 2],
    pub late: [studio_core::audio::LateFrames; 2],
    pub peak_dropouts: [Option<crate::DropoutWindow>; 2],
    pub rate_ppm: [Option<f64>; 2],
    pub rates: [studio_core::audio::RateStats; 2],
    pub resets: [u64; 2],
    pub peak: f32,
    pub rms: f64,
    /// An ambiguous calibration does not invalidate measured mix coverage.
    pub pulses: Option<io::Result<String>>,
    pub rejected_pulses: Option<String>,
}

impl fmt::Display for MixReport {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        for (i, name) in ["playback", "microphone"].iter().enumerate() {
            let gaps = self.gaps[i];
            write!(
                f,
                "{name} mix: {} missing frames (expired {}, holes {}, underrun {}), longest {}, resyncs {}, latest rate ",
                self.missing[i],
                gaps.expired,
                gaps.holes,
                gaps.underrun,
                gaps.longest_frames,
                self.resets[i]
            )?;
            match self.rate_ppm[i] {
                Some(rate) => writeln!(f, "{rate:+.1} ppm.")?,
                None => writeln!(f, "unavailable.")?,
            }
            let timing = self.timing[i];
            writeln!(
                f,
                "{name} input timestamps: {} forward gaps, widest {} frames",
                timing.gaps, timing.widest_frames
            )?;
            writeln!(f, "{}", super::rate_summary(name, self.rates[i]))?;
            writeln!(f, "{}", super::late_summary(name, self.late[i]))?;
            writeln!(
                f,
                "{}",
                super::dropout_summary(name, self.peak_dropouts[i].as_ref())
            )?;
        }
        writeln!(
            f,
            "{}",
            super::mix_gap_summary(
                self.longest_incomplete_gap.clone(),
                self.longest_shared_gap.clone(),
                self.shared_breakdown,
                self.shared_totals
            )
        )?;
        write!(
            f,
            "Limited mix: {} stereo frames at {SAMPLE_RATE} Hz, {} missing on both inputs, peak {:.6}, RMS {:.6}.",
            self.mixed, self.shared, self.peak, self.rms
        )
    }
}

impl HostMix {
    pub(crate) fn with_control(control: &crate::Control) -> Self {
        control.reset_audio();
        Self {
            levels: Levels {
                control: control.clone(),
                ..Default::default()
            },
            ..Default::default()
        }
    }

    /// Accept normalized samples at a common 48 kHz host position. Bound a
    /// timestamp jump before it can drive an unbounded catch-up loop.
    pub fn push(&mut self, input: Input, first: u64, pcm: &[Stereo]) -> io::Result<()> {
        self.push_with_output(input, first, pcm, |_, _| Ok(()))
    }

    /// Deliver each complete, limited stereo block exactly once. The host
    /// position is the first sample, in the same 48 kHz units as the inputs.
    /// A failed consumer cannot safely replay a block already mixed.
    pub fn push_with_output(
        &mut self,
        input: Input,
        first: u64,
        pcm: &[Stereo],
        deliver: impl FnMut(u64, &MixBlock) -> io::Result<()>,
    ) -> io::Result<()> {
        self.push_with_mix(input, first, pcm, |_, _| Ok(()), deliver)
    }

    // Host playout needs the sum before limiting to measure only the
    // PCM retained after trimming. Public consumers always get limited PCM.
    pub(crate) fn push_with_mix(
        &mut self,
        input: Input,
        first: u64,
        pcm: &[Stereo],
        mut before_limit: impl FnMut(u64, &MixBlock) -> io::Result<()>,
        mut deliver: impl FnMut(u64, &MixBlock) -> io::Result<()>,
    ) -> io::Result<()> {
        if self.failed {
            return Err(io::Error::other("Host mix delivery already failed."));
        }
        let i = input as usize;
        let track = &mut self.tracks[i];
        if first > i64::MAX as u64 - u64::from(SAMPLE_RATE)
            || track
                .last
                .is_some_and(|last| first.saturating_sub(last) > 2 * u64::from(SAMPLE_RATE))
            || pcm
                .as_flattened()
                .iter()
                .any(|s| !s.is_finite() || s.abs() > 1.0)
        {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "Invalid audio input or host clock jump.",
            ));
        }
        let reading = self.inputs[i].push(first, pcm, false).ok_or_else(|| {
            io::Error::new(
                io::ErrorKind::InvalidData,
                "Invalid or stale host audio packet.",
            )
        })?;
        track.resets += u64::from(reading.reset && track.last.is_some());
        // The host mixer receives normalized PCM in batches. Count gaps
        // in host sample positions, independently of batch delivery time.
        if let Some(expected) = track.expected {
            let gap = first.saturating_sub(expected);
            if gap > studio_core::audio::TIMESTAMP_TOLERANCE {
                track.timing.gaps += 1;
                track.timing.widest_frames = track.timing.widest_frames.max(gap);
            }
        }
        track.expected = Some(first + pcm.len() as u64);
        track.first.get_or_insert(first);
        track.last = Some(first);
        track.rate = reading.rate_ppm;

        let [Some(a), Some(b)] = self.tracks.each_ref().map(|t| t.first.zip(t.last)) else {
            return Ok(());
        };
        let origin = a.0.max(b.0);
        let end = a.1.min(b.1);
        while origin + self.mixed + FRAMES as u64 <= end {
            let position = origin + self.mixed;
            self.failed = true;
            // Both tracks use the later first host timestamp as their origin.
            // Calibration positions are relative to that shared interval.
            let mut block = if let Some(pulses) = &mut self.pulses {
                pulses.check_block(self.mixed)?;
                self.levels
                    .sum_observed(&mut self.inputs, position, |i, pcm, coverage| {
                        pulses.observe(i, self.mixed, pcm, coverage);
                    })?
            } else {
                self.levels.sum(&mut self.inputs, position)?
            };
            before_limit(position, &block)?;
            studio_core::audio::limit(&mut block);
            deliver(position, &block)?;
            self.failed = false;
            for &sample in block.as_flattened() {
                self.energy += f64::from(sample).powi(2);
            }
            self.mixed += FRAMES as u64;
        }
        Ok(())
    }

    fn publish_diagnostics(&self) -> [crate::InputTiming; 2] {
        let timing = self.tracks.each_ref().map(|track| track.timing);
        self.levels
            .control
            .finish_audio(&self.inputs, Some(timing), self.levels.activity, self.levels.intervals, &self.levels.shared);
        timing
    }

    pub(crate) fn interrupted(&self) {
        if self.levels.control.frames() > 0 {
            self.publish_diagnostics();
        }
    }

    fn for_probe(seconds: u32, mode: PulseMode) -> io::Result<Self> {
        if mode != PulseMode::Off && !(3..=28_800).contains(&seconds) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "pulse comparison requires 3 through 28800 seconds",
            ));
        }
        Ok(Self {
            pulses: match mode {
                PulseMode::Off => None,
                PulseMode::Compare => Some(Box::default()),
                // The last host callbacks can straddle the requested end.
                PulseMode::Trace => Some(Box::new(super::pulses::Comparison::with_trace_capacity(
                    seconds + 1,
                ))),
            },
            ..Self::default()
        })
    }

    fn finish_probe<T>(self, capture: Option<T>) -> io::Result<Option<(T, MixReport)>> {
        capture
            .map(|report| Ok((report, self.finish()?)))
            .transpose()
    }

    pub fn finish(mut self) -> io::Result<MixReport> {
        if self.failed {
            self.interrupted();
            return Err(io::Error::other("Incomplete host mix delivery."));
        }
        if self.levels.received.contains(&0) {
            self.interrupted();
            return Err(io::Error::other(
                "No usable samples from both sources in complete mix blocks.",
            ));
        }
        let mut rejected_pulses = None;
        let pulses = self.pulses.as_mut().map(|comparison| {
            comparison.trim_host_trace(self.mixed);
            let report = comparison.report(self.mixed);
            if report.is_err() {
                rejected_pulses = comparison.rejection_counts();
            }
            report
        });
        Ok(MixReport {
            timing: self.publish_diagnostics(),
            mixed: self.mixed,
            missing: self.levels.received.map(|received| self.mixed - received),
            shared: self.levels.control.both_missing_frames(),
            peak_dropouts: self.levels.control.peak_audio_dropouts(),
            shared_breakdown: self.levels.shared.longest_breakdown(),
            shared_totals: self.levels.shared.totals(),
            longest_incomplete_gap: self.levels.control.longest_incomplete_gap(),
            longest_shared_gap: self.levels.control.longest_shared_gap(),
            gaps: self.inputs.each_ref().map(|input| input.gaps()),
            late: self.inputs.each_ref().map(|input| input.late_frames()),
            rates: self.inputs.each_ref().map(|input| input.rate_stats()),
            rate_ppm: self.tracks.each_ref().map(|track| track.rate),
            resets: self.tracks.each_ref().map(|track| track.resets),
            peak: self.levels.master,
            rms: (self.energy / (2 * self.mixed) as f64).sqrt(),
            pulses,
            rejected_pulses,
        })
    }
}

/// Run the diagnostic only after both inputs have been requested. Cancellation
/// and device errors must never produce partial mix statistics.
#[cfg(all(target_os = "macos", feature = "macos-capture"))]
pub fn probe(
    seconds: u32,
    cursor: bool,
) -> io::Result<Option<(studio_platform::macos::DualReport, MixReport)>> {
    probe_with_options(seconds, cursor, false)
}

/// Calibrate only during an explicitly requested dual-input diagnostic.
#[cfg(all(target_os = "macos", feature = "macos-capture"))]
pub fn probe_with_options(
    seconds: u32,
    cursor: bool,
    compare_pulses: bool,
) -> io::Result<Option<(studio_platform::macos::DualReport, MixReport)>> {
    let mode = if compare_pulses {
        PulseMode::Compare
    } else {
        PulseMode::Off
    };
    probe_with_pulses(seconds, cursor, mode)
}

#[cfg(all(target_os = "macos", feature = "macos-capture"))]
pub fn probe_with_pulses(
    seconds: u32,
    cursor: bool,
    mode: PulseMode,
) -> io::Result<Option<(studio_platform::macos::DualReport, MixReport)>> {
    use studio_platform::macos::{InputKind, probe_dual_audio_with_pcm};
    let mut mix = HostMix::for_probe(seconds, mode)?;
    let report = probe_dual_audio_with_pcm(seconds, cursor, |kind, first, pcm| {
        let input = match kind {
            InputKind::Playback => Input::Playback,
            InputKind::Microphone => Input::Microphone,
        };
        mix.push(input, first, pcm)
    })?;
    mix.finish_probe(report)
}

#[cfg(test)]
mod tests {
    use super::{Input::*, *};

    #[test]
    fn aligned_blocks_are_delivered_in_absolute_order_even_in_bursts() {
        let mut mix = HostMix::default();
        let mut blocks = vec![];
        let mut collect = |time: u64, block: &MixBlock| {
            blocks.push(time);
            assert!(block.iter().all(|pair| *pair == [1.0, 0.0]));
            Ok(())
        };
        for n in 0..=4 {
            mix.push_with_output(
                Playback,
                900_000 + 480 * n,
                &[[0.75, -0.5]; 480],
                &mut collect,
            )
            .unwrap();
        }
        for n in 0..=1 {
            mix.push_with_output(
                Microphone,
                900_120 + 1440 * n,
                &[[0.5; 2]; 1440],
                &mut collect,
            )
            .unwrap();
        }
        assert_eq!(blocks, [900_120, 900_600, 901_080]);
        assert_eq!(mix.finish().unwrap().mixed, 1440);
    }

    #[test]
    fn failed_delivery_keeps_loss_only_for_a_started_recording() {
        for submitted in [0, 1] {
            let control = crate::Control::default();
            let mut mix = HostMix::with_control(&control);
            for i in 0..=5 {
                for input in [Playback, Microphone] {
                    if i != 4 || matches!(input, Playback) {
                        mix.push(input, i * 480, &[[0.25; 2]; 480]).unwrap();
                    }
                }
                if i == 4 {
                    control.submitted(submitted);
                }
            }
            mix.push(Playback, 2880, &[[0.25; 2]; 480]).unwrap();
            mix.push_with_output(Microphone, 2880, &[[0.25; 2]; 480], |_, _| {
                Err(io::Error::other("sink failed"))
            })
            .unwrap_err();
            assert!(control.input_diagnostics().is_none());
            assert!(mix.finish().is_err());
            if submitted == 0 {
                assert!(control.input_diagnostics().is_none());
                assert!(control.interrupted_mix().is_none());
            } else {
                let inputs = control.input_diagnostics().unwrap();
                assert_eq!(inputs[0].timing, Some(crate::InputTiming::default()));
                assert_eq!(inputs[1].timing.unwrap().widest_frames, 480);
                let message = control.interrupted_mix().unwrap();
                assert!(message.contains("Microphone loss in frames: expired 0, holes 480, underrun 0 (0 arrived late)"), "{message}");
                assert!(!message.contains("System loss"));
                assert!(control.next_attempt().input_diagnostics().is_none());
            }
        }
    }

    #[test]
    fn delivery_failure_ends_the_mix_without_replaying_a_block() {
        let mut mix = HostMix::default();
        for input in [Playback, Microphone] {
            mix.push(input, 0, &[[0.25; 2]; 480]).unwrap();
        }
        mix.push(Playback, 480, &[[0.25; 2]; 480]).unwrap();
        let err = mix
            .push_with_output(Microphone, 480, &[[0.25; 2]; 480], |_, _| {
                Err(io::Error::other("sink failed"))
            })
            .unwrap_err();
        assert_eq!(err.to_string(), "sink failed");
        assert!(mix.push(Playback, 960, &[[0.25; 2]; 480]).is_err());
        assert!(mix.finish().is_err());
    }

    #[test]
    fn trim_preroll_and_partial_tail_and_measure_after_limiting() {
        for order in [[Playback, Microphone], [Microphone, Playback]] {
            let mut mix = HostMix::default();
            for n in 0..=2 {
                for input in order {
                    let (offset, value) = match input {
                        Playback => (0, [0.75, -0.5]),
                        Microphone => (120, [0.5; 2]),
                    };
                    mix.push(input, 900_000 + n * 480 + offset, &[value; 480])
                        .unwrap();
                }
            }
            let report = mix.finish().unwrap();
            assert_eq!(
                (report.mixed, report.missing, report.shared),
                (480, [0; 2], 0)
            );
            assert_eq!(report.peak, 1.0);
            assert_eq!(report.rms, 0.5_f64.sqrt());
            assert!(report.to_string().contains("latest rate unavailable"));
        }
    }

    #[test]
    fn peak_loss_uses_mixed_positions_and_survives_recovery() {
        let mut mix = HostMix::default();
        for i in 0..=110 {
            let first = 900_000 + i * 480;
            mix.push(Playback, first, &[[0.0; 2]; 480]).unwrap();
            if !matches!(i, 2 | 4) {
                mix.push(Microphone, first, &[[0.0; 2]; 480]).unwrap();
            }
        }
        let report = mix.finish().unwrap().to_string();
        assert!(report.contains("playback peak repeated loss: none"));
        assert!(
            report.contains(
                "microphone peak repeated loss: 960 missing frames across 2 gaps in 0..2400"
            ),
            "{report}"
        );
    }

    #[test]
    fn host_gaps_use_previous_size_and_can_precede_the_common_mix() {
        let control = crate::Control::default();
        let mut mix = HostMix::with_control(&control);
        // A 96-frame tolerance, two forward gaps, then an overlap.
        for (start, length) in [(0, 240), (336, 960), (1393, 480), (2065, 960), (2900, 480)] {
            mix.push(Playback, start, &vec![[0.25; 2]; length]).unwrap();
        }
        for start in [3380, 3860, 4340] {
            for input in [Playback, Microphone] {
                mix.push(input, start, &[[0.25; 2]; 480]).unwrap();
            }
        }
        let report = mix.finish().unwrap();
        assert_eq!(report.missing, [0, 0]);
        let expected = crate::InputTiming {
            gaps: 2,
            widest_frames: 192,
            ..Default::default()
        };
        assert_eq!(report.timing, [expected, crate::InputTiming::default()]);
        let snapshot = control.input_diagnostics().unwrap();
        assert_eq!(snapshot.map(|row| row.timing), report.timing.map(Some));
        assert!(
            report
                .to_string()
                .contains("playback input timestamps: 2 forward gaps, widest 192 frames")
        );
        assert!(
            report
                .to_string()
                .contains("microphone input timestamps: 0 forward gaps, widest 0 frames")
        );
        let _next = HostMix::with_control(&control);
        assert!(control.input_diagnostics().is_none());
    }

    #[test]
    fn overlapping_restart_cannot_cover_a_subsequent_host_gap_with_old_pcm() {
        let control = crate::Control::default();
        let mut mix = HostMix::with_control(&control);
        mix.push(Playback, 0, &[[0.5; 2]; FRAMES]).unwrap();
        mix.push(Playback, 120, &[[-0.25; 2]; 120]).unwrap();
        mix.push(Playback, 480, &[[0.; 2]; FRAMES]).unwrap();
        mix.push(Microphone, 0, &[[0.125; 2]; FRAMES]).unwrap();
        mix.push_with_output(Microphone, 480, &[[0.; 2]; FRAMES], |first, block| {
            assert_eq!(first, 0);
            assert_eq!(block[..120], [[0.625; 2]; 120]);
            assert_eq!(block[120..240], [[-0.125; 2]; 120]);
            assert_eq!(block[240..], [[0.125; 2]; 240]);
            Ok(())
        })
        .unwrap();
        let report = mix.finish().unwrap();
        assert_eq!(report.mixed, 480);
        assert_eq!(report.shared, 0);
        assert_eq!(report.missing, [240, 0]);
        assert_eq!(report.gaps[0].holes, 240);
        assert_eq!(report.longest_incomplete_gap, Some(240..480));
        let snapshot = control.input_diagnostics().unwrap();
        assert_eq!(snapshot[0].gaps.holes, report.gaps[0].holes);
        assert_eq!(snapshot[1].gaps, Default::default());
    }

    #[test]
    fn count_common_holes_separately_from_delivered_silence() {
        let control = crate::Control::default();
        let mut mix = HostMix::with_control(&control);
        for i in 0..=6 {
            for source in [Playback, Microphone] {
                if i == 2 || (i == 3 && matches!(source, Microphone)) {
                    continue;
                }
                mix.push(source, i * 480, &[[0.0; 2]; 480]).unwrap();
            }
        }
        let report = mix.finish().unwrap();
        assert_eq!(report.mixed, 2880);
        let snapshot = control.input_diagnostics().unwrap();
        assert_eq!(snapshot[1].gaps.holes, 960);
        assert_eq!(snapshot[0].timing.unwrap().widest_frames, 480);
        assert_eq!(snapshot[1].timing.unwrap().widest_frames, 960);
        assert_eq!(snapshot[0].clock, report.rates[0]);
        assert_eq!(report.missing, [480, 960]);
        assert_eq!(report.shared, 480);
        assert_eq!(report.shared_totals.holes.holes, 480);
        let text = report.to_string();
        assert_eq!(text.matches("Shared loss totals").count(), 3);
        assert!(text.contains(
            "Shared loss totals (system holes): microphone expired 0, holes 480, underrun 0"
        ));
        for name in ["system", "microphone"] {
            assert!(report.to_string().contains(&format!(
                "Shared gap {name}: expired 0, holes 480, underrun 0"
            )));
        }
        assert_eq!(report.longest_incomplete_gap, Some(960..1920));
        assert!(
            text.contains(
                "Longest gap on one or both inputs: 960 stereo frames from 960 at 48000 Hz"
            )
        );
        assert_eq!(report.longest_shared_gap, Some(960..1440));
        assert!(
            report
                .to_string()
                .contains("Longest shared gap: 480 stereo frames from 960 at 48000 Hz")
        );
        assert!(report.to_string().contains("microphone clock: unavailable"));
        assert!(report.to_string().contains(
            "playback clock coverage: 2880 accepted frames, 0 measured, 960 interrupted, 1920 pending"
        ));
        assert!(report.to_string().contains(
            "microphone clock coverage: 2400 accepted frames, 0 measured, 960 interrupted, 1440 pending"
        ));
        assert_eq!(report.resets, [1, 1]);
        assert_eq!(report.gaps[1].holes, 960);
        assert!(
            report
                .to_string()
                .contains("microphone late after underrun: 0 frames")
        );
        assert_eq!(report.peak, 0.0);
        assert!(report.to_string().contains("480 missing on both inputs"));
    }

    #[test]
    fn independent_input_rate_estimates_and_bounded_history() {
        let mut mix = HostMix::default();
        for n in 0..=300 {
            let first = n * 480;
            mix.push(Playback, first, &[[0.2; 2]; 480]).unwrap();
            mix.push(Microphone, first + n / 10, &[[0.1; 2]; 480])
                .unwrap();
        }
        let report = mix.finish().unwrap();
        assert_eq!(report.rate_ppm[0], Some(0.0));
        let text = report.to_string();
        assert!(text.contains(
            "playback clock: 3 windows, 144000 input frames over 144000 ticks, mean +0.00 ppm"
        ));
        assert!(text.contains("microphone clock: 3 windows, 144000 input frames over 144030 ticks, mean -208.29 ppm, min -208.29 ppm, max -208.29 ppm, outside correction limit 0"));
        for name in ["playback", "microphone"] {
            assert!(text.contains(&format!(
                "{name} clock coverage: 144480 accepted frames, 144000 measured, 0 interrupted, 480 pending"
            )));
        }
        assert!((-209.0..-207.0).contains(&report.rate_ppm[1].unwrap()));
        assert_eq!(report.resets, [0, 0]);
        assert_eq!(report.missing, [0, 0]);
    }

    #[test]
    fn delayed_second_track_expires_only_the_overwritten_history() {
        let mut mix = HostMix::default();
        for i in 0..=25 {
            mix.push(Playback, i * 480, &[[0.25; 2]; 480]).unwrap();
        }
        for i in 0..=25 {
            mix.push(Microphone, i * 480, &[[0.0; 2]; 480]).unwrap();
        }
        let report = mix.finish().unwrap();
        assert_eq!(report.gaps[0].expired, 6 * 480);
        assert_eq!(report.missing, [6 * 480, 0]);
        assert_eq!(report.shared, 0);
        assert_eq!(report.shared_totals, Default::default());
        assert!(!report.to_string().contains("Shared loss totals"));
        assert!(!report.to_string().contains("Shared gap "));
        assert!(report.to_string().contains("Longest shared gap: none"));
    }

    #[test]
    fn no_complete_common_block_cannot_produce_a_mix_report() {
        let mut mix = HostMix::default();
        for input in [Playback, Microphone] {
            mix.push(input, 0, &[[0.25; 2]; 479]).unwrap();
            mix.push(input, 479, &[[0.25; 2]; 479]).unwrap();
        }
        assert!(mix.finish().is_err());
    }

    #[test]
    fn reject_unusable_packets_or_unbounded_advances_before_mixing() {
        let mut mix = HostMix::default();
        mix.push(Playback, 100, &[[0.0; 2]; 480]).unwrap();
        for first in [99, 100, 100_000, u64::MAX] {
            assert!(mix.push(Playback, first, &[[0.1; 2]]).is_err());
        }
        assert!(mix.push(Microphone, 0, &[[f32::NAN; 2]]).is_err());
        assert!(mix.push(Microphone, 0, &[]).is_err());
        assert!(mix.finish().is_err());
    }
}

#[cfg(test)]
mod drift;

#[cfg(test)]
mod pulse_tests {
    use super::*;

    // Start playback half a block before the microphone. With 247 callbacks
    // per track the final shared block ends at 2.45 s, not the requested 3 s.
    fn trial(enabled: PulseMode, gap: bool) -> MixReport {
        const ORIGIN: u64 = 9_000_000_000;
        let mut mix = HostMix::for_probe(3, enabled).unwrap();
        mix.levels.control.set_volume([0, 0]);
        for n in 0..=246 {
            for (i, source) in [Input::Microphone, Input::Playback].into_iter().enumerate() {
                if gap && n == 120 && i == 0 {
                    continue;
                }
                let first = ORIGIN + n * 480 - i as u64 * 240;
                let mut pcm = [[0.0; 2]; FRAMES];
                for (j, frame) in pcm.iter_mut().enumerate() {
                    let stamp = first + j as u64;
                    if stamp < ORIGIN {
                        continue;
                    }
                    let rel = stamp - ORIGIN;
                    let delta = if i == 0 {
                        [-96, 120, 48][(rel / 48000) as usize]
                    } else {
                        0
                    };
                    let offset = (rel % 48000) as i64 - 9723 - delta;
                    if (0..480).contains(&offset) {
                        let s = if offset % 48 < 24 { 0.5 } else { -0.5 };
                        *frame = [s, -s];
                    }
                }
                mix.push(source, first, &pcm).unwrap();
            }
        }
        mix.finish_probe(Some(())).unwrap().unwrap().1
    }

    #[test]
    fn shared_interval_preserves_pulse_offsets_before_mute() {
        let normal = trial(PulseMode::Off, false);
        assert!(normal.pulses.is_none());
        let calibrated = trial(PulseMode::Compare, false);
        assert_eq!(calibrated.mixed, 117600);
        assert_eq!(calibrated.missing, [0, 0]);
        assert_eq!(calibrated.peak, 0.0);
        assert_eq!(calibrated.to_string(), normal.to_string());
        assert_eq!(
            calibrated.pulses.unwrap().unwrap(),
            "Input pulses: 3 pairs at 48000 Hz, system 9723..105723, mic minus system first -96, last 48, min -96, max 120, change 144 frames"
        );
    }

    #[test]
    fn missing_marker_fails_comparison_but_preserves_coverage() {
        let report = trial(PulseMode::Compare, true);
        assert_eq!(report.missing, [0, 480]);
        assert_eq!(
            report.pulses.unwrap().unwrap_err().kind(),
            io::ErrorKind::InvalidData
        );
    }

    #[test]
    fn trace_ends_with_the_partial_common_second_even_when_markers_are_rejected() {
        let report = trial(PulseMode::Trace, false);
        assert_eq!(report.mixed, 117_600);
        assert!(report.rejected_pulses.is_none());
        let trace = report.pulses.unwrap().unwrap();
        assert_eq!(trace.lines().count(), 7);
        assert!(trace.contains("Pulse pair 2: system 105723, microphone 105771"));
        assert!(trace.ends_with("Pulse second 2: system missing 0, microphone missing 0, both missing 0"));

        let rejected = trial(PulseMode::Trace, true);
        assert!(rejected.pulses.unwrap().is_err());
        let counts = rejected.rejected_pulses.unwrap();
        let mut rows = counts.lines();
        for second in 0..3 {
            assert!(
                rows.next()
                    .unwrap()
                    .starts_with(&format!("Rejected pulse second {second}: "))
            );
        }
        for input in ["system", "microphone"] {
            for kind in ["reset", "guard"] {
                assert!(
                    rows.next()
                        .unwrap()
                        .starts_with(&format!("Rejected pulse {kind} {input}: "))
                );
            }
        }
        assert!(rows.next().is_none());
        assert!(
            counts.contains(
                "second 1: system missing 0, markers 1, microphone missing 480, markers 0"
            )
        );
        assert!(!counts.contains("Pulse pair"));
    }

    #[test]
    fn trace_is_bounded_even_if_both_host_clocks_advance_beyond_the_request() {
        let mut mix = HostMix::for_probe(3, PulseMode::Trace).unwrap();
        let packet = [[0.1; 2]; FRAMES];
        for n in 0..=400 {
            for input in [Input::Playback, Input::Microphone] {
                mix.push(input, n * FRAMES as u64, &packet).unwrap();
            }
        }
        mix.push(Input::Playback, 401 * FRAMES as u64, &packet)
            .unwrap();
        let error = mix
            .push(Input::Microphone, 401 * FRAMES as u64, &packet)
            .unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::InvalidData);
        assert!(mix.finish_probe(Some(())).is_err());
        let cancelled = HostMix::for_probe(28_800, PulseMode::Trace).unwrap();
        assert!(cancelled.finish_probe::<()>(None).unwrap().is_none());
    }

    #[test]
    fn cancellation_and_failed_delivery_cannot_produce_a_report() {
        for seconds in [0, 2, 28801] {
            assert!(HostMix::for_probe(seconds, PulseMode::Compare).is_err());
        }
        let mix = HostMix::for_probe(28800, PulseMode::Compare).unwrap();
        assert!(mix.finish_probe::<()>(None).unwrap().is_none());
        let mut mix = HostMix::for_probe(3, PulseMode::Compare).unwrap();
        for source in [Input::Playback, Input::Microphone] {
            mix.push(source, 0, &[[0.1; 2]; 480]).unwrap();
        }
        mix.push(Input::Playback, 480, &[[0.1; 2]; 480]).unwrap();
        assert!(
            mix.push_with_output(Input::Microphone, 480, &[[0.1; 2]; 480], |_, _| Err(
                io::Error::other("consumer stopped")
            ))
            .is_err()
        );
        assert!(mix.finish_probe(Some(())).is_err());
    }
}
