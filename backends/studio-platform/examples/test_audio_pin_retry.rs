//! Driven only by benches/pipewire_pin_retry.py on its own synthetic server.
#[cfg(target_os = "linux")]
#[path = "test_audio_pin_retry/coverage.rs"]
mod coverage;

#[cfg(target_os = "linux")]
#[derive(Default)]
struct OneSided {
    end: Option<u64>,
    frames: usize,
}

#[cfg(target_os = "linux")]
impl OneSided {
    fn observe(&mut self, side: usize, first: u64, samples: &[studio_media::Stereo]) {
        if self.end != Some(first) {
            self.frames = 0;
        }
        self.end = Some(first + samples.len() as u64);
        if samples.iter().all(|s| s[side] == 0.0)
            && samples.iter().any(|s| s[1 - side].abs() > 0.01)
        {
            self.frames += samples.len();
        } else {
            self.frames = 0;
        }
    }
}

#[cfg(target_os = "linux")]
#[test]
fn partial_delivery_requires_contiguous_packets_and_signal_on_the_other_side() {
    for side in [0, 1] {
        let mut partial = OneSided::default();
        let mut frame = [0.5, 0.5];
        frame[side] = 0.0;
        partial.observe(side, 0, &[frame; 4]);
        partial.observe(side, 4, &[frame; 4]);
        assert_eq!(partial.frames, 8);
        partial.observe(side, 9, &[frame; 4]);
        assert_eq!(partial.frames, 4);
        for other in [[0.0; 2], [0.5; 2], [frame[1], frame[0]]] {
            partial.observe(side, 13, &[other; 4]);
            assert_eq!(partial.frames, 0);
            partial.observe(side, 9, &[frame; 4]);
        }
    }
}

