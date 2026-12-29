//! Private, generated stereo only. Run through benches/worker_trace_pair.py.
use super::{AudioLatency, DualInput, Endpoint};
use std::time::{Duration, Instant};

#[derive(Default)]
struct Track {
    end: Option<u64>,
    packets: u64,
    samples: u64,
    gaps: u64,
    missing: u64,
    repeats: u64,
    measured: u64,
}

impl Track {
    fn observe(&mut self, first: u64, length: u64, measured: bool) {
        if let Some(end) = self.end {
            let gap = first.saturating_sub(end);
            if gap > studio_core::audio::TIMESTAMP_TOLERANCE {
                self.gaps += 1;
                self.missing += gap;
            }
            if end.saturating_sub(first) > studio_core::audio::TIMESTAMP_TOLERANCE {
                self.repeats += 1;
            }
        }
        self.packets += 1;
        self.samples += length;
        self.end = first.checked_add(length);
        self.measured += u64::from(measured);
    }
}

#[test]
fn timestamp_edges_do_not_turn_a_reset_into_a_forward_gap() {
    let mut row = Track::default();
    for first in [1000, 1608, 2720, 1000, 1512] {
        row.observe(first, 512, true);
    }
    assert_eq!((row.gaps, row.missing, row.repeats), (1, 600, 1));
}

#[test]
#[ignore = "requires a private PipeWire graph and an external reader"]
fn compare_private_audio_worker() -> std::io::Result<()> {
    let env = |key| std::env::var(key).unwrap();
    assert_eq!(env("PIPEWIRE_REMOTE"), "ruststudio-audio-test");
    assert_eq!(env("PIPEWIRE_RUNTIME_DIR"), env("XDG_RUNTIME_DIR"));
    assert_eq!(env("RUSTSTUDIO_PRIVATE_OBSERVE_WORKER"), "1");
    let traced = match env("RUSTSTUDIO_PRIVATE_TRACE_GAPS").as_str() {
        "0" => false,
        "1" => true,
        _ => panic!("unexpected trace state"),
    };
    let mut input = DualInput::open_with_latency(None, AudioLatency::Frames960)?;
    let mut ready = [false; 2];
    let start = Instant::now();
    while ready.contains(&false) || start.elapsed() < Duration::from_millis(400) {
        assert!(start.elapsed() < Duration::from_secs(6), "missing input");
        input.poll(|packet| ready[usize::from(packet.endpoint == Endpoint::Microphone)] = true)?;
    }
    input.reset_timeline();
    if traced {
        input.trace_scheduler();
        input.trace_waits();
    }
    let mut tracks = [Track::default(), Track::default()];
    let mut polls = 0;
    let mut peak = Duration::ZERO;
    let begin = Instant::now();
    while begin.elapsed() < Duration::from_secs(3) {
        let before = Instant::now();
        let poll = input.poll_timed_until(None, |packet| {
            tracks[usize::from(packet.endpoint == Endpoint::Microphone)].observe(
                packet.first_sample,
                packet.samples.len() as u64,
                packet.scheduler.is_some(),
            );
        })?;
        peak = peak.max(
            before
                .elapsed()
                .saturating_sub(poll.lock + poll.wait + poll.drain),
        );
        polls += 1;
    }
    input.shutdown()?;
    println!("pair polls {polls} peak_other_ns {}", peak.as_nanos());
    for (name, t) in ["system", "microphone"].into_iter().zip(tracks) {
        println!(
            "pair {name} {} {} {} {} {} {}",
            t.packets, t.samples, t.gaps, t.missing, t.repeats, t.measured
        );
        assert!(t.samples > 96000 && t.packets >= 2);
        assert_eq!(t.measured > 0, traced);
    }
    Ok(())
}
