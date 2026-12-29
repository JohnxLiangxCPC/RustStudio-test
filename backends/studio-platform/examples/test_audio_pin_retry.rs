//! Driven only by benches/pipewire_pin_retry.py on its own synthetic server.
#[cfg(target_os = "linux")]
#[path = "test_audio_pin_retry/coverage.rs"]
mod coverage;

#[cfg(target_os = "linux")]
fn main() -> std::io::Result<()> {
    use std::{
        env,
        io::{self, BufRead, Write},
        sync::Arc,
        time::{Duration, Instant},
    };
    use studio_platform::linux::audio::{AudioFailure, DualInput, Endpoint, MicrophonePin};

    // cycle, first sample, frame count, runnable wait since the previous packet.
    type Trace = [Vec<(u64, u64, usize, Option<u64>)>; 2];

    fn attempt(
        pin: Arc<MicrophonePin>,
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
        let start = Instant::now();
        let mut signal = [false; 2];
        while frames.iter().any(|&n| n < limit) || signal.contains(&false) {
            if start.elapsed() > Duration::from_secs(5) {
                return Err(io::Error::new(
                    io::ErrorKind::TimedOut,
                    "missing private input",
                ));
            }
            input.poll(|packet| {
                let i = usize::from(packet.endpoint == Endpoint::Microphone);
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
                frames[i] += packet.samples.len();
                signal[i] |= packet
                    .samples
                    .iter()
                    .any(|s| s[0].abs() > 0.01 && s[1].abs() > 0.01);
            })?;
            if let Some(m) = mix.as_mut() {
                m.drain();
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
    for command in io::stdin().lock().lines() {
        match command?.as_str() {
            "fresh" => pin = Arc::new(MicrophonePin::default()),
            "continuous" => pin = Arc::new(MicrophonePin::require_continuous_presence()),
            "retry" => assert!(pin.is_bound()),
            _ => return Err(io::Error::other("unexpected command")),
        }
        let mut frames = [0; 2];
        let mut trace = profile.then(Trace::default);
        let mut mix = mixing.then(coverage::Coverage::default);
        let result = match attempt(pin.clone(), &mut frames, trace.as_mut(), mix.as_mut()) {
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
