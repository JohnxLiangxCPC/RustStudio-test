//! Shared native audio inputs and a timed, non-recording diagnostic.

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
mod advice;
#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
pub(crate) mod delays;
#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
mod delivery_clock;
#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
mod graph;
#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
mod mix_seconds;
#[cfg(all(target_os = "linux", feature = "linux-wait-trace"))]
mod numbered;
#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
mod pulse_loss;
#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
mod repeat_window;
#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
mod private_tones;
#[cfg(any(
    test,
    windows,
    all(target_os = "linux", feature = "linux-pipewire"),
    all(target_os = "macos", feature = "macos-capture")
))]
mod pulses;

#[cfg(not(any(windows, all(target_os = "linux", feature = "linux-pipewire"))))]
pub fn run(_: u32) -> std::io::Result<()> {
    Err(std::io::Error::new(
        std::io::ErrorKind::Unsupported,
        "probe-audio requires Windows WASAPI or Linux with --features linux-pipewire",
    ))
}

#[cfg(any(windows, all(target_os = "linux", feature = "linux-pipewire")))]
pub fn run(seconds: u32) -> std::io::Result<()> {
    run_with(seconds, &crate::Control::default(), |_| {}, None)
}

/// Run the dual-input diagnostic with the same verified worker slice as recording.
#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
pub fn run_short_slice(
    seconds: u32,
    latency: studio_platform::linux::audio::AudioLatency,
    fixed: bool,
    trace_pulses: bool,
    trace_gaps: bool,
) -> std::io::Result<()> {
    if !(1..=28_800).contains(&seconds) {
        return Err(std::io::Error::new(
            std::io::ErrorKind::InvalidInput,
            "audio probe requires 1 through 28800 seconds",
        ));
    }
    let pulses = trace_pulses
        .then(|| pulses::Comparison::traced(seconds))
        .transpose()?;
    let control = if fixed {
        eprintln!("Keeping the first microphone for this probe only. A new probe selects again.");
        crate::Control::fixed_microphone_probe(latency)
    } else {
        crate::Control::linux_audio_probe(latency)
    }
    .with_short_audio_slice()
    .ok_or_else(|| std::io::Error::other("cannot configure a shared audio probe"))?;
    run_with(
        seconds,
        &control,
        |inputs| {
            if trace_gaps {
                inputs.enable_gap_trace();
            }
        },
        pulses,
    )
}

#[cfg(all(test, target_os = "linux", feature = "linux-pipewire"))]
#[test]
fn short_audio_slice_probe_checks_duration_before_capture() {
    for (seconds, pulses) in [(0, false), (2, true), (28_801, false), (u32::MAX, true)] {
        for fixed in [false, true] {
            let result = run_short_slice(seconds, Default::default(), fixed, pulses, true);
            assert_eq!(result.unwrap_err().kind(), std::io::ErrorKind::InvalidInput);
        }
    }
}

/// Pin the first directly connected microphone for this probe alone.
#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
pub fn run_fixed_microphone(seconds: u32) -> std::io::Result<()> {
    run_fixed_with_latency(seconds, Default::default(), false)
}

/// Keep the same microphone identity checks while collecting the normal gap trace.
#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
pub fn trace_fixed_microphone(seconds: u32) -> std::io::Result<()> {
    run_fixed_with_latency(seconds, Default::default(), true)
}

/// Keep source identity checks while comparing the recording latency options.
#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
pub fn run_fixed_with_latency(
    seconds: u32,
    latency: studio_platform::linux::audio::AudioLatency,
    trace: bool,
) -> std::io::Result<()> {
    fixed_probe(
        seconds,
        latency,
        |inputs| {
            if trace {
                inputs.enable_gap_trace();
            }
        },
        None,
    )
}

/// Trace a calibrated pulse train without switching to a different microphone.
#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
pub fn trace_fixed_pulses(seconds: u32, gaps: bool) -> std::io::Result<()> {
    trace_fixed_pulses_with_latency(seconds, Default::default(), gaps)
}

/// Use the selected capture request without relaxing the microphone pin.
#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
pub fn trace_fixed_pulses_with_latency(
    seconds: u32,
    latency: studio_platform::linux::audio::AudioLatency,
    gaps: bool,
) -> std::io::Result<()> {
    let pulses = pulses::Comparison::traced(seconds)?;
    fixed_probe(
        seconds,
        latency,
        |inputs| {
            if gaps {
                inputs.enable_gap_trace();
            }
        },
        Some(pulses),
    )
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
fn fixed_probe(
    seconds: u32,
    latency: studio_platform::linux::audio::AudioLatency,
    configure: impl FnOnce(&mut Inputs),
    pulses: Option<pulses::Comparison>,
) -> std::io::Result<()> {
    let control = crate::Control::fixed_microphone_probe(latency);
    eprintln!("Keeping the first microphone for this probe only. A new probe selects again.");
    run_with(seconds, &control, configure, pulses)
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
pub fn run_traced(seconds: u32) -> std::io::Result<()> {
    run_with(
        seconds,
        &crate::Control::default(),
        Inputs::enable_gap_trace,
        None,
    )
}

#[cfg(any(windows, all(target_os = "linux", feature = "linux-pipewire")))]
pub fn compare_pulses(seconds: u32) -> std::io::Result<()> {
    if !(3..=28800).contains(&seconds) {
        return Err(std::io::Error::new(
            std::io::ErrorKind::InvalidInput,
            "pulse comparison requires 3 through 28800 seconds",
        ));
    }
    run_with(
        seconds,
        &crate::Control::default(),
        |_| {},
        Some(pulses::Comparison::default()),
    )
}

#[cfg(any(windows, all(target_os = "linux", feature = "linux-pipewire")))]
pub fn trace_pulses(seconds: u32) -> std::io::Result<()> {
    run_with(
        seconds,
        &crate::Control::default(),
        |_| {},
        Some(pulses::Comparison::traced(seconds)?),
    )
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
fn interrupted_stop(inputs: &Inputs, noticed: std::time::Instant) -> Option<String> {
    graph::interrupted_stop(
        inputs.stats.each_ref().map(|s| &s.dispatch.graph),
        inputs.devices.dispatch_stopped_at(),
        noticed,
    )
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
fn write_probe_worker(
    control: &crate::Control,
    interrupted: bool,
    mut out: impl std::io::Write,
) -> std::io::Result<()> {
    if let Some(timing) = control.audio_worker_timing() {
        let prefix = if interrupted { "Interrupted " } else { "" };
        writeln!(
            out,
            "{prefix}PipeWire probe worker: elapsed {} ns, CPU {} ns, runnable wait {} ns, timeslices {}",
            timing.elapsed.as_nanos(),
            timing.runtime_ns,
            timing.runnable_wait_ns,
            timing.timeslices,
        )?;
    }
    Ok(())
}

#[cfg(any(windows, all(target_os = "linux", feature = "linux-pipewire")))]
fn run_with(
    seconds: u32,
    control: &crate::Control,
    configure: impl FnOnce(&mut Inputs),
    mut pulses: Option<pulses::Comparison>,
) -> std::io::Result<()> {
    use std::time::{Duration, Instant};
    use studio_core::audio::FRAMES;

    eprintln!(
        "Checking default system audio and microphone for {seconds} s. No file will be saved."
    );
    let mut inputs = Inputs::open(control)?;
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    if control.short_audio_slice() {
        println!("PipeWire audio worker CPU time slice: 500 us");
    }
    configure(&mut inputs);
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    let mut series = if inputs.levels.shared.trace().is_some() {
        mix_seconds::Series::requested(seconds)?
    } else {
        None
    };
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    if seconds == 3 && pulses.is_some() && std::env::var_os("RUSTSTUDIO_TEST_READS").is_some() {
        inputs.levels.test_clock = Some(test_clock::Clock::new());
    }
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    let mut stall = std::env::var("RUSTSTUDIO_TEST_CONSUMER_MS")
        .ok()
        .map(|s| s.parse::<u64>().unwrap());
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    let refresh = inputs.levels.test_clock.is_some()
        && (stall.is_none() || std::env::var_os("RUSTSTUDIO_TEST_DRAIN").is_some());
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    let delivery_clock = if pulses.as_ref().is_some_and(pulses::Comparison::is_traced) {
        delivery_clock::Clock::requested()?
    } else {
        None
    };
    let launched = Instant::now();
    let total = u64::from(seconds) * 100;
    let mut blocks = 0;
    let mut epoch = None;
    while blocks < total {
        let sample = match inputs.poll() {
            Ok(sample) => sample,
            Err(error) => {
                if let Some(pulses) = pulses.as_ref().filter(|p| p.is_traced()) {
                    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
                    let noticed = Instant::now();
                    let ending = inputs.buffers.each_ref().map(|b| b.gaps().current_frames);
                    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
                    let _ = inputs.shutdown();
                    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
                    let dispatch_stop = interrupted_stop(&inputs, noticed);
                    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
                    if let Some(clock) = delivery_clock {
                        clock.report(&inputs);
                    }
                    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
                    let waits = inputs.stats.each_ref().map(|s| {
                        s.dispatch.graph.interrupted_waits(s.stamps.gaps)
                    });
                    drop(inputs);
                    let mut out = std::io::stdout().lock();
                    if let Ok(true) = pulses.write_interrupted(blocks * FRAMES as u64, ending, &mut out) {
                        #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
                        if let [Some(system), Some(mic)] = waits {
                            use std::io::Write;
                            let _ = writeln!(
                                out,
                                "Interrupted system waits: {system}\nInterrupted microphone waits: {mic}"
                            );
                        }
                        #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
                        if let Some(line) = dispatch_stop {
                            use std::io::Write;
                            let _ = writeln!(out, "{line}");
                        }
                        #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
                        let _ = write_probe_worker(control, true, &mut out);
                    }
                }
                return Err(error);
            }
        };
        if let Some(start) = sample {
            let (clock, first) = *epoch.get_or_insert_with(|| (Instant::now(), start));
            #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
            if blocks >= 100
                && inputs.levels.test_clock.is_some()
                && let Some(ms) = stall.take()
            {
                assert!(matches!(ms, 55 | 75 | 95 | 145));
                let begin = Instant::now();
                std::thread::sleep(Duration::from_millis(ms));
                let resumed = Instant::now();
                let drain = refresh;
                inputs.levels.test_clock.as_mut().unwrap().stall =
                    Some((blocks, resumed.duration_since(begin).as_nanos(), drain));
            }
            // A 50 ms playout delay lets both endpoints fill the same interval.
            while blocks < total && clock.elapsed() >= Duration::from_millis(50 + blocks * 10) {
                let offset = blocks * FRAMES as u64;
                if let Some(pulses) = &mut pulses {
                    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
                    if refresh {
                        let start = first + offset;
                        inputs.refresh_before_mix(start..start + FRAMES as u64)?;
                    }
                    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
                    pulses.begin_mix(first + offset, offset);
                    let before = control.both_missing_frames();
                    inputs.levels.sum_observed(
                        &mut inputs.buffers,
                        first + offset,
                        |i, pcm, coverage| {
                            pulses.observe(i, offset, pcm, coverage);
                        },
                    )?;
                    pulses.add_shared(offset, control.both_missing_frames()-before);
                } else {
                    inputs.mix(first + offset)?;
                }
                blocks += 1;
                #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
                if let Some(series) = &mut series
                    && blocks.is_multiple_of(100)
                {
                    series.observe(&inputs.levels);
                }
            }
        }
        if epoch.is_none() && launched.elapsed() > Duration::from_secs(3) {
            return Err(inputs.startup_error(
                "three",
                "no synchronized audio. Check both devices and permissions",
            ));
        }
        #[cfg(windows)]
        std::thread::sleep(Duration::from_millis(3));
    }
    // Stop dispatch before reporting, even on long or untraced probes.
    // This also makes the optional lifetime counters available on Linux.
    inputs.shutdown()?;
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    if let Some(clock) = delivery_clock {
        clock.report(&inputs);
    }
    let frames = total * FRAMES as u64;
    let report = inputs.finish(frames)?;
    report.print();
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    write_probe_worker(control, false, std::io::stdout().lock())?;
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    if let (Some(series), Some((_, first))) = (series, epoch) {
        series.write(first, std::io::stdout().lock())?;
    }
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    if let Some(trace) = &report.levels.test_clock {
        trace.print(epoch.unwrap().0, &report.levels);
    }
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    for (i, name) in ["System audio", "Microphone"].into_iter().enumerate() {
        let _ = advice::last_gap(
            &mut std::io::stderr().lock(),
            name,
            &report.gaps[i],
            report.levels.origin,
            frames,
        );
        let _ = report.levels.stereo_tail[i].report(
            &mut std::io::stderr().lock(),
            name,
            report.levels.single_side[i],
        );
    }
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    let _ = advice::combined_loss(
        &mut std::io::stderr().lock(),
        frames,
        report.levels.received,
        report.levels.control.both_missing_frames(),
    );
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    let _ = advice::write(
        &mut std::io::stderr().lock(),
        control.audio_latency(),
        &report.stats,
        &report.gaps,
        &report.late,
    );
    if let Some(pulses) = pulses {
        let calibration = pulses.report(frames);
        if calibration.is_err()
            && let Some(counts) = pulses.rejection_counts()
        {
            println!("{counts}");
            #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
            let _ = pulse_loss::write(&mut std::io::stderr().lock(), &report, &pulses);
        }
        println!("{}", calibration?);
        #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
        pulses.write_mix_age(std::io::stdout().lock())?;
    }
    Ok(())
}

#[cfg(any(windows, all(target_os = "linux", feature = "linux-pipewire")))]
pub struct AudioReport {
    expected: u64,
    rates: [studio_core::audio::RateStats; 2],
    levels: Levels,
    stats: [EndpointStats; 2],
    skips: [Option<std::ops::Range<u64>>; 2],
    gaps: [studio_core::audio::GapStats; 2],
    late: [studio_core::audio::LateFrames; 2],
}

#[cfg(any(windows, all(target_os = "linux", feature = "linux-pipewire")))]
impl AudioReport {
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub(crate) fn print_clock_trace(&self, poll: std::time::Instant) {
        for (name, stats) in ["system", "microphone"].into_iter().zip(&self.stats) {
            if let Some(trace) = stats.dispatch.graph.clock_trace(name, poll) {
                println!("{trace}");
            }
        }
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub(crate) fn print_av(&self) {
        self.print();
        // The audio-only probe already includes this advice in its own summary.
        let _ = advice::playback_hints(
            &mut std::io::stderr().lock(),
            self.levels.control.audio_latency(),
            self.levels.control.linux_quantum_lock(),
            &self.stats,
            &self.gaps,
        );
    }

    pub fn print(&self) {
        let Self {
            expected,
            rates,
            levels,
            stats,
            skips,
            gaps,
            late,
        } = self;
        for (index, name) in ["system", "microphone"].iter().enumerate() {
            let stat = &stats[index];
            let gaps = gaps[index];
            let covered = levels.received[index];
            let rate = stat
                .rate
                .map_or_else(|| "unavailable".to_owned(), |ppm| format!("{ppm:+.1} ppm"));
            println!(
                "{name}: {covered}/{expected} aligned frames, missing {}, peak {:.4}, discontinuities {}, resyncs {}, rejected {}, latest rate {rate}, missing runs {}, longest {} frames",
                expected - covered,
                levels.peaks[index],
                stat.gaps,
                stat.resyncs,
                stat.rejected,
                gaps.runs,
                gaps.longest_frames
            );
            println!("{}", rate_summary(name, rates[index]));
            #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
            levels.refresh[index].print(name);
            println!("{}", late_summary(name, late[index]));
            println!(
                "{}",
                dropout_summary(name, levels.control.peak_audio_dropouts()[index].as_ref())
            );
            let offset = |start: Option<u64>| {
                start.zip(levels.origin).map_or_else(
                    || "none".to_owned(),
                    |(start, origin)| (i128::from(start) - i128::from(origin)).to_string(),
                )
            };
            println!(
                "{name} gap offsets: widest input {}, longest missing {} frames from mix start",
                offset(stat.stamps.widest_start),
                offset(gaps.longest_start)
            );
            let span = |range: &Option<std::ops::Range<u64>>| {
                range.as_ref().map_or_else(
                    || "none".to_owned(),
                    |r| format!("{}+{}", offset(Some(r.start)), r.end - r.start),
                )
            };
            println!(
                "{name} first gaps: input {}, corrected {}, mix {}, buffered end {}",
                span(&stat.stamps.first_gap),
                span(&skips[index]),
                offset(gaps.first_start),
                offset(gaps.first_buffer_end)
            );
            println!(
                "{name} missing frames: expired {}, holes {}, underrun {}",
                gaps.expired, gaps.holes, gaps.underrun
            );
            #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
            {
                stat.dispatch
                    .graph
                    .write_report(
                        &mut std::io::stdout().lock(),
                        name,
                        stat.stamps.gaps,
                        levels.origin.expect("a finished report has mixed audio"),
                    )
                    .expect("failed to print audio graph");
                if let Some(c) = stat.dispatch.rejected {
                    println!(
                        "{name} rejected positions: {} consumed, {} expired, {} holes, {} beyond, {} equal, {} left differs, {} right differs, {} both differ",
                        c.consumed,
                        c.expired,
                        c.holes,
                        c.beyond,
                        c.equal,
                        c.left_differs,
                        c.right_differs,
                        c.both_differ
                    );
                }
                if let Some(masks) = &levels.input_masks {
                    let (ranges, omitted) = masks[index].trace().unwrap();
                    if omitted == 0 {
                        println!("{name} mix losses: unavailable");
                        println!("{name} mix ranges: {} spans", ranges.len());
                        for gap in ranges {
                            println!(
                                "{name} mix range: {} for {} frames",
                                gap.start - levels.origin.unwrap(),
                                gap.end - gap.start
                            );
                        }
                    } else {
                        println!("{name} mix losses: unavailable");
                    }
                }
                stat.write_dequeue(&mut std::io::stdout().lock(), name)
                    .expect("failed to print audio dequeue timing");
            }
            let stamps = &stat.stamps;
            println!(
                "{name} input: {} packets, forward gaps {}, widest {} frames, overlaps {}, repeated timestamps {}, backwards {}",
                stamps.packets,
                stamps.gaps,
                stamps.widest,
                stamps.overlaps,
                stamps.repeated,
                stamps.backwards,
            );
            println!(
                "{name} packet sizes: {} raw frames, {} rejected frames, min {}, max {}, {} changes",
                stat.raw_frames,
                stat.rejected_frames,
                stat.shortest,
                stat.longest,
                stat.size_changes
            );
            stat.write_delivery(&mut std::io::stdout().lock(), name)
                .expect("failed to print audio delivery timing");
        }
        let interruptions = levels.shared.interruptions();
        if interruptions.episodes > 0 {
            println!(
                "Mix interruptions (10 ms return): {} confirmed, {} unconfirmed, wait {} frames total, {} frames longest",
                interruptions.confirmed,
                interruptions.episodes - interruptions.confirmed,
                interruptions.total_wait_frames,
                interruptions.max_wait_frames,
            );
            println!(
                "Mix brief returns in confirmed waits: {} frames",
                interruptions.brief_return_frames,
            );
            if let Some(wait) = levels.shared.longest_confirmed_wait_detail() {
                println!("{}", crate::control::mix_returns::location(wait));
            }
        }
        println!(
            "Both inputs missing: {} stereo frames",
            levels.control.both_missing_frames()
        );
        println!(
            "{}",
            mix_gap_summary(
                levels.control.longest_incomplete_gap(),
                levels.control.longest_shared_gap(),
                levels.shared.longest_breakdown(),
                levels.shared.totals(),
            )
        );
        #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
        if let Some(trace) = graph::mix_trace(levels) {
            println!("{trace}");
        }
        #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
        if levels.control.trace_recording_gaps() {
            let mut out = std::io::stderr().lock();
            let _ = graph::recording_waits(&mut out, self);
        }
        println!("limited mix peak {:.4}", levels.master);
    }
}

#[cfg(any(
    windows,
    test,
    all(target_os = "macos", feature = "macos-capture"),
    all(target_os = "linux", feature = "linux-pipewire")
))]
fn dropout_summary(name: &str, peak: Option<&crate::DropoutWindow>) -> String {
    match peak {
        Some(window) => format!(
            "{name} peak repeated loss: {} missing frames across {} gaps in {}..{}",
            window.loss.frames, window.loss.runs, window.range.start, window.range.end
        ),
        None => format!("{name} peak repeated loss: none"),
    }
}

#[cfg(any(
    windows,
    test,
    all(target_os = "macos", feature = "macos-capture"),
    all(target_os = "linux", feature = "linux-pipewire")
))]
pub(crate) fn mix_gap_summary(
    incomplete: Option<std::ops::Range<u64>>,
    gap: Option<std::ops::Range<u64>>,
    counts: [studio_core::audio::GapBreakdown; 2],
    totals: studio_core::audio::SharedLoss,
) -> String {
    use std::fmt::Write;

    fn interval(gap: Option<&std::ops::Range<u64>>) -> String {
        match gap {
            Some(range) => format!(
                "{} stereo frames from {} at 48000 Hz",
                range.end - range.start,
                range.start
            ),
            None => "none".to_owned(),
        }
    }
    let mut text = format!(
        "Longest gap on one or both inputs: {}\nLongest shared gap: {}",
        interval(incomplete.as_ref()),
        interval(gap.as_ref())
    );
    if gap.is_none() {
        return text;
    }
    for (name, stat) in ["system", "microphone"].into_iter().zip(counts) {
        write!(
            text,
            "\nShared gap {name}: expired {}, holes {}, underrun {}",
            stat.expired, stat.holes, stat.underrun
        )
        .expect("writing to String");
    }
    for (state, row) in [
        ("expired", totals.expired),
        ("holes", totals.holes),
        ("underrun", totals.underrun),
    ] {
        write!(
            text,
            "\nShared loss totals (system {state}): microphone expired {}, holes {}, underrun {}",
            row.expired, row.holes, row.underrun
        )
        .expect("writing to String");
    }
    text
}

