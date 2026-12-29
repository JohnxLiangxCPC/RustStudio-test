//! Offline only. Generate the same wall-clock pulse train on two independent
//! sample grids. Keep only the current packet and rising edges of one pulse.
use super::{FRAMES, HostMix, Input, SAMPLE_RATE};

const HZ: u64 = SAMPLE_RATE as u64;
const SCALE: u64 = 1_000_000;
const RATES: [u64; 2] = [SCALE + 125, SCALE - 175];
const OFFSET: u64 = HZ / 4;

#[test]
fn align_pulses_from_two_drifting_sample_clocks() {
    let seconds = if std::env::var("RUSTSTUDIO_TEST_AUDIO_HOUR").as_deref() == Ok("1") {
        3600
    } else {
        4
    };
    let mut mix = HostMix::default();
    let mut next = [0_u64; 2];
    let mut mixed = 0;
    let mut active = [false; 2];
    let mut count = [0_u64; 2];
    let mut max_error = [0_u64; 2];
    let mut steady_error = [0_u64; 2];
    let mut playback_edge = None;
    let mut mic_edge = None;
    let mut worst_skew = 0;
    while mixed < seconds * HZ {
        let starts = [0, 1].map(|i| next[i] * SCALE / RATES[i]);
        let channel = usize::from(starts[1] < starts[0]);
        assert!(
            starts[channel] < seconds * HZ + FRAMES as u64,
            "mix stalled"
        );
        let source = [Input::Playback, Input::Microphone][channel];
        let rate = RATES[channel];
        let mut packet = [[0.0; 2]; FRAMES];
        for frame in &mut packet {
            let phase = (next[channel] * SCALE) % (HZ * rate);
            if (OFFSET * rate..(OFFSET + FRAMES as u64) * rate).contains(&phase) {
                frame[channel] = 0.5;
            }
            next[channel] += 1;
        }
        mix.push_with_output(source, starts[channel], &packet, |first, block| {
            assert_eq!(first, mixed);
            for frame in block {
                for i in 0..2 {
                    let high = frame[i] >= 0.25;
                    if high && !active[i] {
                        let error = mixed.abs_diff(count[i] * HZ + OFFSET);
                        max_error[i] = max_error[i].max(error);
                        if count[i] >= 30 {
                            steady_error[i] = steady_error[i].max(error);
                        }
                        count[i] += 1;
                        let slot = if i == 0 {
                            &mut playback_edge
                        } else {
                            &mut mic_edge
                        };
                        assert!(slot.replace(mixed).is_none());
                    }
                    active[i] = high;
                }
                if let (Some(a), Some(b)) = (playback_edge, mic_edge) {
                    worst_skew = worst_skew.max(a.abs_diff(b));
                    playback_edge = None;
                    mic_edge = None;
                }
                mixed += 1;
            }
            Ok(())
        })
        .unwrap();
    }
    let report = mix.finish().unwrap();
    println!(
        "{report}\nPulses {count:?}, peak errors {max_error:?}, peak separation {worst_skew} frames."
    );
    assert_eq!(count, [seconds; 2]);
    assert_eq!(report.mixed, seconds * HZ);
    assert_eq!(report.missing, [0, 0]);
    assert_eq!(report.resets, [0, 0]);
    for (i, expected) in [125.0, -175.0].into_iter().enumerate() {
        let stats = report.rates[i];
        assert_eq!(stats.accepted_frames(), next[i]);
        assert_eq!(stats.interrupted_frames, 0);
        assert!((1..=HZ).contains(&stats.pending_frames));
        assert_eq!(stats.outside_limit, 0);
        if seconds == 3600 {
            assert_eq!(stats.windows, [3600, 3599][i]);
            assert!((stats.mean_ppm().unwrap() - expected).abs() < 0.05);
        }
    }
    assert!(max_error.into_iter().all(|error| error <= 8));
    if seconds > 30 {
        println!("Peak errors after 30 s {steady_error:?} frames.");
        assert!(steady_error.into_iter().all(|error| error <= 3));
    }
    assert!(worst_skew <= 12);
}

#[test]
fn compare_tone_bursts_across_independent_sample_clocks() {
    let seconds = if std::env::var("RUSTSTUDIO_TEST_AUDIO_HOUR").as_deref() == Ok("1") {
        3600
    } else {
        4
    };
    let mut mix = HostMix::for_probe(seconds, crate::PulseMode::Trace).unwrap();
    let mut next = [0_u64; 2];
    let duration = u64::from(seconds) * HZ;
    // A single wall-time oscillator sampled on two different device grids.
    // Do not derive pulse phase from the corrected output or rounded packet PTS.
    while mix.mixed < duration {
        let starts = [0, 1].map(|i| next[i] * SCALE / RATES[i]);
        let i = usize::from(starts[1] < starts[0]);
        assert!(starts[i] < duration + FRAMES as u64);
        let rate = RATES[i];
        let mut packet = [[0.0; 2]; FRAMES];
        for sample in &mut packet {
            let phase = (next[i] * SCALE) % (HZ * rate);
            if (OFFSET * rate..(OFFSET + FRAMES as u64) * rate).contains(&phase) {
                let cycles = (phase - OFFSET * rate) as f64 / (48 * rate) as f64;
                let amplitude = 0.5 * (std::f64::consts::TAU * cycles).sin() as f32;
                *sample = [amplitude, -amplitude];
            }
            next[i] += 1;
        }
        mix.push(
            [Input::Playback, Input::Microphone][i],
            9_000_000_000 + starts[i],
            &packet,
        )
        .unwrap();
    }
    let (_, report) = mix.finish_probe(Some(())).unwrap().unwrap();
    assert_eq!(report.mixed, duration);
    assert_eq!(report.missing, [0, 0]);
    assert_eq!(report.resets, [0, 0]);
    let pulses = report.pulses.as_ref().unwrap().as_ref().unwrap();
    println!("{report}\n{pulses}");
    assert_eq!(pulses.lines().count(), 2 * seconds as usize + 1);
    for (i, pair) in pulses.lines().skip(1).take(seconds as usize).enumerate() {
        let (system, mic) = pair
            .strip_prefix(&format!("Pulse pair {i}: system "))
            .unwrap()
            .split_once(", microphone ")
            .unwrap();
        let origin = i as u64 * HZ + OFFSET;
        for onset in [system, mic] {
            assert!(onset.parse::<u64>().unwrap().abs_diff(origin) <= 12);
        }
    }
    for (i, line) in pulses.lines().skip(seconds as usize + 1).enumerate() {
        assert_eq!(
            line,
            format!("Pulse second {i}: system missing 0, microphone missing 0, both missing 0")
        );
    }
    assert!(pulses.starts_with(&format!("Input pulses: {seconds} pairs at 48000 Hz, ")));
    // The existing independent-grid replay bounds relative error to 12 frames.
    for label in ["min ", "max "] {
        let (_, tail) = pulses.split_once(label).unwrap();
        let value = tail.split_once(',').unwrap().0.parse::<i64>().unwrap();
        assert!(value.abs() <= 12, "{pulses}");
    }
}