#[cfg(target_os = "linux")]
fn main() -> std::io::Result<()> {
    use std::{
        env,
        io::{self, Write},
        sync::Arc,
        time::{Duration, Instant},
    };
    use studio_platform::linux::audio::{AudioFailure, DualInput, Endpoint, MicrophonePin};

    // cycle, first sample, frame count, runnable wait since the previous packet.
    type Trace = [Vec<(u64, u64, usize, Option<u64>)>; 2];

    // Pause only the consumer. The native worker keeps validating and
    // enqueuing packets up to the interruption on the disposable graph.
    fn resume_after_exit(input: &mut DualInput, ends: [u64; 2], partial: usize) -> io::Result<()> {
        let mut command = String::new();
        println!("partial {partial}");
        io::stdout().flush()?;
        io::stdin().read_line(&mut command)?;
        if command.trim_end() != "refresh" {
            return Err(io::Error::other("missing refresh after worker exit"));
        }

        let queued = || ends.map(|first| first..first + 9_600);
        let before = input
            .probe_queued_extension(queued())?
            .ok_or_else(|| io::Error::other("worker still owns the queue"))?;
        if before.iter().any(|&frames| frames <= 480) {
            return Err(io::Error::other(
                "insufficient queued audio for a window rejection",
            ));
        }
        // A live worker would reject this ten-millisecond exchange as too
        // large. A terminated one must report its original failure instead.
        let error = match input.try_poll_staggered_observed(
            ends.map(|first| first..first + 480),
            [true; 2],
            [0..0, 0..0],
            true,
            |_| panic!("delivered stale audio"),
        ) {
            Ok((result, _)) => {
                return Err(io::Error::other(format!(
                    "terminal refresh lost failure: {result:?}"
                )));
            }
            Err(error) => error,
        };
        if input.probe_queued_extension(queued())? != Some(before)
            || input.shutdown_with_pending()?.is_some()
        {
            return Err(io::Error::other(
                "failed refresh consumed or released pending audio",
            ));
        }
        // Prefix the normal result so the controller reads one complete line.
        print!("queued {} {} ", before[0], before[1]);
        Err(error)
    }

    fn attempt(
        pin: Arc<MicrophonePin>,
        interrupt: Option<usize>,
        frames: &mut [usize; 2],
        trace: Option<&mut Trace>,
        mut mix: Option<&mut coverage::Coverage>,
    ) -> io::Result<()> {
        let mut input = DualInput::open_fixed_microphone(pin)?;
        let limit = if trace.is_some() {
            input.trace_scheduler();
            48_000
        } else {
            4096
        };
        let mut trace = trace;
        let mut previous = [None; 2];
        let mut ends = [0; 2];
        let start = Instant::now();
        let mut signal = [false; 2];
        let mut ready = false;
        let mut partial = OneSided::default();
        let mut reported = false;
        while !ready || interrupt.is_some() {
            if start.elapsed() > Duration::from_secs(5) {
                return Err(io::Error::new(
                    io::ErrorKind::TimedOut,
                    "missing private input",
                ));
            }
            input.poll(|packet| {
                let i = usize::from(packet.endpoint == Endpoint::Microphone);
                if ready
                    && i == 1
                    && let Some(side) = interrupt
                {
                    partial.observe(side, packet.first_sample, packet.samples);
                }
                if let Some(records) = trace.as_mut() {
                    let wait = packet
                        .scheduler
                        .zip(previous[i])
                        .and_then(|(now, prior)| now.since(prior))
                        .map(|elapsed| elapsed.runnable_wait_ns);
                    previous[i] = packet.scheduler;
                    records[i].push((
                        packet.graph.cycle,
                        packet.first_sample,
                        packet.samples.len(),
                        wait,
                    ));
                }
                if let Some(m) = mix.as_mut() {
                    m.push(i, packet.first_sample, packet.samples, packet.discontinuity);
                }
                ends[i] = packet.first_sample + packet.samples.len() as u64;
                frames[i] += packet.samples.len();
                signal[i] |= packet
                    .samples
                    .iter()
                    .any(|s| s[0].abs() > 0.01 && s[1].abs() > 0.01);
            })?;
            if let Some(m) = mix.as_mut() {
                m.drain();
            }
            if !ready && frames.iter().all(|&n| n >= limit) && !signal.contains(&false) {
                ready = true;
                if interrupt.is_some() {
                    println!("stereo");
                    io::stdout().flush()?;
                }
            }
            if !reported && partial.frames >= 4096 {
                if env::args().nth(1).as_deref() == Some("--hold-consumer") {
                    return resume_after_exit(&mut input, ends, partial.frames);
                }
                println!("partial {}", partial.frames);
                io::stdout().flush()?;
                reported = true;
            }
        }
        input.shutdown()
    }

    assert_eq!(
        env::var("PIPEWIRE_REMOTE").unwrap(),
        "ruststudio-audio-test"
    );
    assert_eq!(
        env::var("PIPEWIRE_RUNTIME_DIR").unwrap(),
        env::var("XDG_RUNTIME_DIR").unwrap()
    );
    let mode = env::args().nth(1);
    let mixing = mode.as_deref() == Some("--mix");
    let profile = mixing || mode.as_deref() == Some("--profile");
    let mut pin = Arc::new(MicrophonePin::default());
    loop {
        let mut command = String::new();
        if io::stdin().read_line(&mut command)? == 0 {
            break;
        }
        let mut interrupt = None;
        match command.trim_end() {
            "fresh" => pin = Arc::new(MicrophonePin::default()),
            "continuous" => pin = Arc::new(MicrophonePin::require_continuous_presence()),
            "retry" => assert!(pin.is_bound()),
            side @ ("cut-FL" | "cut-FR") => {
                assert!(pin.is_bound());
                interrupt = Some(usize::from(side == "cut-FR"));
            }
            _ => return Err(io::Error::other("unexpected command")),
        }
        let mut frames = [0; 2];
        let mut trace = (profile && interrupt.is_none()).then(Trace::default);
        let mut mix = (mixing && interrupt.is_none()).then(coverage::Coverage::default);
        let result = match attempt(
            pin.clone(),
            interrupt,
            &mut frames,
            trace.as_mut(),
            mix.as_mut(),
        ) {
            Ok(()) => "active",
            Err(error) => match AudioFailure::from_error(&error) {
                Some(AudioFailure::FixedMicrophone) => "unverified",
                Some(AudioFailure::MicrophoneRouteChanged) => "route",
                Some(AudioFailure::MicrophoneRemoved) => "removed",
                Some(AudioFailure::MicrophoneServerChanged) => "server",
                _ => return Err(error),
            },
        };
        let coverage = mix
            .filter(|_| result == "active")
            .map(|m| (m.summary(), m.deadlines()));
        let reply = serde_json::to_string(&(result, pin.is_bound(), frames, trace, coverage))?;
        println!("{reply}");
        io::stdout().flush()?;
    }
    Ok(())
}

#[cfg(not(target_os = "linux"))]
fn main() {}