#[cfg(any(windows, test, all(target_os = "linux", feature = "linux-pipewire")))]
fn startup_message(ready: [bool; 2], seconds: &str, sync_error: &str) -> String {
    match ready {
        [true, false] => format!(
            "no microphone packets within {seconds} seconds. Check microphone permissions and routing"
        ),
        [false, true] => format!(
            "no system audio packets within {seconds} seconds. Play audio and check the default playback device"
        ),
        [false, false] => {
            format!("no audio packets within {seconds} seconds. Check both devices and permissions")
        }
        [true, true] => sync_error.to_owned(),
    }
}

#[cfg(any(windows, test, all(target_os = "linux", feature = "linux-pipewire")))]
#[derive(Default)]
struct InputStamps {
    previous: Option<(u64, u64, std::time::Instant)>,
    late: u64,
    late_gaps: u64,
    gaps_at_size_change: u64,
    max_excess: std::time::Duration,
    packets: u64,
    gaps: u64,
    first_gap: Option<std::ops::Range<u64>>,
    widest_start: Option<u64>,
    widest: u64,
    overlaps: u64,
    repeated: u64,
    backwards: u64,
}

#[cfg(any(windows, test, all(target_os = "linux", feature = "linux-pipewire")))]
impl InputStamps {
    // Compare adjacent raw packet starts before the clock accepts or rejects
    // them. This is not a count of silence inserted on the output timeline.
    fn observe(&mut self, first: u64, frames: usize, now: std::time::Instant) {
        use studio_core::audio::TIMESTAMP_TOLERANCE;
        self.packets += 1;
        let Some((last, length, arrival)) = self.previous.replace((first, frames as u64, now))
        else {
            return;
        };
        // Track callback and consumer intervals separately. Compare only
        // durations across the two clock domains.
        let duration = |frames: u64| {
            std::time::Duration::from_nanos(
                ((u128::from(frames) * 1_000_000_000)
                    .div_ceil(u128::from(studio_media::SAMPLE_RATE))) as u64,
            )
        };
        let excess = now.duration_since(arrival).saturating_sub(duration(length));
        let late = excess > duration(TIMESTAMP_TOLERANCE);
        self.late += u64::from(late);
        self.max_excess = self.max_excess.max(excess);
        match first.cmp(&last) {
            std::cmp::Ordering::Less => self.backwards += 1,
            std::cmp::Ordering::Equal => self.repeated += 1,
            std::cmp::Ordering::Greater => {
                let step = first - last;
                let gap = step.saturating_sub(length);
                if gap > TIMESTAMP_TOLERANCE {
                    self.first_gap.get_or_insert(first - gap..first);
                    self.gaps += 1;
                    self.late_gaps += u64::from(late);
                    self.gaps_at_size_change += u64::from(length != frames as u64);
                    if gap > self.widest {
                        self.widest = gap;
                        self.widest_start = Some(first - gap);
                    }
                } else if length.saturating_sub(step) > TIMESTAMP_TOLERANCE {
                    self.overlaps += 1;
                }
            }
        }
    }
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
#[derive(Clone, Copy)]
pub(crate) struct AcceptedPacket {
    pub start: u64,
    pub frames: u64,
    pub dequeued: std::time::Instant,
    pub delivered: std::time::Instant,
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
#[derive(Default)]
struct Dispatch {
    accepted: Option<AcceptedPacket>,
    previous_accepted: bool,
    returned_after_gap: bool,
    rejected_repeat_after_gap: u64,
    first_repeat: Option<crate::RepeatComparison>,
    first_repeat_timing: Option<crate::RepeatTiming>,
    return_clock: Option<graph::DeliveryClock>,
    rejected: Option<studio_core::audio::RejectionStats>,
    // Equal, different and unavailable stereo frames at rejection time.
    repeat_positions: Option<[u64; 3]>,
    repeat_windows: repeat_window::Windows,
    #[cfg(feature = "linux-wait-trace")]
    numbered: Option<numbered::Trace>,
    #[cfg(feature = "linux-wait-trace")]
    steps: Option<numbered::Steps>,
    graph: graph::Stats,
    native: InputStamps,
    late_gap_at_both: u64,
    short_marked_changes: u64,
    short_marked_frames: u64,
    longest: std::time::Duration,
    backlog: u64,
    peak_available: u32,
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
impl Dispatch {
    fn timing(&self, delivery: &InputStamps) -> crate::DequeueTiming {
        crate::DequeueTiming {
            packets: self.native.packets,
            rejected_repeat_after_gap: self.rejected_repeat_after_gap,
            first_repeat: self.first_repeat,
            first_repeat_timing: self.first_repeat_timing,
            late: self.native.late,
            late_with_gap: self.native.late_gaps,
            delivery_late: delivery.late,
            delivery_late_with_gap: delivery.late_gaps,
            max_excess: self.native.max_excess,
            max_handoff: self.longest,
            backlog_packets: self.backlog,
            peak_buffers: self.peak_available,
        }
    }

    fn observe(
        &mut self,
        packet: &studio_platform::linux::audio::Packet<'_>,
        now: std::time::Instant,
        consumed: u64,
    ) {
        self.graph.observe_packet(packet, now, consumed);
        #[cfg(feature = "linux-wait-trace")]
        if let Some(steps) = &mut self.steps {
            steps.observe(packet);
        }
        self.longest = self.longest.max(now.duration_since(packet.dequeued));
        self.backlog += u64::from(packet.available > 0);
        self.peak_available = self.peak_available.max(packet.available);
    }
}

#[cfg(any(windows, test, all(target_os = "linux", feature = "linux-pipewire")))]
#[derive(Default)]
struct EndpointStats {
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    dispatch: Dispatch,
    stamps: InputStamps,
    raw_frames: u64,
    rejected_frames: u64,
    shortest: u64,
    longest: u64,
    size_changes: u64,
    latest: Option<u64>,
    rate: Option<f64>,
    resyncs: u64,
    gaps: u64,
    rejected: u64,
}

#[cfg(any(windows, test, all(target_os = "linux", feature = "linux-pipewire")))]
impl EndpointStats {
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    fn write_dequeue(&self, out: &mut impl std::io::Write, name: &str) -> std::io::Result<()> {
        let dispatch = &self.dispatch;
        #[cfg(feature = "linux-wait-trace")]
        if let Some(trace) = &dispatch.numbered {
            trace.write(out)?;
        }
        #[cfg(feature = "linux-wait-trace")]
        if let Some(steps) = &dispatch.steps {
            steps.write(out, name)?;
        }
        if dispatch.rejected_repeat_after_gap > 0 {
            writeln!(
                out,
                "{name} rejected repeated starts immediately after one-packet gaps: {}",
                dispatch.rejected_repeat_after_gap
            )?;
            if let Some(first) = dispatch.first_repeat {
                writeln!(
                    out,
                    "{name} first rejected repeat vs buffered audio: {first}"
                )?;
            }
            if let Some(timing) = dispatch.first_repeat_timing {
                writeln!(out, "{name} return to first rejected repeat: {timing}")?;
                if let Some(sample) = timing.dispatch {
                    writeln!(out, "{name} first repeat dispatch: {sample}")?;
                }
            }
            if let Some([equal, different, unavailable]) = dispatch.repeat_positions {
                writeln!(
                    out,
                    "{name} rejected repeat positions: {equal} equal, {different} different, {unavailable} unavailable"
                )?;
                dispatch.repeat_windows.write(out, name)?;
            }
        }
        writeln!(
            out,
            "{name} dequeue: {} late intervals, {} with timestamp gaps, max excess {} us, max handoff {} us, backlog {} packets, peak {} buffers",
            dispatch.native.late,
            dispatch.native.late_gaps,
            dispatch.native.max_excess.as_micros(),
            dispatch.longest.as_micros(),
            dispatch.backlog,
            dispatch.peak_available
        )
    }

    #[cfg(any(windows, all(target_os = "linux", feature = "linux-pipewire")))]
    fn write_delivery(&self, out: &mut impl std::io::Write, name: &str) -> std::io::Result<()> {
        let stamps = &self.stamps;
        writeln!(
            out,
            "{name} delivery: {} late intervals, {} with timestamp gaps, max excess {} us",
            stamps.late,
            stamps.late_gaps,
            stamps.max_excess.as_micros()
        )
    }

    fn timing(&self) -> crate::InputTiming {
        crate::InputTiming {
            gaps: self.stamps.gaps,
            widest_frames: self.stamps.widest,
            packet_sizes: (self.raw_frames != 0).then_some(crate::InputPacketSizes {
                packets: self.stamps.packets,
                raw_frames: self.raw_frames,
                rejected_frames: self.rejected_frames,
                minimum: self.shortest,
                maximum: self.longest,
                changes: self.size_changes,
            }),
            #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
            graph: Some(self.dispatch.graph.snapshot()),
            #[cfg(not(all(target_os = "linux", feature = "linux-pipewire")))]
            graph: None,
            #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
            dequeue: Some(self.dispatch.timing(&self.stamps)),
            #[cfg(not(all(target_os = "linux", feature = "linux-pipewire")))]
            dequeue: None,
        }
    }

    #[cfg(any(windows, test))]
    fn observe(
        &mut self,
        buffer: &mut studio_core::audio::ClockedInput,
        first: u64,
        samples: &[studio_media::Stereo],
        discontinuity: bool,
    ) {
        let delivered = std::time::Instant::now();
        self.observe_at(
            buffer,
            first,
            samples,
            discontinuity,
            delivered,
            #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
            delivered,
        );
    }

