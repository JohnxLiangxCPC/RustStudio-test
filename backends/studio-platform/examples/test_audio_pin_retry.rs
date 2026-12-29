//! Driven only by benches/pipewire_pin_retry.py on its own synthetic server.
#[cfg(target_os = "linux")]
fn main() -> std::io::Result<()> {
    use std::{
        env,
        io::{self, BufRead, Write},
        sync::Arc,
        time::{Duration, Instant},
    };
    use studio_platform::linux::audio::{AudioFailure, DualInput, Endpoint, MicrophonePin};

    fn attempt(pin: Arc<MicrophonePin>, frames: &mut [usize; 2]) -> io::Result<()> {
        let mut input = DualInput::open_fixed_microphone(pin)?;
        let start = Instant::now();
        let mut signal = [false; 2];
        while frames.iter().any(|&n| n < 4096) || signal.contains(&false) {
            if start.elapsed() > Duration::from_secs(5) {
                return Err(io::Error::new(
                    io::ErrorKind::TimedOut,
                    "missing private input",
                ));
            }
            input.poll(|packet| {
                let i = usize::from(packet.endpoint == Endpoint::Microphone);
                frames[i] += packet.samples.len();
                signal[i] |= packet
                    .samples
                    .iter()
                    .any(|s| s[0].abs() > 0.01 && s[1].abs() > 0.01);
            })?;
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
    let mut pin = Arc::new(MicrophonePin::default());
    for command in io::stdin().lock().lines() {
        match command?.as_str() {
            "fresh" => pin = Arc::new(MicrophonePin::default()),
            "continuous" => pin = Arc::new(MicrophonePin::require_continuous_presence()),
            "retry" => assert!(pin.is_bound()),
            _ => return Err(io::Error::other("unexpected command")),
        }
        let mut frames = [0; 2];
        let result = match attempt(pin.clone(), &mut frames) {
            Ok(()) => "active",
            Err(error) => match AudioFailure::from_error(&error) {
                Some(AudioFailure::FixedMicrophone) => "unverified",
                Some(AudioFailure::MicrophoneRouteChanged) => "route",
                Some(AudioFailure::MicrophoneRemoved) => "removed",
                Some(AudioFailure::MicrophoneServerChanged) => "server",
                _ => return Err(error),
            },
        };
        println!("{result} {} {} {}", pin.is_bound(), frames[0], frames[1]);
        io::stdout().flush()?;
    }
    Ok(())
}

#[cfg(not(target_os = "linux"))]
fn main() {}
