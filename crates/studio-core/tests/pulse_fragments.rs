mod pulses {
    //! Measure a shared calibration signal after clock correction, before gain.
    //! Retain counters, relative 48 kHz positions and mix timing, never audio.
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

    // A pairing failure can surface on the channel that kept working. Track
    // candidate outcomes independently even when no trace was requested.
    #[derive(Default)]
    struct MarkerCounts {
        valid: u64,
        interrupted: u64,
        invalid: u64,
    }

    impl std::fmt::Display for MarkerCounts {
        fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
            write!(
                f,
                "{} valid, {} interrupted by missing samples, {} invalid",
                self.valid, self.interrupted, self.invalid
            )
        }
    }

    #[derive(Default)]
    struct Detector {
        counts: MarkerCounts,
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
            if self.burst.take().is_some() {
                self.counts.interrupted += 1;
            }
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
                if b.matches_waveform() {
                    self.counts.valid += 1;
                    return Some(b.start);
                }
                activity.invalid += 1;
                self.counts.invalid += 1;
                return None;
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
    // Reserve all arrays before polling, including one extra edge pair.
    struct Trace {
        // Record only the first gap that discards an in-progress candidate on
        // each input. An incomplete candidate is never counted as a marker.
        resets: [Option<CandidateReset>; 2],
        pairs: Vec<[u64; 2]>,
        // System, microphone and their exact intersection, before gain.
        missing: Vec<[u16; 3]>,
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

    impl Comparison {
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
                    missing: vec![[0; 3]; seconds as usize],
                    markers: vec![[0; 2]; seconds as usize],
                    activity: vec![[Activity::default(); 2]; seconds as usize],
                }),
                ..Self::default()
            }
        }

        pub(super) fn observe(
            &mut self,
            index: usize,
            start: u64,
            block: &MixBlock,
            coverage: &BlockCoverage,
            shared: usize,
        ) {
            let second = (start / SECOND) as usize;
            let mut activity = Activity::default();
            if let Some(trace) = &mut self.trace {
                // All observations are aligned 10 ms blocks starting at mix offset zero.
                activity = trace.activity[second][index];
                let bucket = &mut trace.missing[second];
                bucket[index] += (FRAMES - coverage.received()) as u16;
                bucket[2] += shared as u16;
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

        /// Preserve detector counts and the failed check without publishing pairs.
        pub(super) fn rejection_counts(&self, frames: u64) -> Option<String> {
            let trace = self.trace.as_ref()?;
            let reason = self.rejection(frames)?;
            let mut lines = Vec::with_capacity(2 * trace.missing.len() + 5);
            for (i, ([left, right, both], [system, mic])) in
                trace.missing.iter().zip(&trace.markers).enumerate()
            {
                lines.push(format!("Rejected pulse second {i}: system missing {left}, markers {system}, microphone missing {right}, markers {mic}, both missing {both}"));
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
                        "Incomplete or ambiguous pulse train ({reason}). System audio had {}. Microphone had {}. Supply one shared 10 ms, 1 kHz pulse per second on both inputs.",
                        self.detectors[0].counts, self.detectors[1].counts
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

    mod fragments {
        //! Replay the calibration WAV through the detector with two missing microphone periods.
        use super::{Comparison, FRAMES, GUARD, Rejection, SECOND};
        use std::ops::Range;
        use studio_core::audio::TimelineBuffer;

        fn replay(onset: u64, gap: Range<u64>, traced: bool) -> Comparison {
            let mut cmp = if traced {
                Comparison::traced(3).unwrap()
            } else {
                Comparison::default()
            };
            let mut inputs = [TimelineBuffer::default(), TimelineBuffer::default()];
            // Match benches/audio_pulses.py. Both channels of the system signal
            // have opposite polarity. Only the right microphone channel is active.
            let burst: [f32; FRAMES] = std::array::from_fn(|i| {
                let angle = std::f64::consts::TAU * i as f64 / 48.;
                (16384. * angle.sin()).round() as f32 / 32768.
            });
            for block in 0..300 {
                let start = block * FRAMES as u64;
                for (i, input) in inputs.iter_mut().enumerate() {
                    let mut pcm = [[0.; 2]; FRAMES];
                    for (offset, sample) in pcm.iter_mut().enumerate() {
                        let pos = (start + offset as u64) % SECOND;
                        if (onset..onset + FRAMES as u64).contains(&pos) {
                            let value = burst[(pos - onset) as usize];
                            *sample = if i == 0 { [value, -value] } else { [0., value] };
                        }
                    }
                    if i == 0 {
                        input.push(start, &pcm);
                    } else {
                        let local = |at: u64| at.saturating_sub(start).min(FRAMES as u64) as usize;
                        input.push(start, &pcm[..local(gap.start)]);
                        let after = local(gap.end);
                        input.push(start + after as u64, &pcm[after..]);
                    }
                    let coverage = input.read_coverage(start, &mut pcm);
                    cmp.observe(i, start, &pcm, &coverage, 0);
                }
            }
            cmp
        }

        #[test]
        fn clipped_split_and_erased_pulses_cannot_be_recovered_as_intact_pairs() {
            for phase in (0..FRAMES).step_by(32) {
                let onset = 28_800 + phase as u64;
                let pulse = SECOND + onset;
                for period in [128, 256] {
                    // The middle gap splits the burst at 128 and erases it at 256.
                    for (start, reset, short) in [
                        (pulse + 128 - 2 * period, false, true),
                        (pulse + 240 - period, period == 128, period == 128),
                        (pulse + 352, true, false),
                    ] {
                        let gap = start..start + 2 * period;
                        let cmp = replay(onset, gap.clone(), true);
                        let trace = cmp.trace.as_ref().unwrap();
                        assert_eq!(trace.missing, [[0; 3], [0, 2 * period as u16, 0], [0; 3]]);
                        assert_eq!(trace.markers, [[1, 1], [1, 0], [1, 1]]);
                        assert_eq!(trace.activity[1][1].resets, u16::from(reset));
                        assert_eq!(trace.activity[1][1].short_guards, u16::from(short));
                        assert_eq!(trace.activity[1][1].invalid, 0);
                        assert_eq!(
                            trace.resets[1].as_ref().map(|r| r.missing),
                            reset.then_some(start)
                        );
                        assert_eq!(
                            cmp.detectors[1].short_guard,
                            short.then_some((gap.end - 1, gap.end))
                        );
                        if !reset && !short {
                            assert_eq!(trace.activity[1][1].active, 0);
                        }
                        // The system marker remains unpaired until the next second.
                        // Recovery cannot hide this earlier failure or publish a drift.
                        assert_eq!(cmp.rejection(3 * SECOND), Some(Rejection::Repeated(0)));
                        assert_eq!(cmp.last, [2 * SECOND + onset + 2; 2]);
                        let counts = cmp.rejection_counts(3 * SECOND).unwrap();
                        assert!(counts.contains("microphone missing 0, markers 1, both missing 0"));
                        assert!(!counts.contains("Pulse pair"));
                        let error = cmp.report(3 * SECOND).unwrap_err();
                        assert!(error.to_string().contains("Microphone had 2 valid"));
                        assert_eq!(
                            replay(onset, gap, false)
                                .report(3 * SECOND)
                                .unwrap_err()
                                .to_string(),
                            error.to_string()
                        );
                    }
                }
            }
        }

        #[test]
        fn one_missing_quiet_frame_prevents_a_false_clean_calibration() {
            let onset = 30_000;
            let first_active = SECOND + onset + 2;
            for period in [128, 256] {
                for quiet in [GUARD - 1, GUARD, GUARD + 1] {
                    let end = first_active - quiet;
                    let cmp = replay(onset, end - 2 * period..end, true);
                    let trace = cmp.trace.as_ref().unwrap();
                    assert_eq!(trace.activity[1][1].active, 420);
                    assert_eq!(trace.markers[1], [1, u16::from(quiet >= GUARD)]);
                    assert_eq!(trace.missing[1], [0, 2 * period as u16, 0]);
                    if quiet < GUARD {
                        assert!(cmp.report(3 * SECOND).is_err());
                        assert_eq!(cmp.detectors[1].short_guard, Some((end - 1, first_active)));
                    } else {
                        assert!(
                            cmp.report(3 * SECOND)
                                .unwrap()
                                .contains("3 pairs at 48000 Hz")
                        );
                        assert!(cmp.rejection_counts(3 * SECOND).is_none());
                        assert_eq!(cmp.detectors[1].short_guard, None);
                    }
                }
            }
        }
    }
    mod delivery {
        //! Exercise the calibration detector after clock correction and delayed delivery.
        use super::{Comparison, FRAMES, Rejection, SECOND};
        use studio_core::audio::{ClockedInput, LateFrames, ResampleStats};

        const SCALE: u64 = 1_000_000;
        const MARKER: u64 = 2 * SECOND + SECOND / 2;
        const BLOCK: u64 = FRAMES as u64;

        struct Input {
            rate: u64,
            period: u64,
            next: u64,
            clock: ClockedInput,
        }

        impl Input {
            fn enqueue(&mut self, until: u64) {
                // Generate the signal in physical time at the device rate. Only
                // the packet timestamp is quantized to a whole 48 kHz frame.
                let mut packet = [[0.; 2]; 512];
                while self.next * SCALE / self.rate < until {
                    let first = self.next * SCALE / self.rate;
                    for frame in &mut packet[..self.period as usize] {
                        let phase = (self.next * SCALE) as f64 / self.rate as f64 % SECOND as f64
                            - (SECOND / 2) as f64;
                        let value = if (0.0..BLOCK as f64).contains(&phase) {
                            (std::f64::consts::TAU * phase / 48.).sin() as f32 * 0.5
                        } else {
                            0.
                        };
                        *frame = [value, -value];
                        self.next += 1;
                    }
                    self.clock
                        .push(first, &packet[..self.period as usize], false)
                        .unwrap();
                }
            }
        }

        fn replay(period: u64, delay: u64) -> (Comparison, ResampleStats) {
            let mut cmp = Comparison::traced(4).unwrap();
            let mut inputs = [(1_000_125, 512), (999_825, period)].map(|(rate, period)| Input {
                rate,
                period,
                next: 0,
                clock: ClockedInput::default(),
            });
            let release = MARKER + delay * BLOCK;
            for start in (0..4 * SECOND).step_by(FRAMES) {
                for (index, input) in inputs.iter_mut().enumerate() {
                    let mut until = start + 2 * BLOCK;
                    if index == 1 && delay != 0 && start < release {
                        // End on a packet boundary and retain every packet. The
                        // producer catches up in order once this read deadline passes.
                        until = until.min(MARKER - 720);
                    }
                    input.enqueue(until);
                    let mut pcm = [[0.; 2]; FRAMES];
                    let coverage = input.clock.read_coverage(start, &mut pcm);
                    cmp.observe(index, start, &pcm, &coverage, 0);
                }
            }
            let [system, mic] = inputs.map(|input| input.clock);
            for clock in [&system, &mic] {
                assert_eq!(clock.first_skip(), None);
                assert_eq!(clock.rate_stats().resets.total(), 0);
                assert!(clock.rate_stats().windows >= 3);
            }
            assert!(system.resample_stats().removed_frames > 0);
            assert!(mic.resample_stats().added_frames > 0);
            assert_eq!(system.gaps().runs, 0);
            let gap = mic.gaps();
            if delay == 0 {
                assert_eq!(gap.runs, 0);
                assert_eq!(mic.late_frames().total(), 0);
                assert!(
                    cmp.report(4 * SECOND)
                        .unwrap()
                        .contains("4 pairs at 48000 Hz")
                );
            } else {
                let start = gap.first_start.unwrap();
                assert!((MARKER - 740..MARKER - 180).contains(&start));
                let missed = release - start;
                assert_eq!(gap.latest_run, Some((start, missed)));
                assert_eq!(
                    (gap.runs, gap.underrun, gap.holes, gap.expired),
                    (1, missed, 0, 0)
                );
                let late = LateFrames {
                    within_10ms: missed.min(BLOCK),
                    through_50ms: missed.min(5 * BLOCK) - missed.min(BLOCK),
                    through_200ms: missed.min(20 * BLOCK) - missed.min(5 * BLOCK),
                };
                assert_eq!(mic.late_frames(), late);
                let trace = cmp.trace.as_ref().unwrap();
                assert_eq!(trace.missing[2], [0, missed as u16, 0]);
                assert_eq!(trace.markers, [[1, 1], [1, 1], [1, 0], [1, 1]]);
                assert_eq!(cmp.rejection(4 * SECOND), Some(Rejection::Repeated(0)));
                assert!(cmp.report(4 * SECOND).is_err());
                println!(
                    "period={period} delay_blocks={delay} missed={missed} matched={}",
                    late.total()
                );
            }
            (cmp, mic.resample_stats())
        }

        #[test]
        fn resampled_packets_received_after_the_deadline_do_not_repair_a_missing_marker() {
            for period in [128, 256, 512] {
                let (control, stats) = replay(period, 0);
                // Include the 50 and 200 ms tracking boundaries and a longer hold.
                for delay in [1, 4, 5, 19, 20, 21] {
                    let (cmp, delayed_stats) = replay(period, delay);
                    assert_eq!(stats, delayed_stats);
                    assert_eq!(cmp.first, control.first);
                    assert_eq!(cmp.last, control.last);
                }
            }
        }
    }
}