    fn observe_at(
        &mut self,
        buffer: &mut studio_core::audio::ClockedInput,
        first: u64,
        samples: &[studio_media::Stereo],
        discontinuity: bool,
        delivered: std::time::Instant,
        #[cfg(all(target_os = "linux", feature = "linux-pipewire"))] dequeued: std::time::Instant,
    ) {
        // Measure actual packet sizes, including rejected timestamps. A
        // latency request does not guarantee the size of the next packet.
        let length = samples.len() as u64;
        self.raw_frames += length;
        let previous_packet = self.stamps.previous;
        let previous_length = previous_packet.map(|(_, length, _)| length);
        if let Some(previous) = previous_length {
            self.size_changes += u64::from(previous != length);
            self.shortest = self.shortest.min(length);
        } else {
            self.shortest = length;
        }
        self.longest = self.longest.max(length);
        #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
        let previous = (self.dispatch.native.late_gaps, self.stamps.late_gaps);
        self.stamps.observe(first, samples.len(), delivered);
        #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
        {
            let native = &mut self.dispatch.native;
            native.observe(first, samples.len(), dequeued);
            if native.late_gaps > previous.0 && self.stamps.late_gaps > previous.1 {
                self.dispatch.late_gap_at_both += 1;
            }
        }
        self.gaps += u64::from(discontinuity);
        #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
        let late = self.dispatch.graph.late_snapshot(buffer);
        #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
        let prior_end = buffer.corrected_end();
        #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
        let reading = if late.is_some() {
            buffer
                .push_with_late_delivery(first, samples, discontinuity)
                .map(|(reading, prefix)| {
                    if let Some(prefix) = prefix {
                        self.dispatch
                            .graph
                            .observe_prefix(self.stamps.packets - 1, prefix);
                    }
                    reading
                })
        } else {
            buffer.push(first, samples, discontinuity)
        };
        #[cfg(not(all(target_os = "linux", feature = "linux-pipewire")))]
        let reading = buffer.push(first, samples, discontinuity);
        #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
        if let Some(late) = late {
            self.dispatch.graph.size_clock(
                self.stamps.packets - 1,
                discontinuity,
                reading.map(|clock| clock.reset),
                prior_end,
            );
            self.dispatch.graph.observe_late(
                self.stamps.packets - 1,
                reading.is_some(),
                late,
                buffer.late_frames(),
            );
        }
        #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
        let rejected_repeat = {
            // Use adjacent deliveries on this input. A repeated start can
            // describe different PCM, and never extends the original gap.
            let same_size = previous_packet.filter(|&(_, n, _)| n == length);
            let dispatch = &mut self.dispatch;
            dispatch.graph.note_return_clock(reading.is_some());
            let repeat = dispatch.returned_after_gap
                && reading.is_none()
                && !discontinuity
                && same_size.is_some_and(|(start, _, _)| start == first);
            if repeat {
                if dispatch.rejected_repeat_after_gap == 0 {
                    dispatch.first_repeat_timing = dispatch.accepted.and_then(|prior| {
                        let clocks = dispatch
                            .return_clock
                            .zip(dispatch.graph.delivery_clock(dequeued, delivered));
                        Some(crate::RepeatTiming {
                            dequeue: dequeued.checked_duration_since(prior.dequeued)?,
                            delivery: delivered.checked_duration_since(prior.delivered)?,
                            graph_step: clocks.map(|(a, b)| {
                                i128::from(b.graph.cycle) - i128::from(a.graph.cycle)
                            }),
                            stream_step: clocks.and_then(|(a, b)| b.graph.advance(a.graph)),
                            dispatch: clocks.map(|(a, b)| b.relative_to(a)),
                        })
                    });
                }
                dispatch.rejected_repeat_after_gap += 1;
            }
            dispatch.returned_after_gap = dispatch.previous_accepted
                && reading.is_some()
                && length > studio_core::audio::TIMESTAMP_TOLERANCE
                && same_size
                    .is_some_and(|(start, _, _)| first.checked_sub(start) == Some(2 * length));
            if dispatch.returned_after_gap && dispatch.rejected_repeat_after_gap == 0 {
                dispatch.return_clock = dispatch.graph.delivery_clock(dequeued, delivered);
            }
            if dispatch.returned_after_gap && let Some(end) = prior_end {
                dispatch
                    .repeat_windows
                    .observe_return(first - length, end, discontinuity);
            }
            dispatch.previous_accepted = reading.is_some();
            repeat
        };
        #[cfg(all(target_os = "linux", feature = "linux-wait-trace"))]
        if let Some(trace) = &mut self.dispatch.numbered {
            trace.observe(samples, rejected_repeat, reading.is_some());
        }
        if let Some(reading) = reading {
            self.resyncs += u64::from(reading.reset && self.latest.is_some());
            self.rate = reading.rate_ppm;
            self.latest = Some(first);
            #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
            {
                self.dispatch.graph.accept_clock(self.stamps.packets - 1);
                // A marked change can reset the clock even when its positive
                // offset would be small enough to correct without a reset.
                if discontinuity
                    && reading.reset
                    && previous_length.is_some_and(|old| old != length)
                    && let Some(skip) = prior_end.and_then(|end| first.checked_sub(end))
                    && (1..=studio_core::audio::TIMESTAMP_TOLERANCE).contains(&skip)
                {
                    self.dispatch.short_marked_changes += 1;
                    self.dispatch.short_marked_frames += skip;
                }
                self.dispatch.accepted = Some(AcceptedPacket {
                    start: first,
                    frames: length,
                    dequeued,
                    delivered,
                });
            }
        } else {
            self.rejected += 1;
            self.rejected_frames += length;
            #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
            {
                if let Some(counts) = &mut self.dispatch.rejected {
                    let before = *counts;
                    buffer.compare_rejected(first, samples, counts);
                    if rejected_repeat {
                        // Reuse the existing trace comparison. The corrected
                        // timeline may have advanced past the packet already.
                        let changes = self.dispatch.repeat_windows.record(
                            buffer,
                            self.stamps.packets - 1,
                            first,
                            length,
                            before,
                            *counts,
                        );
                        self.dispatch
                            .first_repeat
                            .get_or_insert(crate::RepeatComparison {
                                equal: changes[0],
                                different: changes[1],
                                unavailable: changes[2],
                            });
                        let positions = self.dispatch.repeat_positions.get_or_insert_default();
                        for (total, delta) in positions.iter_mut().zip(changes) {
                            *total += delta;
                        }
                    }
                } else if rejected_repeat && self.dispatch.first_repeat.is_none() {
                    // The accepted return bounds this one-off read by the input
                    // clock's packet limit. Never allocate a trace or rewrite PCM.
                    let mut counts = studio_core::audio::RejectionStats::default();
                    buffer.compare_rejected(first, samples, &mut counts);
                    let different = counts.left_differs + counts.right_differs + counts.both_differ;
                    self.dispatch.first_repeat = Some(crate::RepeatComparison {
                        equal: counts.equal,
                        different,
                        unavailable: length - counts.equal - different,
                    });
                }
            }
        }
    }
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
#[test]
fn rejected_repeat_after_gap_compares_first_packet_with_and_without_tracing() {
    use studio_core::audio::{ClockedInput, FRAMES};
    for (traced, read_first, expected) in [
        (false, false, None),
        (false, true, None),
        (true, false, Some([32, 96, 0])),
        (true, true, Some([0, 0, 128])),
    ] {
        let mut stats = EndpointStats::default();
        stats.dispatch.rejected = traced.then(Default::default);
        let mut input = ClockedInput::default();
        let mut block = [[0.0; 2]; FRAMES];
        let pcm = [[0.25; 2]; 128];
        stats.observe(&mut input, 0, &pcm, false);
        stats.observe(&mut input, 256, &pcm, false);
        if read_first {
            assert_eq!(input.read(0, &mut block), 256);
        }
        let mut repeat = pcm;
        repeat[32..64].fill([0.25, -0.25]);
        repeat[64..96].fill([-0.25, 0.25]);
        repeat[96..].fill([-0.25; 2]);
        stats.observe(&mut input, 256, &repeat, false);
        // Another rejection at the same start belongs only to the total.
        stats.observe(&mut input, 256, &pcm, false);
        assert_eq!(stats.rejected_frames, 256);
        assert_eq!(stats.dispatch.repeat_positions, expected);
        let first = stats.timing().dequeue.unwrap().first_repeat.unwrap();
        let actual = [first.equal, first.different, first.unavailable];
        assert_eq!(actual, if read_first { [0, 0, 128] } else { [32, 96, 0] });
        let mut text = Vec::new();
        stats.write_dequeue(&mut text, "microphone").unwrap();
        let text = String::from_utf8(text).unwrap();
        assert_eq!(text.contains("rejected repeat positions:"), traced);
        assert!(text.contains(&format!("first rejected repeat vs buffered audio: {first}")));
        if !read_first {
            stats.observe(&mut input, 384, &pcm, false);
            assert_eq!(input.read(0, &mut block), FRAMES - 128);
        }
        assert_eq!(block[..128], pcm);
        assert_eq!(block[128..256], [[0.0; 2]; 128]);
        assert_eq!(block[256..384], pcm);
        stats.observe(&mut input, 640, &pcm, false);
        stats.observe(&mut input, 896, &pcm, false);
        stats.observe(&mut input, 896, &pcm, false);
        let timing = stats.timing().dequeue.unwrap();
        assert_eq!(timing.rejected_repeat_after_gap, 2);
        assert_eq!(timing.first_repeat, Some(first));
        let timing = timing.first_repeat_timing.unwrap();
        assert_eq!(timing.graph_step, None);
        assert_eq!(timing.stream_step, None);
        assert_eq!(timing.dispatch, None);
        assert!(timing.to_string().contains("graph clock unavailable"));
        assert_eq!(stats.dispatch.repeat_positions.is_some(), traced);
    }
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
#[test]
fn rejected_repeat_after_gap_requires_three_adjacent_equal_sized_packets() {
    let observe = |packets: &[(u64, usize, bool)]| {
        let mut stats = EndpointStats::default();
        let mut input = studio_core::audio::ClockedInput::default();
        for &(first, frames, marked) in packets {
            stats.observe(&mut input, first, &[[0.25; 2]; 256][..frames], marked);
        }
        let mut text = Vec::new();
        stats.write_dequeue(&mut text, "microphone").unwrap();
        let timing = stats.timing().dequeue.unwrap();
        let count = timing.rejected_repeat_after_gap;
        assert_eq!(timing.first_repeat.is_some(), count > 0);
        let output = String::from_utf8(text).unwrap();
        assert_eq!(output.contains("rejected repeated starts"), count > 0);
        (count, stats.stamps.gaps, stats.rejected_frames)
    };
    let prior = (1000, 128, false);
    let back = (1256, 128, false);
    assert_eq!(observe(&[prior, back, back, back]), (1, 1, 256));
    assert_eq!(
        observe(&[
            prior,
            back,
            back,
            (1384, 128, false),
            (1640, 128, false),
            (1640, 128, false)
        ])
        .0,
        2
    );
    for packets in [
        vec![prior, prior, back, back],
        vec![prior, back, (1256, 128, true)],
        vec![prior, back, (1256, 127, false)],
        vec![prior, back, (1255, 128, false), back],
        vec![prior, (1256, 256, false), (1256, 256, false)],
        vec![prior, (1384, 128, false), (1384, 128, false)],
        vec![(0, 96, false), (192, 96, false), (192, 96, false)],
    ] {
        assert_eq!(observe(&packets).0, 0, "{packets:?}");
    }
}

// A discontinuity can start a new resampling sequence behind the previous
// packet. Only an advance past the furthest accepted start proves progress.
#[cfg(any(windows, test, all(target_os = "linux", feature = "linux-pipewire")))]
#[derive(Default)]
struct ClockProgress(Option<(u64, std::time::Instant)>);

#[cfg(any(windows, test, all(target_os = "linux", feature = "linux-pipewire")))]
impl ClockProgress {
    fn observe(&mut self, start: u64, now: std::time::Instant) {
        if self.0.is_none_or(|(stamp, _)| start > stamp) {
            self.0 = Some((start, now));
        }
    }

    fn stalled(&self, now: std::time::Instant) -> bool {
        self.0
            .is_some_and(|(_, last)| now.duration_since(last) >= std::time::Duration::from_secs(1))
    }

    // WASAPI loopback can legitimately have no packets during silence.
    // Monitor only the microphone after both endpoints have started.
    #[cfg(any(windows, test))]
    fn check_microphone(
        &mut self,
        starts: [Option<u64>; 2],
        now: std::time::Instant,
    ) -> std::io::Result<()> {
        let [Some(_), Some(mic)] = starts else {
            return Ok(());
        };
        self.check_live_microphone(mic, now)
    }

    // Unlike a dual-input measurement, a WGC preview can start with an
    // idle playback endpoint. All three devices use the same QPC epoch.
    #[cfg(any(windows, test))]
    fn recording_origin(
        &mut self,
        [system, microphone]: [Option<u64>; 2],
        now: std::time::Instant,
    ) -> std::io::Result<Option<u64>> {
        let Some(mic) = microphone else {
            return Ok(None);
        };
        self.check_live_microphone(mic, now)?;
        Ok(Some(system.map_or(mic, |start| start.max(mic))))
    }

    #[cfg(any(windows, test))]
    fn check_live_microphone(&mut self, mic: u64, now: std::time::Instant) -> std::io::Result<()> {
        self.observe(mic, now);
        if self.stalled(now) {
            return Err(std::io::Error::new(
                std::io::ErrorKind::TimedOut,
                studio_platform::DeliveryStall::Microphone,
            ));
        }
        Ok(())
    }
}

#[cfg(any(test, all(target_os = "linux", feature = "linux-pipewire")))]
fn check_pipewire_progress(
    progress: &[ClockProgress; 2],
    now: std::time::Instant,
) -> std::io::Result<()> {
    use studio_platform::DeliveryStall::{Microphone, Playback};
    for (source, clock) in [Playback, Microphone].into_iter().zip(progress) {
        if clock.stalled(now) {
            return Err(source.pipewire());
        }
    }
    Ok(())
}

#[test]
fn pipewire_restarts_behind_the_live_clock_cannot_mask_a_stall() {
    use std::time::{Duration, Instant};
    use studio_platform::DeliveryStall;

    let start = Instant::now();
    let at = |ms| start + Duration::from_millis(ms);
    for (i, source) in [DeliveryStall::Playback, DeliveryStall::Microphone]
        .into_iter()
        .enumerate()
    {
        let mut progress: [ClockProgress; 2] = Default::default();
        let mut stats = EndpointStats::default();
        let mut input = studio_core::audio::ClockedInput::default();
        let silent = [[0.; 2]; 480];
        for (ms, stamp, reset) in [
            (0, 48000, false),
            (400, 100, true),
            (700, 580, false),
            (998, 48000, true),
            (999, 48000, false),
        ] {
            stats.observe(&mut input, stamp, &silent, reset);
            progress[i].observe(stats.latest.unwrap(), at(ms));
            progress[1 - i].observe(ms, at(ms));
            check_pipewire_progress(&progress, at(ms)).unwrap();
        }
        assert_eq!(stats.rejected, 1);
        let error = check_pipewire_progress(&progress, at(1000)).unwrap_err();
        assert_eq!(error.kind(), std::io::ErrorKind::TimedOut);
        assert_eq!(DeliveryStall::from_error(&error), Some(source));
    }
}

#[test]
fn pipewire_silent_progress_extends_only_the_active_endpoint_deadline() {
    use std::time::{Duration, Instant};
    let start = Instant::now();
    let at = |ms| start + Duration::from_millis(ms);
    let mut progress: [ClockProgress; 2] = Default::default();
    // No packet from the second input yet. Startup has its own timeout.
    progress[0].observe(48000, at(0));
    progress[0].observe(48480, at(999));
    check_pipewire_progress(&progress, at(1998)).unwrap();
    assert!(check_pipewire_progress(&progress, at(1999)).is_err());
    // Preview handoff starts a fresh pair, even if recording begins earlier.
    progress = Default::default();
    check_pipewire_progress(&progress, at(3000)).unwrap();
    progress[0].observe(0, at(3000));
    progress[0].observe(480, at(3900));
    check_pipewire_progress(&progress, at(4800)).unwrap();
}

#[test]
fn windows_idle_playback_does_not_block_a_live_microphone() {
    use std::time::{Duration, Instant};
    let now = Instant::now();
    let mut clock = ClockProgress::default();
    assert_eq!(clock.recording_origin([None, None], now).unwrap(), None);
    assert_eq!(clock.recording_origin([Some(1), None], now).unwrap(), None);
    for i in 0..=600 {
        let at = now + Duration::from_millis(i * 10);
        let mic = Some(12345 + i * 480);
        assert_eq!(clock.recording_origin([None, mic], at).unwrap(), mic);
    }
    let at = now + Duration::from_secs(6);
    assert_eq!(
        clock
            .recording_origin([Some(310_000), Some(300_345)], at)
            .unwrap(),
        Some(310_000)
    );
    let mut next = ClockProgress::default();
    assert_eq!(
        next.recording_origin([Some(20), Some(30)], at).unwrap(),
        Some(30)
    );
}

#[test]
fn windows_idle_playback_still_detects_a_stuck_microphone() {
    use std::time::{Duration, Instant};
    let now = Instant::now();
    let mut clock = ClockProgress::default();
    clock.recording_origin([None, Some(10)], now).unwrap();
    let error = clock
        .recording_origin([None, Some(10)], now + Duration::from_secs(1))
        .unwrap_err();
    assert_eq!(error.kind(), std::io::ErrorKind::TimedOut);
    assert_eq!(
        studio_platform::DeliveryStall::from_error(&error),
        Some(studio_platform::DeliveryStall::Microphone)
    );
}

/// Simulate the Windows packet clocks without opening either audio device.
/// A left-only playback tone can join the continuous right-only microphone.
#[cfg(all(test, windows))]
pub(crate) fn idle_loopback_source(
    control: &crate::Control,
    origin: u64,
    playback: std::ops::Range<u64>,
) -> impl FnMut(u64) -> std::io::Result<studio_core::audio::MixBlock> {
    use std::time::{Duration, Instant};
    let mut levels = Levels {
        control: control.clone(),
        ..Default::default()
    };
    let mut buffers = [Default::default(), Default::default()];
    let mut stats = [EndpointStats::default(), EndpointStats::default()];
    let mut progress = ClockProgress::default();
    let start = Instant::now();
    move |first| {
        let block = (first - origin) / 480;
        for side in 0..2 {
            if side == 0 && !playback.contains(&block) {
                continue;
            }
            let tone: studio_core::audio::MixBlock = std::array::from_fn(|i| {
                let mut pair = [0.0; 2];
                let phase = std::f32::consts::TAU * ((first + i as u64) % 64) as f32 / 64.0;
                pair[side] = 0.25 * (phase * (side + 1) as f32).sin();
                pair
            });
            stats[side].observe(&mut buffers[side], first, &tone, false);
        }
        let now = start + Duration::from_millis(block * 10);
        let stamps = stats.each_ref().map(|endpoint| endpoint.latest);
        assert_eq!(progress.recording_origin(stamps, now)?, Some(first));
        levels.sum(&mut buffers, first)
    }
}

#[test]
fn windows_idle_playback_joins_the_mix_when_packets_arrive() {
    use studio_core::audio::ClockedInput;
    let mut inputs = [ClockedInput::default(), ClockedInput::default()];
    let mut levels = Levels::default();
    levels.control.set_volume([100, 100]);
    let first = 96_000;
    for n in 0..=600 {
        let start = first + n * 480;
        inputs[1].push(start, &[[0.125; 2]; 480], false).unwrap();
        if n == 600 {
            inputs[0].push(start, &[[0.25; 2]; 480], false).unwrap();
        }
        let mix = levels.sum(&mut inputs, start).unwrap();
        let value = if n == 600 { 0.375 } else { 0.125 };
        assert!(mix.iter().all(|frame| *frame == [value; 2]));
    }
    assert_eq!(levels.received, [480, 601 * 480]);
    assert_eq!(levels.control.missing_audio_frames(), [600 * 480, 0]);
}

#[test]
fn windows_only_times_out_a_previously_live_microphone_clock() {
    use std::time::{Duration, Instant};
    use studio_platform::DeliveryStall;
    let start = Instant::now();
    let mut watch = ClockProgress::default();
    watch.check_microphone([None, Some(100)], start).unwrap();
    watch
        .check_microphone([Some(5), None], start + Duration::from_secs(5))
        .unwrap();
    let now = start + Duration::from_secs(6);
    watch.check_microphone([Some(5), Some(100)], now).unwrap();
    watch
        .check_microphone([Some(5), Some(100)], now + Duration::from_millis(999))
        .unwrap();
    let error = watch
        .check_microphone([Some(48100), Some(99)], now + Duration::from_secs(1))
        .unwrap_err();
    assert_eq!(
        DeliveryStall::from_error(&error),
        Some(DeliveryStall::Microphone)
    );
    assert_eq!(error.kind(), std::io::ErrorKind::TimedOut);
    // A new recording must not inherit the preview high-water mark.
    let mut fresh = ClockProgress::default();
    let mut mic = EndpointStats::default();
    let mut buffer = studio_core::audio::ClockedInput::default();
    for i in 0..10 {
        mic.observe(&mut buffer, 10 + i * 480, &[[0.; 2]; 480], false);
        fresh
            .check_microphone([Some(5), mic.latest], now + Duration::from_millis(i * 900))
            .unwrap();
    }
    mic.observe(&mut buffer, 10 + 9 * 480, &[[0.; 2]; 480], false);
    assert_eq!(mic.rejected, 1);
    assert!(
        fresh
            .check_microphone([Some(5), mic.latest], now + Duration::from_millis(9100))
            .is_err()
    );
}

/// Earlier of the two final input dispatches and the worker's recent readings.
#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
pub(crate) type InterruptedDispatch = (
    std::time::Instant,
    Option<studio_platform::linux::audio::DispatchHistory>,
);

#[cfg(all(
    target_os = "linux",
    feature = "linux-pipewire",
    feature = "linux-codecs"
))]
pub(crate) struct RetryRead {
    pub(crate) slot: u32,
    pub(crate) released: [studio_core::audio::BlockCoverage; 2],
    pub(crate) mixed: Option<[studio_core::audio::BlockCoverage; 2]>,
}

#[cfg(all(
    target_os = "linux",
    feature = "linux-pipewire",
    feature = "linux-codecs"
))]
impl RetryRead {
    pub(crate) fn observe(&mut self, buffers: &[studio_core::audio::ClockedInput; 2], first: u64) {
        // A video interval may read several blocks. Only the first one
        // can match the positions observed at the previous handoff.
        self.mixed
            .get_or_insert_with(|| buffers.each_ref().map(|buffer| buffer.peek_coverage(first)));
    }
}

#[cfg(any(windows, all(target_os = "linux", feature = "linux-pipewire")))]
pub struct Inputs {
    #[cfg(all(
        target_os = "linux",
        feature = "linux-pipewire",
        feature = "linux-codecs"
    ))]
    pub(crate) retry_read: Option<RetryRead>,
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    devices: studio_platform::linux::audio::DualInput,
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    progress: [ClockProgress; 2],
    #[cfg(windows)]
    devices: [studio_platform::windows::audio::Input; 2],
    #[cfg(windows)]
    mic_progress: ClockProgress,
    buffers: [studio_core::audio::ClockedInput; 2],
    stats: [EndpointStats; 2],
    levels: Levels,
}

#[cfg(any(windows, all(target_os = "linux", feature = "linux-pipewire")))]
impl Drop for Inputs {
    fn drop(&mut self) {
        // Early exits bypass finish(), including a failed submission while
        // holding an already mixed interval. Never publish preview history.
        if self.levels.origin.is_some() && self.levels.control.frames() > 0 {
            self.levels.control.finish_audio(
                &self.buffers,
                Some(self.stats.each_ref().map(EndpointStats::timing)),
                self.levels.activity,
                self.levels.intervals,
                &self.levels.shared,
            );
        }
    }
}

#[cfg(any(windows, all(target_os = "linux", feature = "linux-pipewire")))]
impl Inputs {
    pub fn startup_error(&self, seconds: &str, sync_error: &str) -> std::io::Error {
        let ready = self.stats.each_ref().map(|s| s.latest.is_some());
        std::io::Error::new(
            std::io::ErrorKind::TimedOut,
            startup_message(ready, seconds, sync_error),
        )
    }

    #[cfg(windows)]
    pub fn shared_losses(&self) -> &studio_core::audio::SharedGaps {
        &self.levels.shared
    }

    pub fn finish(mut self, expected: u64) -> std::io::Result<AudioReport> {
        if self.levels.received.contains(&0) {
            return Err(std::io::Error::other(
                "no usable samples from one or more devices",
            ));
        }
        self.levels.control.finish_audio(
            &self.buffers,
            Some(self.stats.each_ref().map(EndpointStats::timing)),
            self.levels.activity,
            self.levels.intervals,
            &self.levels.shared,
        );
        Ok(AudioReport {
            expected,
            rates: self.buffers.each_ref().map(|b| b.rate_stats()),
            skips: self.buffers.each_ref().map(|b| b.first_skip()),
            gaps: self.buffers.each_ref().map(|b| b.gaps()),
            late: self.buffers.each_ref().map(|b| b.late_frames()),
            levels: std::mem::take(&mut self.levels),
            stats: std::mem::take(&mut self.stats),
        })
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub fn open(control: &crate::Control) -> std::io::Result<Self> {
        let devices = studio_platform::linux::audio::DualInput::open_with_capture_policy(
            control.microphone_pin().cloned(),
            control.audio_latency(),
            control.linux_quantum_lock(),
            control.short_audio_slice(),
        )?;
        control.opened_audio_cpus(devices.worker_cpus_at_open());
        Ok(Self {
            devices,
            progress: Default::default(),
            buffers: Default::default(),
            #[cfg(feature = "linux-codecs")]
            retry_read: None,
            stats: Default::default(),
            levels: Levels {
                control: control.clone(),
                ..Levels::default()
            },
        })
    }

    #[cfg(windows)]
    pub fn open(control: &crate::Control) -> std::io::Result<Self> {
        use studio_platform::windows::audio::{Endpoint, Input};
        let mut system = Input::open(Endpoint::System)?;
        let selected = match control.microphone_pin() {
            Some(pin) => Input::open_fixed_microphone(pin),
            None => Input::open(Endpoint::Microphone),
        };
        let mic = match selected {
            Ok(mic) => mic,
            Err(error) => {
                return studio_platform::after_capture_cleanup(Err(error), [system.stop()]);
            }
        };
        Ok(Self {
            devices: [system, mic],
            mic_progress: Default::default(),
            buffers: Default::default(),
            stats: Default::default(),
            levels: Levels {
                control: control.clone(),
                ..Levels::default()
            },
        })
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub(crate) fn trace_waits(&mut self) {
        self.devices.trace_waits();
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub(crate) fn enable_gap_trace(&mut self) {
        if let Some(watch) = self.levels.control.dispatch_watch() {
            self.devices.trace_scheduler_windows(watch);
        } else if self.levels.control.trace_recording_gaps() {
            self.devices.trace_scheduler_history();
        } else {
            self.devices.trace_scheduler();
        }
        if self.levels.control.trace_recording_gaps() {
            self.levels.tones = private_tones::Trace::private_graph();
            if std::env::var_os("RUSTSTUDIO_PRIVATE_RECORD_READS").as_deref() == Some("1".as_ref())
                && std::env::var_os("PIPEWIRE_REMOTE").as_deref() == Some("ruststudio-audio-test".as_ref())
            {
                self.levels.cut_reads = Some(std::array::from_fn(|_| Vec::with_capacity(2048)));
            }
        }
        self.levels.shared = studio_core::audio::SharedGaps::traced();
        self.levels.input_masks = Some(std::array::from_fn(|_| {
            studio_core::audio::SharedGaps::traced_input()
        }));
        let tone_tail = self.levels.tones.is_some()
            && std::env::var_os("RUSTSTUDIO_PRIVATE_GAP_TAIL").as_deref() == Some("1".as_ref());
        #[cfg(feature = "linux-wait-trace")]
        {
            self.stats[0].dispatch.numbered = numbered::Trace::private_graph();
            if self.stats[0]
                .dispatch
                .numbered
                .as_ref()
                .is_some_and(numbered::Trace::tracks_steps)
            {
                for stats in &mut self.stats {
                    stats.dispatch.steps = Some(numbered::Steps::new());
                }
            }
        }
        for stats in &mut self.stats {
            stats.dispatch.graph.enable_trace();
            stats.dispatch.rejected.get_or_insert_default();
            stats.dispatch.repeat_windows.enable_trace();
            if tone_tail {
                stats.dispatch.graph.enable_tone_tail();
            }
        }
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub(crate) fn observe_limited(&mut self, samples: &[studio_media::Stereo]) {
        if let Some(trace) = &mut self.levels.tones {
            trace.limited(samples);
        }
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub(crate) fn report_private_tones(&self) {
        if let Some(trace) = &self.levels.tones {
            let control = &self.levels.control;
            let submitted =
                u64::from(control.frames()) * u64::from(control.mode().ticks_per_frame());
            let mut out = std::io::stdout().lock();
            let _ = trace.write(&mut out, submitted);
            if let Some((span, _)) = self.levels.shared.longest_confirmed_wait() {
                let _ = trace.write_return(&mut out, span.end, submitted);
            }
        }
    }

    /// Keep the opened endpoints, discard all PCM, resampler history and
    /// coverage accumulated while monitoring the preview.
    pub fn reset_timeline(&mut self) {
        #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
        {
            self.devices.reset_timeline();
            self.progress = Default::default();
        }
        #[cfg(windows)]
        {
            self.mic_progress = Default::default();
        }
        self.buffers = Default::default();
        self.stats = Default::default();
        self.levels.control.reset_audio();
        self.levels = Levels {
            control: self.levels.control.clone(),
            ..Levels::default()
        };
        #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
        if self.levels.control.trace_recording_gaps() {
            self.enable_gap_trace();
        }
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub fn shutdown(&mut self) -> std::io::Result<()> {
        let result = self.stop_dispatch();
        if let Some(stop) = self.devices.dispatch_stopped_at() {
            self.levels.control.finish_last_deliveries(
                self.stats
                    .each_ref()
                    .map(|s| s.dispatch.graph.delivery_to_stop_ns(stop)),
            );
        }
        self.levels
            .control
            .finish_audio_cpus(self.devices.worker_cpus_at_stop());
        self.levels.control.finish_audio_worker_timing(
            self.devices.worker_timing(),
            self.devices.recording_timing(),
        );
        result
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    fn stop_dispatch(&mut self) -> std::io::Result<()> {
        self.devices.shutdown()
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub(crate) fn report_interrupted_deliveries(&mut self) -> Option<InterruptedDispatch> {
        // A broken diagnostics pipe must not veto sealing the accepted prefix.
        // Overflow can precede the first submitted picture or a common clock.
        if let Some(timing) = self.devices.overflow_timing() {
            use std::io::Write;
            let _ = writeln!(std::io::stderr().lock(), "{timing}");
        }
        let anchor = graph::interrupted_deliveries(
            &mut std::io::stdout().lock(),
            &self.stats,
            self.levels.origin,
            self.levels.control.frames(),
        )
        .ok()??;
        if let (Some(masks), Some(origin)) = (&self.levels.input_masks, self.levels.origin) {
            for (name, mask) in ["system", "microphone"].into_iter().zip(masks) {
                let (ranges, omitted) = mask.trace().unwrap();
                println!("{name} mix losses: unavailable");
                if omitted == 0 {
                    println!("{name} mix ranges: {} spans", ranges.len());
                    for gap in ranges {
                        println!(
                            "{name} mix range: {} for {} frames",
                            gap.start - origin,
                            gap.end - gap.start
                        );
                    }
                }
            }
        }
        if let Some(reads) = &self.levels.cut_reads {
            for (name, spans) in ["system", "microphone"].into_iter().zip(reads) {
                let mut total = 0;
                for &[at, expired, hole, pending] in spans {
                    total += expired + hole + pending;
                    println!("{name} recording loss: unchecked at {at}, {expired} expired, {hole} hole, {pending} pending");
                }
                if total > 0 {
                    println!("{name} recording refresh: unchecked {total} missing frames");
                }
            }
        }
        Some((anchor, self.devices.take_scheduler_history()))
    }

    #[cfg(all(
        target_os = "linux",
        feature = "linux-pipewire",
        feature = "linux-codecs"
    ))]
    pub(crate) fn unread_coverage(&self) -> Option<[studio_core::audio::BlockCoverage; 2]> {
        Some([
            self.buffers[0].unread_coverage()?,
            self.buffers[1].unread_coverage()?,
        ])
    }

    #[cfg(all(
        target_os = "linux",
        feature = "linux-pipewire",
        feature = "linux-codecs"
    ))]
    pub(crate) fn delivery_counts(&self) -> [(u64, u64); 2] {
        self.stats
            .each_ref()
            .map(|s| (s.stamps.packets, s.stamps.gaps))
    }

    #[cfg(all(test, target_os = "linux", feature = "linux-pipewire", feature = "linux-codecs"))]
    pub(crate) fn first_delivery_gaps(&self) -> [Option<std::ops::Range<u64>>; 2] {
        self.stats.each_ref().map(|s| s.stamps.first_gap.clone())
    }

    #[cfg(all(
        test,
        target_os = "linux",
        feature = "linux-pipewire",
        feature = "linux-codecs"
    ))]
    pub(crate) fn test_missing_mask(&self, first: u64) -> [u8; studio_core::audio::FRAMES] {
        let mut mask = [0; studio_core::audio::FRAMES];
        for (route, input) in self.buffers.iter().enumerate() {
            for offset in input.peek_coverage(first).missing_offsets() {
                mask[offset] |= 1 << route;
            }
        }
        mask
    }

    pub(crate) fn packet_starts(&self) -> [Option<u64>; 2] {
        self.stats.each_ref().map(|s| s.latest)
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub(crate) fn trace_video_poll(
        &mut self,
        poll: std::time::Instant,
        audio: u64,
        batch: Option<(u64, u64)>,
    ) {
        for stats in &mut self.stats {
            stats.dispatch.graph.video_poll(poll, audio, batch);
        }
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub(crate) fn trace_recovery_read(&mut self, first: u64, due: std::time::Instant) {
        let read = std::time::Instant::now();
        for stats in &mut self.stats {
            stats.dispatch.graph.recovery_read(first, due, read);
        }
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub(crate) fn accepted_packets(&self) -> [Option<AcceptedPacket>; 2] {
        self.stats.each_ref().map(|s| s.dispatch.accepted)
    }

    fn latest(&self) -> Option<u64> {
        match self.packet_starts() {
            [Some(system), Some(mic)] => Some(system.max(mic)),
            _ => None,
        }
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub fn poll(&mut self) -> std::io::Result<Option<u64>> {
        self.poll_until(None).map(|(latest, _)| latest)
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub fn poll_until(
        &mut self,
        deadline: Option<std::time::Instant>,
    ) -> std::io::Result<(Option<u64>, studio_platform::linux::audio::PollTiming)> {
        self.poll_observed(deadline, |_, _| {})
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub(crate) fn refresh_before_mix(
        &mut self,
        read: std::ops::Range<u64>,
    ) -> std::io::Result<Option<studio_platform::linux::audio::PollTiming>> {
        let plan = match Refresh::plan(
            &read,
            self.buffers.each_ref().map(|b| b.corrected_end()),
            self.stats.each_ref().map(|s| s.dispatch.accepted),
        ) {
            Ok(plan) => plan,
            Err(_) => {
                // A covered read can skip the queue entirely, even after
                // the selected microphone has disappeared.
                self.devices.check_worker_exit()?;
                return Ok(None);
            }
        };
        self.receive(None, Some((plan, &read)), |_, _| {})
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    fn poll_observed(
        &mut self,
        deadline: Option<std::time::Instant>,
        observe: impl FnMut(usize, &studio_platform::linux::audio::Packet<'_>),
    ) -> std::io::Result<(Option<u64>, studio_platform::linux::audio::PollTiming)> {
        let timing = self
            .receive(deadline, None, observe)?
            .expect("ordinary audio poll always exchanges");
        Ok((self.latest(), timing))
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    fn receive(
        &mut self,
        deadline: Option<std::time::Instant>,
        refresh: Option<(Refresh, &std::ops::Range<u64>)>,
        mut observe: impl FnMut(usize, &studio_platform::linux::audio::Packet<'_>),
    ) -> std::io::Result<Option<studio_platform::linux::audio::PollTiming>> {
        use std::time::Instant;
        use studio_platform::linux::audio::{Endpoint, Packet};
        let trace_empty = true;
        let mut restarts = [None; 2];
        let mut expected = refresh
            .as_ref()
            .map(|(plan, _)| plan.windows.each_ref().map(|w| Some(w.start)));
        let consume = |packet: Packet<'_>| {
            let i = match packet.endpoint {
                Endpoint::System => 0,
                Endpoint::Microphone => 1,
            };
            // Only the first packet per input may start a new sequence.
            // Preserve its native flag and exclude the skipped prefix from coverage.
            if let Some(next) = expected.as_mut().and_then(|ends| ends[i].take())
                && packet.first_sample > next
            {
                restarts[i] = Some(test_refresh::Restart {
                    first: packet.first_sample,
                    marked: packet.discontinuity,
                });
            }
            // Use one arrival instant for handoff and delivery. Diagnostic
            // processing between the two must not look like a late packet.
            let delivered = Instant::now();
            let frames = packet.samples.len() as u64;
            if self.stats[i]
                .stamps
                .previous
                .is_none_or(|(_, old, _)| old != frames)
            {
                self.levels.control.input_packet_frames(i, frames);
            }
            self.stats[i]
                .dispatch
                .observe(&packet, delivered, self.buffers[i].consumed_until());
            observe(i, &packet);
            let rejected = self.stats[i].rejected;
            self.stats[i].observe_at(
                &mut self.buffers[i],
                packet.first_sample,
                packet.samples,
                packet.discontinuity,
                delivered,
                packet.dequeued,
            );
            if let Some(trace) = &mut self.levels.tones {
                trace.packet(
                    i,
                    packet.first_sample,
                    packet.samples,
                    self.stats[i].rejected == rejected,
                );
            }
            if let Some(trace) = &mut self.levels.test_clock {
                trace.packet(i, &packet, delivered, self.stats[i].rejected == rejected);
            }
            if let Some(stamp) = self.stats[i].latest {
                self.progress[i].observe(stamp, Instant::now());
            }
        };
        let timing = if let Some((plan, read)) = refresh {
            use studio_platform::linux::audio::RefreshResult;
            let allowed = plan.restart_windows(read);
            let (result, _) = self.devices.try_poll_staggered_observed(
                plan.windows,
                plan.needed,
                allowed,
                trace_empty,
                consume,
            )?;
            {
                let traces = &mut self.levels.refresh;
                let (skip, deferred) = match result {
                    RefreshResult::Exchanged(timing) => (None, timing.deferred),
                    RefreshResult::Skipped(reason) => (Some(reason), None),
                };
                for (i, trace) in traces.iter_mut().enumerate() {
                    let end = plan.before[i];
                    if deferred == Some([Endpoint::System, Endpoint::Microphone][i]) {
                        trace.deferred(read, end);
                        continue;
                    }
                    trace.refreshed(
                        read,
                        end,
                        self.buffers[i].corrected_end().unwrap_or(end),
                        skip,
                        restarts[i],
                    );
                }
            }
            match result {
                RefreshResult::Exchanged(timing) => timing,
                RefreshResult::Skipped(_) => return Ok(None),
            }
        } else {
            self.devices.poll_timed_until(deadline, consume)?
        };
        check_pipewire_progress(&self.progress, Instant::now())?;
        Ok(Some(timing))
    }

    #[cfg(windows)]
    pub fn shutdown(&mut self) -> std::io::Result<()> {
        let [system, mic] = &mut self.devices;
        studio_platform::after_capture_cleanup(Ok(()), [mic.stop(), system.stop()])
    }

    #[cfg(windows)]
    fn drain_windows(&mut self) -> std::io::Result<()> {
        for (i, device) in self.devices.iter_mut().enumerate() {
            for _ in 0..32 {
                let Some(packet) = device.poll()? else { break };
                self.stats[i].observe(
                    &mut self.buffers[i],
                    packet.first_sample,
                    packet.samples,
                    packet.discontinuity,
                );
            }
        }
        Ok(())
    }

    #[cfg(windows)]
    pub fn poll_recording(&mut self) -> std::io::Result<Option<u64>> {
        self.drain_windows()?;
        self.mic_progress
            .recording_origin(self.packet_starts(), std::time::Instant::now())
    }

    #[cfg(windows)]
    pub fn poll(&mut self) -> std::io::Result<Option<u64>> {
        self.drain_windows()?;
        self.mic_progress
            .check_microphone(self.packet_starts(), std::time::Instant::now())?;
        Ok(self.latest())
    }

    pub fn mix(&mut self, first: u64) -> std::io::Result<studio_core::audio::MixBlock> {
        #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
        if self.stats[0].dispatch.graph.tracing() {
            let mut mix = self.sum_for_playout(first)?;
            studio_core::audio::limit(&mut mix);
            return Ok(mix);
        }
        self.levels.add(&mut self.buffers, first)
    }

    /// Leave lookahead untouched until playout selects the exact output interval.
    pub fn sum_for_playout(&mut self, first: u64) -> std::io::Result<studio_core::audio::MixBlock> {
        #[cfg(all(
            target_os = "linux",
            feature = "linux-pipewire",
            feature = "linux-codecs"
        ))]
        if let Some(read) = &mut self.retry_read {
            read.observe(&self.buffers, first);
        }
        #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
        if self.stats[0].dispatch.graph.tracing()
            || self.stats.iter().any(|s| s.dispatch.graph.pending_zero_read())
        {
            return self
                .levels
                .sum_observed(&mut self.buffers, first, |i, pcm, coverage| {
                    self.stats[i]
                        .dispatch
                        .graph
                        .observe_zero_read(first, pcm, coverage);
                    #[cfg(feature = "linux-wait-trace")]
                    if let Some(trace) = &mut self.stats[i].dispatch.numbered {
                        trace.observe_mix(first, pcm, coverage);
                    }
                });
        }
        self.levels.sum(&mut self.buffers, first)
    }

    #[cfg(windows)]
    pub fn received_microphone(&self) -> bool {
        self.levels.received[1] != 0
    }
}

#[cfg(any(
    windows,
    test,
    all(target_os = "macos", feature = "macos-capture"),
    all(target_os = "linux", feature = "linux-pipewire")
))]
fn late_summary(name: &str, late: studio_core::audio::LateFrames) -> String {
    format!(
        "{name} late after underrun: {} frames, behind cursor 1..=480 {}, 481..=2400 {}, 2401..=9600 {}",
        late.total(),
        late.within_10ms,
        late.through_50ms,
        late.through_200ms
    )
}

#[cfg(any(
    windows,
    test,
    all(target_os = "macos", feature = "macos-capture"),
    all(target_os = "linux", feature = "linux-pipewire")
))]
fn rate_summary(name: &str, stats: studio_core::audio::RateStats) -> String {
    let rate = match (stats.mean_ppm(), stats.min_ppm, stats.max_ppm) {
        (Some(mean), Some(low), Some(high)) => format!(
            "{} windows, {} input frames over {} ticks, mean {mean:+.2} ppm, min {low:+.2} ppm, max {high:+.2} ppm, outside correction limit {}",
            stats.windows, stats.input_frames, stats.elapsed_ticks, stats.outside_limit
        ),
        _ => "unavailable".to_owned(),
    };
    let resets = stats.resets;
    format!(
        "{name} clock: {rate}\n{name} clock coverage: {} accepted frames, {} measured, {} interrupted, {} pending\n{name} clock resets: {} marked, {} forward, {} overlap, {} phase",
        stats.accepted_frames(),
        stats.input_frames,
        stats.interrupted_frames,
        stats.pending_frames,
        resets.marked,
        resets.forward,
        resets.overlap,
        resets.phase
    )
}

#[cfg(any(test, all(target_os = "macos", feature = "macos-capture")))]
pub mod host_mix;

#[cfg(any(
    windows,
    test,
    all(target_os = "macos", feature = "macos-capture"),
    all(target_os = "linux", feature = "linux-pipewire")
))]
#[derive(Default)]
struct Levels {
    preview_runs: [crate::PreviewRun; 2],
    preview_joint: crate::PreviewRun,
    preview_initial: Option<crate::PreviewGapCounts>,
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    tones: Option<Box<private_tones::Trace>>,
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    test_clock: Option<test_clock::Clock>,
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    cut_reads: Option<[Vec<[u64; 4]>; 2]>,
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    refresh: [test_refresh::Trace; 2],
    control: crate::Control,
    origin: Option<u64>,
    sources: [studio_core::audio::Source; 2],
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    stereo_tail: [advice::StereoTail; 2],
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    single_side: [[u64; 2]; 2],
    activity: [crate::InputActivity; 2],
    silent_blocks: [u16; 2],
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    input_masks: Option<[studio_core::audio::SharedGaps; 2]>,
    intervals: crate::control::IntervalLoss,
    shared: studio_core::audio::SharedGaps,
    windows: [studio_core::audio::LossWindow; 2],
    received: [u64; 2],
    peaks: [f32; 2],
    master: f32,
}

#[cfg(any(
    windows,
    test,
    all(target_os = "macos", feature = "macos-capture"),
    all(target_os = "linux", feature = "linux-pipewire")
))]
impl Levels {
    #[cfg(any(windows, test, all(target_os = "linux", feature = "linux-pipewire")))]
    fn add(
        &mut self,
        buffers: &mut [studio_core::audio::ClockedInput; 2],
        first: u64,
    ) -> std::io::Result<studio_core::audio::MixBlock> {
        let mut mix = self.sum(buffers, first)?;
        studio_core::audio::limit(&mut mix);
        Ok(mix)
    }

    fn sum(
        &mut self,
        buffers: &mut [studio_core::audio::ClockedInput; 2],
        first: u64,
    ) -> std::io::Result<studio_core::audio::MixBlock> {
        self.sum_observed(buffers, first, |_, _, _| {})
    }

    fn sum_observed(
        &mut self,
        buffers: &mut [studio_core::audio::ClockedInput; 2],
        first: u64,
        mut observe: impl FnMut(
            usize,
            &studio_core::audio::MixBlock,
            &studio_core::audio::BlockCoverage,
        ),
    ) -> std::io::Result<studio_core::audio::MixBlock> {
        use studio_core::audio::FRAMES;
        use studio_media::{
            SAMPLE_RATE,
            frame::{AudioBlock, Layout, Timestamp},
        };
        let rate = std::num::NonZeroU32::new(SAMPLE_RATE).unwrap();
        let pts = Timestamp {
            ticks: first as i64,
            ticks_per_second: rate,
        };
        let origin = *self.origin.get_or_insert(first);
        #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
        if let Some(trace) = &mut self.tones {
            trace.freeze_native(first);
        }
        let end = first.saturating_sub(origin).saturating_add(FRAMES as u64);
        let mut mix = [[0.0; 2]; FRAMES];
        let mut system: Option<studio_core::audio::BlockCoverage> = None;
        let mut input_holes = [0_u16; 2];
        let mut inputs = [[[0.0; 2]; FRAMES]; 2];
        for (i, buffer) in buffers.iter_mut().enumerate() {
            #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
            let read = self.test_clock.as_ref().map(|_| std::time::Instant::now());
            let previous = buffer.gaps().holes;
            let coverage = buffer.read_coverage(first, &mut inputs[i]);
            let pcm = &inputs[i];
            input_holes[i] = (buffer.gaps().holes - previous) as u16;
            #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
            if let Some(trace) = &mut self.tones {
                trace.coverage(i, &coverage);
            }
            #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
            if let Some(reads) = &mut self.cut_reads {
                let (low, high) = coverage.retention_bounds();
                for gap in coverage.missing_ranges() {
                    let start = first + gap.start as u64;
                    let end = first + gap.end as u64;
                    let retained = low.clamp(start, end);
                    let pending = high.clamp(retained, end);
                    assert!(reads[i].len() < 2048);
                    reads[i].push([start-origin, retained-start, pending-retained, end-pending]);
                }
            }
            #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
            if let Some(masks) = &mut self.input_masks {
                // Intersect this source with itself to keep its missing ranges.
                masks[i].observe(&coverage, &coverage).unwrap();
            }
            #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
            if let Some(trace) = &mut self.test_clock {
                trace.reads[i].push((read.unwrap(), coverage.retention_bounds()));
            }
            observe(i, pcm, &coverage);
            let count = coverage.received();
            let recent = self.windows[i].observe(&coverage);
            self.control.record_recent_loss(i, recent, end);
            if self.control.waiting() {
                let run = &mut self.preview_runs[i];
                run.current = if count == FRAMES {
                    run.current + FRAMES as u64
                } else {
                    0
                };
                run.longest = run.longest.max(run.current);
            }
            self.control
                .audio_coverage(i, count, origin, &buffer.gaps());
            if let Some(system) = &system {
                let prior_holes = self.shared.totals().holes.holes;
                let shared = self
                    .shared
                    .observe_with_pcm(system, &coverage, &inputs)
                    .expect("same mix block");
                let holes = (self.shared.totals().holes.holes - prior_holes) as u16;
                self.intervals.observe(
                    first.checked_sub(origin),
                    self.control.mode().ticks_per_frame(),
                    [(FRAMES - system.received()) as u16, (FRAMES - count) as u16, shared as u16, holes, input_holes[0], input_holes[1]],
                    |n| {
                        let ([a, b], both) = system.prefix_losses(&coverage, n).expect("same mix block");
                        // Split the holes at the same video cut as the total losses.
                        // No need to inspect the class masks on a pure underrun.
                        let [joint, left, right] = if input_holes == [0, 0] {
                            [0; 3]
                        } else {
                            let classes = system
                                .prefix_transitions(&coverage, n)
                                .expect("same mix block");
                            [
                                classes[2][2],
                                classes[2].iter().sum(),
                                classes.iter().map(|row| row[2]).sum(),
                            ]
                        };
                        [a as u16, b as u16, both as u16, joint, left, right]
                    },
                );
                self.control.record_incomplete(origin, end, &self.shared);
                if shared != 0 {
                    self.control.add_both_missing(
                        shared,
                        origin,
                        self.shared.longest().expect("nonempty gap"),
                    );
                }
            } else {
                system = Some(coverage);
            }
            self.received[i] += count as u64;
            let block = if count > 0 {
                AudioBlock::new(first, pts, rate, Layout::Stereo, pcm.as_flattened())
            } else {
                None
            };
            let gain = self.control.gain(i);
            let meter = self.sources[i]
                .add(block, gain, &mut mix)
                .map_err(|err| {
                    self.intervals.invalidate();
                    std::io::Error::other(format!("input {i}: {err:?}"))
                })?;
            // Missing samples are zero-filled, so check coverage as well as
            // signal before suggesting changes to an enabled input.
            let silent = count == FRAMES && gain > 0.0 && meter.levels.peak == 0.0;
            #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
            if let Some(trace) = &mut self.tones {
                let state = private_tones::Activity::classify(count, gain, silent);
                trace.input(i, pcm, state);
            }
            if count < FRAMES {
                let band = match FRAMES - count {
                    1..=239 => 0,
                    240..=359 => 1,
                    360..=479 => 2,
                    _ => 3,
                };
                self.activity[i].missing_blocks[band] += 1;
            } else {
                let activity = &mut self.activity[i];
                if gain == 0.0 {
                    activity.muted_blocks += 1;
                } else if silent {
                    activity.silent_blocks += 1;
                } else {
                    activity.signal_blocks += 1;
                }
            }
            #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
            {
                let both = if count == FRAMES && gain > 0.0 && !silent {
                    let [left, right] =
                        [0, 1].map(|c| pcm.iter().any(|frame| frame[c] * gain != 0.0));
                    if left != right {
                        self.single_side[i][usize::from(right)] += 1;
                    }
                    left && right
                } else {
                    false
                };
                self.stereo_tail[i].observe(both);
            }
            self.silent_blocks[i] = if silent {
                self.silent_blocks[i].saturating_add(1)
            } else {
                0
            };
            self.control.set_silent(i, self.silent_blocks[i] >= 300);
            self.control.meter(i, meter.levels);
            self.peaks[i] = self.peaks[i].max(meter.levels.peak);
        }
        // Peaks from different inputs can cancel or occur at different times.
        // Measure the actual sum before the hard limit erases any overshoot.
        let peak = mix
            .as_flattened()
            .iter()
            .fold(0.0_f32, |p, s| p.max(s.abs()));
        self.control.meter_master(peak);
        // Current tails share an end, but each input may have reached its
        // longest run at a different time. Keep the maximum on the mixer so
        // a missed publication cannot hide a short-lived joint run.
        if self.control.waiting() {
            let current = self.preview_runs[0]
                .current
                .min(self.preview_runs[1].current);
            self.preview_joint.current = current;
            self.preview_joint.longest = self.preview_joint.longest.max(current);
            self.control.publish_preview_loss(
                end,
                self.preview_runs,
                self.preview_joint,
                self.shared.longest_breakdown(),
                &mut self.preview_initial,
            );
        }
        self.master = self.master.max(peak.min(1.0));
        Ok(mix)
    }
}

#[test]
fn aligned_probe_counts_real_samples_and_limits_the_mix() {
    use studio_core::audio::ClockedInput;
    let mut buffers = [ClockedInput::default(), ClockedInput::default()];
    buffers[0].push(100, &[[0.75; 2]; 480], false).unwrap();
    buffers[1].push(110, &[[0.5; 2]; 470], false).unwrap();
    let mut levels = Levels::default();
    levels.add(&mut buffers, 100).unwrap();
    levels.add(&mut buffers, 580).unwrap();
    assert_eq!(levels.origin, Some(100));
    assert_eq!(buffers[1].gaps().longest_start, Some(580));
    assert_eq!(levels.received, [480, 470]);
    assert_eq!(levels.control.missing_audio_frames(), [480, 490]);
    assert_eq!(levels.control.both_missing_frames(), 480);
    assert_eq!(levels.control.longest_shared_gap(), Some(480..960));
    levels.control.submitted(1);
    let report = levels.control.interrupted_mix().unwrap();
    assert!(report.contains("System audio 480 frames (10 ms), microphone 480 frames (10 ms)"));
    assert!(report.contains(
        "Interrupted input coverage: 960 mixed, 0 preroll, 490 incomplete, longest 480 from 480 at 48000 Hz"
    ));
    assert_eq!(
        levels.control.longest_audio_gaps(),
        [Some(480..960), Some(480..960)]
    );
    levels.control.reset_audio();
    assert_eq!(levels.control.both_missing_frames(), 0);
    assert_eq!(levels.control.longest_shared_gap(), None);
    assert_eq!(levels.peaks, [0.75, 0.5]);
    assert_eq!(levels.master, 1.0);
}

#[test]
fn alternating_input_loss_reaches_fifty_ms_without_a_shared_gap() {
    use studio_core::audio::ClockedInput;
    let mut inputs = [ClockedInput::default(), ClockedInput::default()];
    let mut levels = Levels::default();
    let remote = levels.control.clone();
    let origin = 1_u64 << 50;
    remote.set_volume([0, 0]);
    // Valid silent PCM on the microphone for 30 ms, then system for 20 ms.
    inputs[1].push(origin, &[[0.0; 2]; 1440], false).unwrap();
    inputs[0]
        .push(origin + 1440, &[[0.0; 2]; 1440], false)
        .unwrap();
    for block in 0..5 {
        levels.add(&mut inputs, origin + block * 480).unwrap();
        assert_eq!(remote.current_incomplete_frames(), (block + 1) * 480);
    }
    assert_eq!(remote.current_audio_gaps(), [0, 960]);
    assert_eq!(remote.missing_audio_frames(), [1440, 960]);
    assert_eq!(remote.longest_incomplete_gap(), Some(0..2400));
    assert_eq!(
        mix_gap_summary(
            remote.longest_incomplete_gap(),
            remote.longest_shared_gap(),
            Default::default(),
            Default::default()
        ),
        "Longest gap on one or both inputs: 2400 stereo frames from 0 at 48000 Hz\nLongest shared gap: none"
    );
    assert_eq!(remote.both_missing_frames(), 0);
    assert_eq!(remote.longest_shared_gap(), None);
    inputs[1]
        .push(origin + 2400, &[[0.0; 2]; 480], true)
        .unwrap();
    levels.add(&mut inputs, origin + 2400).unwrap();
    assert_eq!(remote.current_incomplete_frames(), 0);
    assert_eq!(remote.longest_incomplete_gap(), Some(0..2400));
    remote.submitted(1);
    assert!(remote.interrupted_mix().unwrap().ends_with(
        "Interrupted input coverage: 2880 mixed, 0 preroll, 2400 incomplete, longest 2400 from 0 at 48000 Hz"
    ));
    remote.reset_audio();
    assert!(remote.interrupted_mix().is_none());
    assert_eq!(remote.longest_incomplete_gap(), None);
}

#[test]
fn ongoing_loss_ends_on_valid_silent_pcm_even_while_muted() {
    use studio_core::audio::ClockedInput;
    let mut inputs = [ClockedInput::default(), ClockedInput::default()];
    let mut levels = Levels::default();
    let remote = levels.control.clone();
    remote.set_volume([0, 0]);
    inputs[0].push(0, &[[0.0; 2]; 239], false).unwrap();
    inputs[1].push(2399, &[[0.0; 2]; 481], false).unwrap();
    for block in 0..4 {
        levels.add(&mut inputs, block * 480).unwrap();
    }
    assert_eq!(remote.current_audio_gaps(), [1681, 1920]);
    levels.add(&mut inputs, 1920).unwrap();
    assert_eq!(remote.current_audio_gaps(), [2161, 0]);
    levels.add(&mut inputs, 2400).unwrap();
    assert_eq!(remote.current_audio_gaps(), [2641, 0]);
    assert_eq!(remote.current_incomplete_frames(), 2880);
    assert_eq!(remote.longest_incomplete_gap(), Some(0..2880));
    assert_eq!(remote.missing_audio_frames(), [2641, 2399]);
    assert_eq!(
        remote.longest_audio_gaps(),
        [Some(239..2880), Some(0..2399)]
    );
    remote.reset_audio();
    assert_eq!(remote.current_incomplete_frames(), 0);
    assert_eq!(remote.longest_incomplete_gap(), None);
    assert_eq!(remote.current_audio_gaps(), [0, 0]);
    assert_eq!(remote.longest_audio_gaps(), [None, None]);
}

#[test]
fn longest_loss_does_not_wrap_long_sessions_or_mix_time_origins() {
    let control = crate::Control::default();
    let origin = 1_u64 << 56;
    let eight_hours = 8 * 3600 * 48_000;
    for (offset, len, want) in [
        (eight_hours - 1, 1, Some(eight_hours - 1..eight_hours)),
        (1_u64 << 32, 1, None),
        (0, 1_u64 << 32, None),
    ] {
        let gaps = studio_core::audio::GapStats {
            longest_start: Some(origin + offset),
            longest_frames: len,
            ..Default::default()
        };
        control.audio_coverage(0, 479, origin, &gaps);
        assert_eq!(control.longest_audio_gaps(), [want, None]);
    }
}

#[test]
fn report_rejected_data_and_reset_clock_without_losing_previous_counters() {
    let mut stats = EndpointStats::default();
    let mut input = studio_core::audio::ClockedInput::default();
    let packet = [[0.25; 2]; 480];
    for i in 0..=100 {
        stats.observe(&mut input, 480 * i, &packet, false);
    }
    assert_eq!(stats.rate, Some(0.0));
    stats.observe(&mut input, 0, &packet, false);
    assert_eq!(stats.rejected, 1);
    assert_eq!(stats.latest, Some(48_000));
    stats.observe(&mut input, 48_480, &packet, true);
    assert_eq!(stats.rate, None);
    assert_eq!(stats.gaps, 1);
    stats.observe(&mut input, 50_000, &packet, false);
    assert_eq!(stats.resyncs, 2);
}

#[test]
fn first_corrected_gap_can_be_smaller_than_the_raw_jump_threshold() {
    let mut stats = EndpointStats::default();
    let mut input = studio_core::audio::ClockedInput::default();
    let packet = [[0.25; 2]; 480];
    stats.observe(&mut input, 0, &packet, false);
    stats.observe(&mut input, 505, &packet, true);
    stats.observe(&mut input, 1500, &packet, false);
    assert_eq!(stats.stamps.first_gap, Some(985..1500));
    assert_eq!(input.first_skip(), Some(480..505));
    let mut output = [[0.; 2]; 480];
    input.read(0, &mut output);
    input.read(480, &mut output);
    assert_eq!(input.gaps().first_start, Some(480));
    assert_eq!(input.gaps().holes, 25);
}

#[test]
fn startup_diagnostics_identify_the_missing_input() {
    let av = |ready| startup_message(ready, "five", "video timeout");
    assert!(av([true, false]).starts_with("no microphone packets within five seconds"));
    assert!(av([false, true]).starts_with("no system audio packets within five seconds"));
    assert!(av([false, false]).contains("both devices"));
    assert_eq!(av([true, true]), "video timeout");
    assert!(startup_message([true, false], "three", "").contains("within three seconds"));
}

#[test]
fn timestamp_diagnostics_compare_consecutive_packets_even_after_rejection() {
    let mut stats = EndpointStats::default();
    let mut input = studio_core::audio::ClockedInput::default();
    let data = [[0.0; 2]; 512];
    for first in [0, 1024, 1024, 1536, 1024, 1536, 1792, 4096] {
        stats.observe(&mut input, first, &data, false);
    }
    assert_eq!(stats.rejected, 3);
    assert_eq!(stats.stamps.packets, 8);
    assert_eq!(stats.stamps.gaps, 2);
    assert_eq!(stats.stamps.first_gap, Some(512..1024));
    assert_eq!(input.first_skip(), Some(512..1024));
    assert_eq!(stats.stamps.widest, 1792);
    assert_eq!(stats.stamps.widest_start, Some(2304));
    assert_eq!(stats.stamps.repeated, 1);
    assert_eq!(stats.stamps.backwards, 1);
    assert_eq!(stats.stamps.overlaps, 1);
}

#[test]
fn raw_packet_sizes_include_rejected_data_but_not_clock_coverage() {
    let mut stats = EndpointStats::default();
    let mut input = studio_core::audio::ClockedInput::default();
    for (start, length) in [(0, 512), (512, 512), (512, 128), (1024, 960), (1984, 960)] {
        stats.observe(&mut input, start, &[[0.0; 2]; 960][..length], false);
    }
    assert_eq!(
        (stats.shortest, stats.longest, stats.size_changes),
        (128, 960, 2)
    );
    assert_eq!((stats.raw_frames, stats.rejected_frames), (3072, 128));
    assert_eq!(
        stats.raw_frames - stats.rejected_frames,
        input.rate_stats().accepted_frames()
    );
    let mut fresh = EndpointStats::default();
    fresh.observe(
        &mut studio_core::audio::ClockedInput::default(),
        0,
        &[[0.0; 2]; 256],
        true,
    );
    assert_eq!(
        (fresh.shortest, fresh.longest, fresh.size_changes),
        (256, 256, 0)
    );
}

#[test]
fn input_stamp_tolerance_uses_the_previous_packet_length() {
    let mut stamps = InputStamps::default();
    let now = std::time::Instant::now();
    stamps.observe(0, 480, now);
    stamps.observe(576, 960, now);
    stamps.observe(1440, 256, now);
    assert_eq!(stamps.gaps, 0);
    assert_eq!(stamps.overlaps, 0);
    stamps.observe(1793, 480, now);
    stamps.observe(2176, 480, now);
    assert_eq!(stamps.gaps, 1);
    assert_eq!(stamps.overlaps, 1);
    stamps.observe(2753, 480, now);
    assert_eq!(stamps.gaps, 2);
    assert_eq!(stamps.widest_start, Some(1696));
    assert_eq!(stamps.widest, 97);
}

#[test]
fn master_clip_hold_follows_the_actual_sum_and_resets_with_preview() {
    use studio_core::audio::{ClockedInput, FRAMES};
    let mut inputs = [ClockedInput::default(), ClockedInput::default()];
    let mut levels = Levels::default();
    let signal = levels.control.clone();
    let mut first = 0;
    let mut read = |left: f32, right: f32| {
        // Only the final right-channel sample can exceed full scale.
        let mut mic = [[-left, 0.0]; FRAMES];
        mic[FRAMES - 1][1] = right;
        inputs[0].push(first, &[[left; 2]; FRAMES], false).unwrap();
        inputs[1].push(first, &mic, false).unwrap();
        let mix = levels.add(&mut inputs, first).unwrap();
        first += FRAMES as u64;
        mix[FRAMES - 1][1]
    };
    assert_eq!(read(0.75, 0.25), 1.0);
    assert_eq!(read(-0.75, 0.75), 0.0);
    signal.set_volume([100, 0]);
    assert_eq!(read(0.75, 0.75), 0.75);
    assert!(!signal.mix_clipped());
    signal.set_volume([100, 100]);
    assert_eq!(read(0.75, 0.75), 1.0);
    assert!(signal.mix_clipped());
    read(0.25, 0.25);
    assert_eq!(read(-0.75, -0.75), -1.0);
    for _ in 0..99 {
        read(0.25, 0.25);
        assert!(signal.mix_clipped());
    }
    read(0.25, 0.25);
    assert!(!signal.mix_clipped());
    read(-0.75, -0.75);
    assert!(signal.mix_clipped());
    assert_eq!(levels.master, 1.0);
    signal.reset_audio();
    assert!(!signal.mix_clipped());
}

#[test]
fn volume_and_mute_change_at_mix_boundaries_without_losing_coverage() {
    use studio_core::audio::ClockedInput;
    let mut inputs = [ClockedInput::default(), ClockedInput::default()];
    inputs[0].push(0, &[[0.5; 2]; 1920], false).unwrap();
    inputs[1].push(0, &[[0.25; 2]; 1920], false).unwrap();
    let mut levels = Levels::default();
    let remote = levels.control.clone();
    let mut read = |first, expected| {
        let mix = levels.add(&mut inputs, first).unwrap();
        assert!(mix.iter().all(|pair| *pair == [expected; 2]));
    };
    read(0, 0.75);
    remote.set_volume([50, 0]);
    read(480, 0.25);
    assert_eq!(remote.take_peaks(), [0.5, 0.25]);
    assert_eq!(remote.take_peaks(), [0.0, 0.0]);
    remote.set_volume([0, 255]);
    read(960, 0.25);
    assert_eq!(remote.take_peaks(), [0.0, 0.25]);
    remote.set_volume([0, 0]);
    read(1440, 0.0);
    assert_eq!(remote.take_peaks(), [0.0; 2]);
    assert_eq!(levels.received, [1920, 1920]);
}

#[test]
fn coverage_ignores_valid_silence_and_resets_when_monitoring_ends() {
    use studio_core::audio::{ClockedInput, FRAMES};
    let mut inputs = [ClockedInput::default(), ClockedInput::default()];
    let mut levels = Levels::default();
    let reader = levels.control.clone();
    reader.set_volume([0, 100]);
    inputs[0].push(0, &[[0.5; 2]; FRAMES], false).unwrap();
    inputs[1].push(0, &[[0.0; 2]; FRAMES], false).unwrap();
    levels.add(&mut inputs, 0).unwrap();
    assert_eq!(reader.missing_audio_frames(), [0; 2]);
    inputs[1].push(484, &[[0.25; 2]; FRAMES - 4], true).unwrap();
    levels.add(&mut inputs, 480).unwrap();
    assert_eq!(reader.missing_audio_frames(), [480, 4]);
    assert_eq!(reader.take_peaks(), [0.0, 0.25]);
    assert_eq!(reader.missing_audio_frames(), [480, 4]);
    levels.control.reset_audio();
    assert_eq!(reader.missing_audio_frames(), [0; 2]);
    assert_eq!(reader.gain(0), 0.0);
    levels.add(&mut inputs, 960).unwrap();
    assert_eq!(reader.missing_audio_frames(), [480, 480]);
}

#[test]
fn rms_is_post_gain_stereo_and_independent_of_peak_hold() {
    use studio_core::audio::{ClockedInput, FRAMES};
    let mut inputs = [ClockedInput::default(), ClockedInput::default()];
    let mut levels = Levels::default();
    let signal = levels.control.clone();
    signal.set_volume([50, 0]);
    inputs[0].push(0, &[[1.0, 0.0]; FRAMES], false).unwrap();
    inputs[1].push(0, &[[1.0; 2]; FRAMES], false).unwrap();
    levels.add(&mut inputs, 0).unwrap();
    let expected = [(0.125_f32).sqrt(), 0.0];
    assert_eq!(signal.rms(), expected);
    assert_eq!(signal.take_peaks(), [0.5, 0.0]);
    assert_eq!(signal.rms(), expected);
    levels.add(&mut inputs, 480).unwrap();
    assert_eq!(signal.rms(), [0.0; 2]);
    inputs[0].push(960, &[[0.5; 2]; FRAMES], false).unwrap();
    levels.add(&mut inputs, 960).unwrap();
    assert_eq!(signal.rms(), [0.25, 0.0]);
    signal.reset_audio();
    assert_eq!(signal.rms(), [0.0; 2]);
}

#[test]
fn incomplete_mix_blocks_ignore_gain_and_keep_exact_band_edges() {
    use studio_core::audio::{ClockedInput, FRAMES};
    let pcm = [[0.0; 2]; FRAMES];
    for (loss, band) in [(1, 0), (239, 0), (240, 1), (359, 1), (360, 2), (479, 2), (480, 3)] {
        let mut inputs = [ClockedInput::default(), ClockedInput::default()];
        let mut levels = Levels::default();
        levels.control.set_volume([0, 100]);
        if loss < FRAMES {
            inputs[0].push(0, &pcm[..FRAMES - loss], false).unwrap();
        }
        inputs[1].push(0, &pcm, false).unwrap();
        levels.add(&mut inputs, 0).unwrap();
        let mut expected = [0; 4];
        expected[band] = 1;
        assert_eq!(levels.activity[0].missing_blocks, expected);
        assert_eq!(levels.activity[0].muted_blocks, 0);
        assert_eq!(levels.activity[1].missing_blocks, [0; 4]);
        assert_eq!(levels.activity[1].silent_blocks, 1);
    }
}

#[test]
fn complete_block_activity_does_not_classify_zero_filled_samples_as_silence_or_mute() {
    use studio_core::audio::{ClockedInput, FRAMES};
    let mut inputs = [ClockedInput::default(), ClockedInput::default()];
    let mut levels = Levels::default();
    levels.control.set_volume([0, 100]);
    for input in &mut inputs {
        input.push(0, &[[0.5; 2]; FRAMES], false).unwrap();
        input
            .push(FRAMES as u64, &[[0.0; 2]; FRAMES - 1], false)
            .unwrap();
    }
    for i in 0..3 {
        levels.add(&mut inputs, i * FRAMES as u64).unwrap();
    }
    assert_eq!(levels.control.missing_audio_frames(), [481; 2]);
    assert_eq!(
        levels.activity[0],
        crate::InputActivity {
            muted_blocks: 1,
            missing_blocks: [1, 0, 0, 1],
            ..Default::default()
        }
    );
    assert_eq!(
        levels.activity[1],
        crate::InputActivity {
            signal_blocks: 1,
            missing_blocks: [1, 0, 0, 1],
            ..Default::default()
        }
    );
}

#[test]
fn silence_requires_three_seconds_of_valid_enabled_pcm_and_clears_on_signal() {
    use studio_core::audio::{ClockedInput, FRAMES};
    let mut inputs = [ClockedInput::default(), ClockedInput::default()];
    let mut levels = Levels::default();
    let signal = levels.control.clone();
    signal.set_volume([100, 0]);
    for i in 0..=301 {
        let first = i * FRAMES as u64;
        let mut pcm = [[0.0; 2]; FRAMES];
        if i == 301 {
            pcm[FRAMES - 1][1] = 0.001;
        }
        for input in &mut inputs {
            input.push(first, &pcm, false).unwrap();
        }
        levels.add(&mut inputs, first).unwrap();
        assert_eq!(signal.silent_inputs(), [(299..=300).contains(&i), false]);
    }
    assert_eq!(signal.missing_audio_frames(), [0; 2]);
    signal.set_volume([100, 100]);
    for i in 302..=602 {
        let first = i * FRAMES as u64;
        let pcm = [[0.0; 2]; FRAMES];
        inputs[0]
            .push(
                first,
                &pcm[..if i == 602 { FRAMES - 1 } else { FRAMES }],
                false,
            )
            .unwrap();
        inputs[1].push(first, &pcm, false).unwrap();
        levels.add(&mut inputs, first).unwrap();
    }
    assert_eq!(signal.missing_audio_frames(), [1, 0]);
    assert_eq!(signal.silent_inputs(), [false, true]);
    levels.control.finish_audio(&inputs, None, levels.activity, levels.intervals, &levels.shared);
    let [system, mic] = signal
        .input_diagnostics()
        .unwrap()
        .map(|input| input.activity);
    // One right-channel signal, 601 silent blocks and one partial block.
    assert_eq!(
        system,
        crate::InputActivity {
            signal_blocks: 1,
            missing_blocks: [1, 0, 0, 0],
            silent_blocks: 601,
            muted_blocks: 0,
        }
    );
    assert_eq!(
        mic,
        crate::InputActivity {
            signal_blocks: 0,
            silent_blocks: 301,
            missing_blocks: [0; 4],
            muted_blocks: 302,
        }
    );
    assert!(signal.next_attempt().input_diagnostics().is_none());
    signal.reset_audio();
    assert!(signal.input_diagnostics().is_none());
    assert_eq!(signal.silent_inputs(), [false; 2]);
}

#[test]
fn delivery_lateness_is_independent_of_raw_timestamp_gaps() {
    use std::time::{Duration, Instant};
    let mut stats = InputStamps::default();
    let start = Instant::now();
    stats.observe(0, 480, start);
    // At the exact tolerance, then a slow delivery with contiguous PTS.
    stats.observe(480, 960, start + Duration::from_millis(12));
    assert_eq!(stats.late, 0);
    stats.observe(1440, 480, start + Duration::from_millis(42));
    assert_eq!((stats.late, stats.gaps, stats.late_gaps), (1, 0, 0));
    // Queued packets arrive together despite a gap on the device timeline.
    stats.observe(2400, 480, start + Duration::from_millis(42));
    assert_eq!((stats.late, stats.gaps, stats.late_gaps), (1, 1, 0));
    stats.observe(3360, 480, start + Duration::from_millis(62));
    stats.observe(3360, 480, start + Duration::from_millis(122));
    assert_eq!((stats.late, stats.gaps, stats.late_gaps), (3, 2, 1));
    assert_eq!(stats.max_excess, Duration::from_millis(50));
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
#[test]
fn audio_handoff_is_distinct_from_dequeue_lateness() {
    use std::time::{Duration, Instant};
    use studio_platform::linux::audio::{Endpoint, Packet};
    let start = Instant::now();
    let mut dispatch = Dispatch::default();
    let mut delivered = InputStamps::default();
    for (sample, ms, available) in [(0, 0, 1), (480, 10, 0), (1440, 30, 0)] {
        let packet = Packet {
            header: Default::default(),
            queue: Default::default(),
            matches_native: None,
            order: None,
            graph: Default::default(),
            first_sample: sample,
            endpoint: Endpoint::System,
            samples: &[[0.0; 2]; 480],
            discontinuity: false,
            reasons: Default::default(),
            empty_span: Default::default(),
            dequeued: start + Duration::from_millis(ms),
            requeued: start + Duration::from_millis(ms) + Duration::from_micros(3),
            dispatch: start + Duration::from_millis(ms) + Duration::from_micros(5),
            scheduler: None,
            available,
        };
        // Delay the second delivery without delaying its dequeue.
        let now = start + Duration::from_millis(if sample == 0 { 35 } else { 50 });
        dispatch.observe(&packet, now, 0);
        dispatch.native.observe(sample, 480, packet.dequeued);
        delivered.observe(sample, 480, now);
    }
    assert_eq!(dispatch.native.late_gaps, 1);
    assert_eq!(dispatch.native.max_excess, Duration::from_millis(10));
    assert_eq!(delivered.late_gaps, 0);
    assert_eq!(dispatch.longest, Duration::from_millis(40));
    assert_eq!((dispatch.backlog, dispatch.peak_available), (1, 1));
    let stats = EndpointStats {
        dispatch,
        stamps: delivered,
        ..Default::default()
    };
    assert_eq!(
        stats.timing().dequeue,
        Some(crate::DequeueTiming {
            packets: 3,
            late: 1,
            late_with_gap: 1,
            delivery_late: 1,
            delivery_late_with_gap: 0,
            max_excess: Duration::from_millis(10),
            max_handoff: Duration::from_millis(40),
            backlog_packets: 1,
            peak_buffers: 1,
            rejected_repeat_after_gap: 0,
            first_repeat: None,
            first_repeat_timing: None,
        })
    );
}

#[test]
fn interrupted_holes_only_count_the_confirmed_segment_before_retry() {
    use std::num::NonZeroU32;
    use studio_core::audio::{ClockedInput, FRAMES};
    use studio_core::recording::RecordingSession;
    use studio_media::codec::Track;

    let root = tempfile::tempdir().unwrap();
    let mut session =
        RecordingSession::segmented(&root.path().join("take"), NonZeroU32::MIN).unwrap();
    let mut levels = Levels::default();
    let control = levels.control.clone();
    let lead = crate::recording_lead_frames(control.mode());
    let mut inputs = [ClockedInput::default(), ClockedInput::default()];
    control.set_volume([0, 0]);
    for block in 0..110 {
        let first = block * FRAMES as u64;
        // An early underrun and a buffered hole crossing the cut must
        // remain distinct, even when both inputs are muted.
        for input in &mut inputs {
            if block == 96 {
                input.push(48_480, &[[0.; 2]; FRAMES], true).unwrap();
            } else if !matches!(block, 10 | 97..=101) {
                input.push(first, &[[0.; 2]; FRAMES], true).unwrap();
            }
        }
        levels.add(&mut inputs, first).unwrap();
    }
    control.submitted(33 - lead);
    control.finish_audio(
        &inputs,
        None,
        levels.activity,
        levels.intervals,
        &levels.shared,
    );
    assert_eq!(control.both_missing_frames(), 2880);
    assert_eq!(control.shared_buffer_holes(), Some(2400));
    let paired = control.shared_read_summary().unwrap();
    assert!(paired.contains("Both had buffer gaps  ·  2400 frames"));
    assert!(paired.contains("Both waiting for input  ·  480 frames"));
    assert!(control.interrupted_mix().unwrap().contains(&paired));
    assert_eq!(control.published_shared_buffer_holes(), None);
    assert_eq!(control.published_input_buffer_holes(), None);
    let report = || control.interrupted_mix().unwrap();
    assert!(report().contains("System buffer gaps (stereo frames): 2400 measured, saved amount unknown"));
    assert!(report().contains("Microphone buffer gaps (stereo frames): 2400 measured, saved amount unknown"));
    control.track_publication(session.progress()).unwrap();
    assert_eq!(control.published_shared_buffer_holes(), Some(0));
    assert_eq!(control.published_input_buffer_holes(), Some([0; 2]));
    assert!(report().contains("0 in published MP4s, 2400 outside"));

    session
        .header(&[0, 0, 1, 0x67, 66, 0, 31, 0, 0, 1, 0x68, 0x80])
        .unwrap();
    let mut audio = 0;
    for i in 0..33 {
        let pts = i * 1600;
        session
            .push(Track::Video, pts, vec![0, 0, 1, 0x65, 1])
            .unwrap();
        while audio < pts + 1600 {
            session.push(Track::Audio, audio, vec![1]).unwrap();
            audio += 1024;
        }
    }
    let inside = 1920 - u64::from(lead) * 1600;
    assert_eq!(control.published_shared_buffer_holes(), Some(inside));
    assert_eq!(control.published_input_buffer_holes(), Some([inside; 2]));
    for name in ["System", "Microphone"] {
        assert!(report().contains(&format!(
            "{name} buffer gaps (stereo frames): {inside} in published MP4s, {} outside",
            2400 - inside
        )));
    }
    assert!(report().contains(&format!(
        "Simultaneous buffer gaps (stereo frames): {inside} in published MP4s, {} outside",
        2400 - inside
    )));
    // Record one isolated microphone hole. With a shifted start the
    // confirmed file ends 120 frames into the 480-frame gap. Repeat
    // beyond the history of unconfirmed pictures.
    for blocks in [110, 330] {
        let mut levels = Levels::default();
        let current = levels.control.clone();
        let mut inputs = [ClockedInput::default(), ClockedInput::default()];
        for block in 0..blocks {
            let first = block * FRAMES as u64;
            inputs[0].push(first, &[[0.; 2]; FRAMES], true).unwrap();
            if block != 101 {
                let next = if block == 100 { 48_480 } else { first };
                inputs[1].push(next, &[[0.; 2]; FRAMES], true).unwrap();
            }
            levels.add(&mut inputs, first).unwrap();
        }
        current.submitted(33 - lead);
        current.set_mix_preroll(120 + u64::from(lead) * 1600);
        current.finish_audio(
            &inputs,
            None,
            levels.activity,
            levels.intervals,
            &levels.shared,
        );
        assert_eq!(current.published_input_buffer_holes(), None);
        current.track_publication(session.progress()).unwrap();
        assert_eq!(current.published_input_buffer_holes(), Some([0, 120]));
        assert!(current.interrupted_mix().unwrap().contains(
            "Microphone buffer gaps (stereo frames): 120 in published MP4s, 360 outside"
        ));
        if blocks == 330 {
            current.set_mix_preroll(0);
            assert_eq!(current.published_input_buffer_holes(), Some([0, 0]));
        }
    }
    // The earlier example includes a separate underrun. A shifted cut
    // alone cannot resolve how many of its holes are in the file.
    control.set_mix_preroll(120);
    assert_eq!(control.published_input_buffer_holes(), None);
    let retry = control.next_attempt();
    assert_eq!(retry.shared_buffer_holes(), None);
    assert_eq!(retry.shared_read_summary(), None);
    assert_eq!(retry.published_shared_buffer_holes(), None);
    assert_eq!(retry.published_input_buffer_holes(), None);
    assert_eq!(retry.interrupted_mix(), None);
}

#[test]
fn input_holes_split_independently_from_pending_frames_at_the_video_cut() {
    use studio_core::audio::ClockedInput;

    let mut levels = Levels::default();
    let mut inputs = [ClockedInput::default(), ClockedInput::default()];
    // Both inputs have a hole at 1440. Only the system hole crosses 1600.
    // At 1780 both inputs are waiting for the next packet.
    for (input, next) in inputs.iter_mut().zip([1680, 1560]) {
        input.push(0, &[[0.0; 2]; 1440], false).unwrap();
        input.push(next, &[[0.0; 2]; 100], true).unwrap();
    }
    for start in [0, 480, 960, 1440] {
        levels.add(&mut inputs, start).unwrap();
    }
    let step = levels.control.mode().ticks_per_frame();
    levels.control.finish_audio(
        &inputs,
        None,
        levels.activity,
        levels.intervals,
        &levels.shared,
    );
    let summary = levels.control.shared_read_summary().unwrap();
    assert_eq!(summary, concat!(
        "Both inputs missing at mix time  ·  280 stereo frames before volume\n",
        "Both had buffer gaps  ·  120 frames\n",
        "System audio buffer gap, microphone waiting for input  ·  20 frames\n",
        "Both waiting for input  ·  140 frames"
    ));
    // The microphone is pending for the last 20 frames of the system hole.
    assert_eq!(
        levels.intervals.outside(1920, 0..1600, step),
        Some([220, 260, 160, 0, 80, 0])
    );
}

#[test]
fn shared_holes_are_split_at_a_video_cut_inside_a_mixed_loss_block() {
    use studio_core::audio::ClockedInput;

    let mut levels = Levels::default();
    let mut inputs = [ClockedInput::default(), ClockedInput::default()];
    for input in &mut inputs {
        input.push(0, &[[0.0; 2]; 1440], false).unwrap();
        input.push(1700, &[[0.0; 2]; 100], true).unwrap();
    }
    for start in [0, 480, 960, 1440] {
        levels.add(&mut inputs, start).unwrap();
    }
    // Of the 380 positions missing from both inputs, 260 are
    // holes and 120 are waiting for input. The cut saves 160 holes.
    assert_eq!(levels.shared.totals().holes.holes, 260);
    let step = levels.control.mode().ticks_per_frame();
    assert_eq!(
        levels.intervals.outside(1920, 0..1600, step),
        Some([220, 220, 220, 100, 100, 100])
    );
    assert_eq!(levels.intervals.outside(1920, 0..1599, step), None);
}

#[test]
fn shared_gap_uses_actual_overlap_instead_of_the_individual_maxima() {
    use studio_core::audio::{ClockedInput, FRAMES};
    let mut inputs = [ClockedInput::default(), ClockedInput::default()];
    let mut levels = Levels::default();
    let reader = levels.control.clone();
    reader.set_volume([0, 0]);
    assert_eq!(reader.longest_shared_gap(), None);
    // Two separate 20 ms outages and a common 10 ms outage.
    for block in 0..7 {
        let first = 500_000 + block * FRAMES as u64;
        for (i, input) in inputs.iter_mut().enumerate() {
            if block != 3 && ((i == 0 && block >= 2) || (i == 1 && block < 5)) {
                input.push(first, &[[0.0; 2]; FRAMES], true).unwrap();
            }
        }
        levels.add(&mut inputs, first).unwrap();
    }
    assert_eq!(reader.both_missing_frames(), 480);
    assert_eq!(reader.longest_shared_gap(), Some(1440..1920));
    assert_eq!(
        reader.longest_audio_gaps(),
        [Some(0..960), Some(2400..3360)]
    );
}

#[test]
fn last_second_counts_missing_pcm_before_gain_and_expires_independently_of_totals() {
    use studio_core::audio::{ClockedInput, FRAMES, RecentLoss};
    let mut inputs = [ClockedInput::default(), ClockedInput::default()];
    let mut levels = Levels::default();
    let remote = levels.control.clone();
    remote.set_volume([0, 100]);
    let silent = [[0.0; 2]; FRAMES];
    for block in 0..106 {
        let first = block * FRAMES as u64;
        if block != 1 && block != 4 {
            inputs[0].push(first, &silent, false).unwrap();
        }
        inputs[1].push(first, &silent, false).unwrap();
        levels.add(&mut inputs, first).unwrap();
        let runs = match block {
            0 | 104.. => 0,
            1..=3 | 101..=103 => 1,
            _ => 2,
        };
        assert_eq!(
            remote.recent_audio_loss(),
            [
                RecentLoss {
                    frames: runs * 480,
                    runs
                },
                RecentLoss::default()
            ],
            "block {block}"
        );
        if block == 5 {
            assert_eq!(remote.current_audio_gaps(), [0; 2]);
            assert_eq!(
                remote.next_attempt().recent_audio_loss(),
                [RecentLoss::default(); 2]
            );
        }
    }
    assert_eq!(remote.missing_audio_frames(), [960, 0]);
    assert_eq!(
        remote.peak_audio_dropouts(),
        [
            Some(crate::DropoutWindow {
                range: 0..2400,
                loss: RecentLoss {
                    frames: 960,
                    runs: 2
                },
            }),
            None
        ]
    );
    assert_eq!(remote.next_attempt().peak_audio_dropouts(), [None, None]);
    levels.add(&mut inputs, 106 * FRAMES as u64).unwrap();
    assert_eq!(
        remote.recent_audio_loss(),
        [RecentLoss {
            frames: 480,
            runs: 1
        }; 2]
    );
    remote.reset_audio();
    assert_eq!(remote.peak_audio_dropouts(), [None, None]);
    assert_eq!(remote.recent_audio_loss(), [RecentLoss::default(); 2]);
}

#[test]
fn delayed_audio_counts_only_positions_that_were_silent_due_to_underrun() {
    let mut levels = Levels::default();
    let mut inputs = std::array::from_fn(|_| studio_core::audio::ClockedInput::default());
    for n in 0..6 {
        let block = levels.add(&mut inputs, n * 480).unwrap();
        assert_eq!(block, [[0.; 2]; 480]);
    }
    inputs[0].push(101, &[[0.25; 2]; 3000], false).unwrap();
    assert_eq!(
        late_summary("system", inputs[0].late_frames()),
        "system late after underrun: 2779 frames, behind cursor 1..=480 480, 481..=2400 1920, 2401..=9600 379"
    );
    assert_eq!(inputs[1].late_frames().total(), 0);
    assert_eq!(levels.control.missing_audio_frames(), [2880, 2880]);
}

#[test]
fn snapshot_only_finished_inputs_and_clear_old_timeline_before_recording() {
    let mut levels = Levels::default();
    let watcher = levels.control.clone();
    let mut inputs = std::array::from_fn(|_| studio_core::audio::ClockedInput::default());
    inputs[0].push(0, &[[0.; 2]; 480], false).unwrap();
    inputs[1].push(200, &[[0.; 2]; 200], false).unwrap();
    levels.add(&mut inputs, 0).unwrap();
    inputs[1].push(400, &[[0.; 2]; 480], false).unwrap();
    assert!(watcher.input_diagnostics().is_none());
    levels.control.finish_audio(&inputs, None, levels.activity, levels.intervals, &levels.shared);
    let [system, mic] = watcher.input_diagnostics().unwrap();
    assert_eq!(system.timing, None);
    assert_eq!(system.gaps, Default::default());
    assert_eq!(system.clock.accepted_frames(), 480);
    assert_eq!(mic.gaps.holes, 200);
    assert_eq!(mic.gaps.underrun, 80);
    assert_eq!(mic.late.within_10ms, 80);
    assert_eq!(mic.clock.accepted_frames(), 680);
    watcher.submitted(1);
    assert!(watcher.interrupted_mix().unwrap().contains(
        "Microphone loss in frames: expired 0, holes 200, underrun 80 (80 arrived late)"
    ));
    assert!(watcher.next_attempt().input_diagnostics().is_none());
    levels.control.reset_audio();
    assert!(watcher.input_diagnostics().is_none());
}

#[test]
fn finalized_mix_returns_survive_a_worker_exit_but_not_a_retry() {
    use studio_core::audio::{ClockedInput, FRAMES};

    let mut levels = Levels::default();
    let control = levels.control.clone();
    let mut inputs = [ClockedInput::default(), ClockedInput::default()];
    for i in 0..5 {
        let first = 90_000 + i * FRAMES as u64;
        inputs[0].push(first, &[[0.; 2]; FRAMES], true).unwrap();
        if i != 1 && i != 4 {
            inputs[1].push(first, &[[0.; 2]; FRAMES], true).unwrap();
        }
        levels.add(&mut inputs, first).unwrap();
    }
    assert!(control.mix_interruption_report().is_none());
    control.finish_audio(
        &inputs,
        None,
        levels.activity,
        levels.intervals,
        &levels.shared,
    );
    assert!(control.mix_interruption_report().is_none());
    control.submitted(1);
    let line = control.mix_interruption_report().unwrap();
    assert!(line.contains("2 started, 1 recovered for at least 10 ms, 1 unconfirmed"));
    assert!(line.contains("480 frames total, 480 longest"));
    assert!(line.contains("0 system only, 480 microphone only, 0 both missing"));
    assert_eq!(line.matches("received silence before gain").count(), 2);
    assert_eq!(line.matches("mix frames 960..1440").count(), 2);
    assert!(line.contains(
        "Stable return leading zeros before gain (first 480 frames): system left 480, right 480, microphone left 480, right 480"
    ));
    assert!(line.contains("start frame 480, stable from frame 960, 480 missing, 0 briefly complete"));
    assert!(line.contains("480 in recovered interruptions, 480 in unconfirmed interruptions"));
    let retry = control.next_attempt();
    retry.submitted(1);
    assert!(retry.mix_interruption_report().is_none());
    assert_eq!(control.mix_interruption_report(), Some(line));
    control.reset_audio();
    assert!(control.mix_interruption_report().is_none());
}

#[test]
fn raw_jumps_do_not_change_mixed_coverage_or_carry_across_attempts() {
    let control = crate::Control::default();
    let buffers = Default::default();
    let mut endpoints = [EndpointStats::default(), EndpointStats::default()];
    let mic = &mut endpoints[1];
    for (first, _driver) in [(100, 0), (580, 480), (1540, 1440), (2500, 0), (3076, 576)] {
        mic.stamps.observe(first, 480, std::time::Instant::now());
        #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
        mic.dispatch.graph.observe(
            studio_platform::linux::audio::GraphTime {
                cycle: first,
                ticks: _driver,
                rate: (1, 48000),
            },
            first,
            480,
        );
    }
    control.finish_audio(
        &buffers,
        Some(endpoints.each_ref().map(EndpointStats::timing)),
        Default::default(),
        Default::default(),
        &Default::default(),
    );
    let [system, mic] = control.input_diagnostics().unwrap();
    assert_eq!(system.timing.unwrap().gaps, 0);
    assert_eq!(mic.gaps, Default::default());
    let timing = mic.timing.unwrap();
    assert_eq!((timing.gaps, timing.widest_frames), (2, 480));
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    assert_eq!(
        timing.graph,
        Some(crate::GraphGaps {
            packet_endpoints: Some([480, 480]),
            gap_runs: 1,
            longest_gap_run: 2,
            gap_packets: crate::GapPackets {
                minimum_prior_frames: 480,
                maximum_prior_frames: 480,
                one: 2,
                ..Default::default()
            },
            driver_matches: 1,
            unmarked: 2,
            unmarked_gap_frames: 960,
            widest_unmarked_frames: 480,
            pause_marked: 0,
            empty_marked: 0,
            empty_zero_returns: 0,
            empty_zero_return_frames: 0,
            first_empty_zero_read: None,
            first_empty_zero_accepted: None,
            pause_gap_frames: 0,
            pause_empty_marked: 0,
            pause_empty_positioned: 0,
            pause_empty_overlap: 0,
            unmapped: 1
        })
    );
    #[cfg(not(all(target_os = "linux", feature = "linux-pipewire")))]
    assert_eq!((timing.graph, timing.dequeue), (None, None));
    assert_eq!(control.next_attempt().input_diagnostics(), None);
    control.reset_audio();
    assert_eq!(control.input_diagnostics(), None);
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
#[test]
fn only_accepted_audio_replaces_clock_delivery_even_on_a_backward_reset() {
    use std::time::{Duration, Instant};
    let start = Instant::now();
    let mut stats = EndpointStats::default();
    let mut buffer = Default::default();
    for (n, stamp, reset, expected) in [(1, 480, false, 1), (2, 480, false, 1), (3, 240, true, 3)] {
        let dequeued = start + Duration::from_millis(n);
        stats.observe_at(
            &mut buffer,
            stamp,
            &[[0.0; 2]; 480],
            reset,
            dequeued + Duration::from_micros(25),
            dequeued,
        );
        let accepted = stats.dispatch.accepted.unwrap();
        assert_eq!(Some(accepted.start), stats.latest);
        assert_eq!(accepted.dequeued, start + Duration::from_millis(expected));
        assert_eq!(
            accepted.delivered - accepted.dequeued,
            Duration::from_micros(25)
        );
    }
    assert_eq!(stats.latest, Some(240));
    assert_eq!(stats.rejected, 1);
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
struct Refresh {
    before: [u64; 2],
    windows: [std::ops::Range<u64>; 2],
    needed: [bool; 2],
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
enum PlanSkip {
    NoClock,
    Empty,
    EndsReached,
    NoAccepted,
    Overflow,
    UnsafeWindow,
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
impl Refresh {
    fn restart_windows(&self, read: &std::ops::Range<u64>) -> [std::ops::Range<u64>; 2] {
        // A forward jump larger than the clock tolerance starts a fresh
        // sequence even without a marker. Never replace corrected PCM or
        // consume a future sequence just to advance the end.
        std::array::from_fn(|i| {
            let next = self.windows[i].start;
            let forward = next.saturating_add(studio_core::audio::TIMESTAMP_TOLERANCE + 1);
            let start = read.start.max(forward).max(self.before[i]);
            start..read.end.max(start)
        })
    }

    fn plan(
        read: &std::ops::Range<u64>,
        ends: [Option<u64>; 2],
        accepted: [Option<AcceptedPacket>; 2],
    ) -> Result<Self, PlanSkip> {
        let [Some(a), Some(b)] = ends else {
            return Err(PlanSkip::NoClock);
        };
        if read.is_empty() {
            return Err(PlanSkip::Empty);
        }
        let needed = [a < read.end, b < read.end];
        if !needed.contains(&true) {
            return Err(PlanSkip::EndsReached);
        }
        let mut windows = [0..0, 0..0];
        for ((window, packet), end) in windows.iter_mut().zip(accepted).zip([a, b]) {
            let packet = packet.ok_or(PlanSkip::NoAccepted)?;
            let next = packet
                .start
                .checked_add(packet.frames)
                .ok_or(PlanSkip::Overflow)?;
            *window = extension_window(next, end, read.start).ok_or(PlanSkip::UnsafeWindow)?;
        }
        Ok(Self {
            before: [a, b],
            windows,
            needed,
        })
    }
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
#[test]
fn refresh_plan_identifies_the_first_guard_before_exchange() {
    let now = std::time::Instant::now();
    let packet = AcceptedPacket {
        start: 10,
        frames: 480,
        dequeued: now,
        delivered: now,
    };
    let ends = [Some(490); 2];
    let read = 480..960;
    let pair = [Some(packet); 2];
    assert_eq!(
        Refresh::plan(&read, [Some(490), None], pair).err(),
        Some(PlanSkip::NoClock)
    );
    assert_eq!(
        Refresh::plan(&(490..490), ends, pair).err(),
        Some(PlanSkip::Empty)
    );
    assert_eq!(
        Refresh::plan(&(10..490), ends, [None; 2]).err(),
        Some(PlanSkip::EndsReached)
    );
    assert_eq!(
        Refresh::plan(&read, ends, [None, Some(packet)]).err(),
        Some(PlanSkip::NoAccepted)
    );
    let overflow = Some(AcceptedPacket {
        start: u64::MAX,
        ..packet
    });
    assert_eq!(
        Refresh::plan(&read, ends, [Some(packet), overflow]).err(),
        Some(PlanSkip::Overflow)
    );
    assert_eq!(
        Refresh::plan(&read, [Some(490), Some(960)], pair).err(),
        Some(PlanSkip::UnsafeWindow)
    );
    let ahead = Some(AcceptedPacket {
        start: 480,
        ..packet
    });
    let plan = Refresh::plan(&read, [Some(490), Some(960)], [Some(packet), ahead]).unwrap();
    assert_eq!(plan.needed, [true, false]);
    assert_eq!(plan.windows, [490..9600, 960..9600]);
    let [system, mic] = plan.restart_windows(&read);
    assert_eq!(system, 587..960);
    assert!(mic.is_empty());
    assert!(!system.contains(&586));
    assert!(system.contains(&587));
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
fn extension_window(next: u64, corrected: u64, first: u64) -> Option<std::ops::Range<u64>> {
    // Leave one 10 ms block of the 200 ms timeline unused. Even at
    // 1000 ppm, 19 blocks grow by at most 10 frames. Together with
    // 48 frames of initial phase error this cannot evict the current
    // read or cross the 96-frame reset threshold. Bound both the raw
    // batch and its end relative to the earliest unread position.
    let limit = 19 * studio_core::audio::FRAMES as u64;
    if next.abs_diff(corrected) > studio_core::audio::TIMESTAMP_TOLERANCE / 2 {
        return None;
    }
    Some(next..next.min(first).checked_add(limit)?)
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
#[test]
fn extension_preserves_history_and_avoids_corrected_clock_reset_boundaries() {
    assert_eq!(extension_window(800, 800, 1000), Some(800..9920));
    assert_eq!(extension_window(1800, 1752, 1000), Some(1800..10120));
    assert_eq!(extension_window(1800, 1751, 1000), None);
    assert_eq!(extension_window(1800, 1849, 1000), None);
    assert_eq!(extension_window(u64::MAX, u64::MAX, u64::MAX), None);
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
#[test]
fn full_refresh_preserves_the_partial_read_across_ring_wrap() {
    use studio_core::audio::{ClockedInput, FRAMES};

    // A partial read crosses the 9,600-frame ring boundary. Exercise both
    // directions of the maximum admitted timestamp error with real PCM.
    let first = 9500;
    for stamp in [first - 48, first + 48] {
        let mut input = ClockedInput::default();
        input
            .push(first - FRAMES as u64, &[[0.25; 2]; FRAMES], false)
            .unwrap();
        assert!(!input.push(stamp, &[[0.25; 2]; 240], false).unwrap().reset);
        let before = input.corrected_end().unwrap();
        let window = extension_window(stamp + 240, before, first).unwrap();
        let mut next = window.start;
        while next < window.end {
            let count = (window.end - next).min(512);
            let samples = [[0.75; 2]; 512];
            assert!(
                !input
                    .push(next, &samples[..count as usize], false)
                    .unwrap()
                    .reset
            );
            next += count;
        }
        assert_eq!(input.rate_stats().resets.total(), 0);
        let mut block = [[0.0; 2]; FRAMES];
        assert_eq!(input.read(first, &mut block), FRAMES);
        let prefix = (before - first) as usize;
        assert!(block[..prefix].iter().all(|sample| *sample == [0.25; 2]));
        assert_eq!(block[FRAMES - 1], [0.75; 2]);
    }
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
mod test_refresh;

// Three-second fixture only. Intersect shared losses after the last read.
#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
mod test_clock {
    use std::time::{Duration, Instant};
    use studio_platform::linux::audio::Packet;

    type Arrival = (std::ops::Range<u64>, bool, [Instant; 3]);
    type Read = (Instant, (u64, u64));
    pub(super) struct Clock {
        pub(super) stall: Option<(u64, u128, bool)>,
        packets: [Vec<Arrival>; 2],
        pub(super) reads: [Vec<Read>; 2],
    }
    impl Clock {
        pub(super) fn new() -> Self {
            Self {
                stall: None,
                packets: std::array::from_fn(|_| Vec::with_capacity(1024)),
                reads: std::array::from_fn(|_| Vec::with_capacity(300)),
            }
        }
        pub(super) fn packet(&mut self, i: usize, p: &Packet<'_>, delivered: Instant, ok: bool) {
            assert!(self.packets[i].len() < 1024);
            let end = p.first_sample.checked_add(p.samples.len() as u64).unwrap();
            self.packets[i].push((p.first_sample..end, ok, [p.dequeued, p.dispatch, delivered]));
        }
        pub(super) fn print(&self, epoch: Instant, levels: &super::Levels) {
            if let Some((block, held, drain)) = self.stall {
                println!("Consumer stall: block {block} for {held} ns, drain {drain}");
            }
            let origin = levels.origin.unwrap();
            let (gaps, omitted) = levels.shared.trace().unwrap();
            if omitted != 0 {
                println!("Pulse matches unavailable: {omitted} shared intervals omitted");
                return;
            }
            for (i, name) in ["system", "microphone"].into_iter().enumerate() {
                assert_eq!(self.reads[i].len(), 300);
                let mut lines = Vec::new();
                for (id, (span, ok, times)) in self.packets[i].iter().enumerate() {
                    let status = if *ok { "accepted" } else { "rejected" };
                    for gap in gaps {
                        let mut a = gap.start.max(span.start);
                        let end = gap.end.min(span.end);
                        while a < end {
                            let start = a - origin;
                            let block = start / 480;
                            let (read, (oldest, latest)) = self.reads[i][block as usize];
                            let offset = |t: Instant| {
                                t.duration_since(read).as_nanos() as i128
                                    - read.duration_since(t).as_nanos() as i128
                            };
                            let due = offset(epoch + Duration::from_millis(50 + 10 * block));
                            let [dq, send, recv] = times.map(offset);
                            let b = end.min(a + 480 - start % 480);
                            let n = b - a;
                            let expired = oldest.min(b).saturating_sub(a);
                            let pending = b.saturating_sub(latest.max(oldest).max(a));
                            let hole = n - expired - pending;
                            lines.push(format!("{name} pulse match: {start} for {n} frames, packet {id} {status}, {expired} expired, {hole} hole, {pending} pending, due {due} ns, dequeue {dq} ns, dispatch {send} ns, delivery {recv} ns from read"));
                            a = b;
                        }
                    }
                }
                println!("{name} pulse matches: {} intersections", lines.len());
                for line in lines {
                    println!("{line}");
                }
            }
        }
    }
}

#[cfg(all(test, target_os = "linux", feature = "linux-pipewire"))]
#[test]
fn replay_shared_gap_limit() {
    use studio_core::audio::{ClockedInput, FRAMES, SharedGaps};
    let n = std::env::var("REPLAY_GAPS").map_or(64, |s| s.parse::<u64>().unwrap());
    let epoch = std::time::Instant::now();
    let mut levels = Levels {
        test_clock: Some(test_clock::Clock::new()),
        shared: SharedGaps::traced(),
        ..Default::default()
    };
    let mut inputs = [ClockedInput::default(), ClockedInput::default()];
    for block in 0..300 {
        let pos = 12000 + block * FRAMES as u64;
        if block % 2 == 0 || block >= 2 * n {
            for buffer in &mut inputs {
                buffer.push(pos, &[[0.25; 2]; FRAMES], false).unwrap();
            }
        }
        levels.add(&mut inputs, pos).unwrap();
    }
    let (spans, omitted) = levels.shared.trace().unwrap();
    assert_eq!(spans.len() as u64, n.min(64));
    assert_eq!(omitted, n.saturating_sub(64));
    let missing = levels.control.both_missing_frames();
    assert_eq!(missing, n * FRAMES as u64);
    println!("Both inputs missing: {missing} stereo frames");
    println!(
        "{}",
        mix_gap_summary(
            levels.control.longest_incomplete_gap(),
            levels.control.longest_shared_gap(),
            levels.shared.longest_breakdown(),
            levels.shared.totals(),
        )
    );
    for name in ["system", "microphone"] {
        println!("{name} missing frames: expired 0, holes 0, underrun {missing}");
        println!(
            "{name} input: {} packets, forward gaps {n}, widest 480 frames,",
            300 - n
        );
        println!(
            "{name} gap trace: {} intervals, {omitted} omitted",
            spans.len()
        );
        for (index, gap) in spans.iter().enumerate() {
            println!(
                "{name} gap position: {index} starts {} for 480 frames",
                gap.start - 12000
            );
        }
    }
    println!("{}", graph::mix_trace(&levels).unwrap());
    levels.test_clock.as_ref().unwrap().print(epoch, &levels);
}

#[cfg(all(test, target_os = "linux", feature = "linux-pipewire"))]
#[test]
#[ignore = "run through benches/pipewire_pin_retry.py --covered-read"]
fn covered_read_reports_worker_exit() -> std::io::Result<()> {
    use std::{env, fs, path::PathBuf, thread, time::{Duration, Instant}};
    use studio_platform::linux::audio::AudioFailure;

    assert_eq!(env::var("PIPEWIRE_REMOTE").unwrap(), "ruststudio-audio-test");
    let root = PathBuf::from(env::var_os("PIPEWIRE_RUNTIME_DIR").unwrap());
    assert_eq!(root.as_os_str(), env::var_os("XDG_RUNTIME_DIR").unwrap());
    let control = crate::Control::fixed_microphone_probe(Default::default());
    let mut inputs = Inputs::open(&control)?;
    let deadline = Instant::now() + Duration::from_secs(5);
    let read = loop {
        assert!(Instant::now() < deadline, "no fully covered block");
        inputs.poll()?;
        if let [Some(a), Some(b)] = inputs.buffers.each_ref().map(|b| b.corrected_end())
            && let Some(first) = a.min(b).checked_sub(480)
            && inputs.buffers.iter().all(|b| b.peek_coverage(first).received() == 480)
        {
            break first..first + 480;
        }
    };
    // First run the same guard while the worker is still active.
    assert!(inputs.refresh_before_mix(read.clone())?.is_none());
    fs::write(root.join("covered"), [])?;
    while !root.join("worker-exited").try_exists()? {
        assert!(Instant::now() < deadline, "missing worker exit");
        thread::sleep(Duration::from_millis(1));
    }
    let error = inputs.refresh_before_mix(read.clone()).unwrap_err();
    assert!(matches!(AudioFailure::from_error(&error), Some(AudioFailure::FixedMicrophone)), "{error}");
    assert!(inputs.buffers.iter().all(|b| b.peek_coverage(read.start).received() == 480));
    inputs.shutdown()
}
