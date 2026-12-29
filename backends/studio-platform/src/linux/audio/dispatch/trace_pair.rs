//! Private, generated stereo only. Run through benches/worker_trace_pair.py.
mod deadline;
mod mix;
use super::{AudioLatency, DispatchSample, DualInput, Endpoint};
use std::time::{Duration, Instant};

struct Step {
    before: u64,
    after: u64,
    previous_frames: u64,
    missing: u64,
    previous_end: u64,
    dispatch: Duration,
    wait_ns: Option<u64>,
}

#[derive(Default)]
struct Track {
    previous: Option<(u64, u64, Instant)>,
    packets: u64,
    samples: u64,
    previous_cycle: u64,
    previous_sample: Option<DispatchSample>,
    steps: Vec<Step>,
    gaps: u64,
    missing: u64,
    repeats: u64,
    measured: u64,
}

impl Track {
    fn observe(
        &mut self,
        first: u64,
        length: u64,
        cycle: u64,
        dispatch: Instant,
        sample: Option<DispatchSample>,
    ) {
        if let Some((end, previous_frames, prior)) = self.previous {
            let tolerance = studio_core::audio::TIMESTAMP_TOLERANCE;
            let gap = first.saturating_sub(end);
            let missing = if gap > tolerance { gap } else { 0 };
            let wait_ns = sample
                .zip(self.previous_sample)
                .and_then(|(now, earlier)| now.since(earlier))
                .map(|delta| delta.runnable_wait_ns);
            self.steps.push(Step {
                before: self.previous_cycle,
                after: cycle,
                previous_frames,
                missing,
                previous_end: end,
                dispatch: dispatch
                    .checked_duration_since(prior)
                    .expect("inverted dispatch"),
                wait_ns,
            });
            self.gaps += u64::from(missing > 0);
            self.missing += missing;
            self.repeats += u64::from(end.saturating_sub(first) > tolerance);
        }
        self.packets += 1;
        self.samples += length;
        self.previous = Some((
            first.checked_add(length).expect("packet end"),
            length,
            dispatch,
        ));
        self.measured += u64::from(sample.is_some());
        self.previous_cycle = cycle;
        self.previous_sample = sample;
    }
}

#[test]
fn timestamp_edges_do_not_turn_a_reset_into_a_forward_gap() {
    let mut row = Track::default();
    for first in [1000, 1608, 2720, 1000, 1512] {
        row.observe(first, 512, first, Instant::now(), None);
    }
    assert_eq!((row.gaps, row.missing, row.repeats), (1, 600, 1));
    let gap = &row.steps[1];
    assert_eq!((gap.before, gap.after, gap.missing), (1608, 2720, 600));
    assert_eq!(gap.previous_end, 2120);
    assert_eq!(gap.wait_ns, None);
}

#[test]
fn adjacent_delivery_uses_the_prior_size_and_never_invents_a_worker_read() {
    let mut row = Track::default();
    let start = Instant::now();
    let first = DispatchSample::mock(start, [0, 100, 1]);
    let later = start + Duration::from_millis(12);
    let last = DispatchSample::mock(later, [200, 600, 2]);
    row.observe(0, 512, 0, start, Some(first));
    row.observe(512, 256, 512, start, Some(first));
    row.observe(768, 512, 768, later, Some(last));
    assert_eq!(row.steps[0].dispatch, Duration::ZERO);
    assert_eq!(row.steps[0].wait_ns, None);
    assert_eq!(row.steps[1].previous_frames, 256);
    assert_eq!(row.steps[1].dispatch, Duration::from_millis(12));
    assert_eq!(row.steps[1].wait_ns, Some(500));
    assert_eq!(row.missing, 0);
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
    let mix_mode = std::env::var("RUSTSTUDIO_PRIVATE_MIX").ok();
    let skip = match mix_mode.as_deref() {
        None | Some("idle" | "pause" | "shared" | "separate") => None,
        Some("skip-system") => Some(0),
        Some("skip-microphone") => Some(1),
        _ => panic!("unexpected mix control"),
    };
    let control = mix_mode.as_deref() == Some("idle");
    let mut mixer = mix_mode.map(|_| mix::Mix::private_trial());
    let latency = match std::env::var("RUSTSTUDIO_PRIVATE_CAPTURE_FRAMES").as_deref() {
        Err(std::env::VarError::NotPresent) | Ok("960") => AudioLatency::Frames960,
        Ok("1024") => AudioLatency::Frames1024,
        Ok("2048") => AudioLatency::Frames2048,
        _ => panic!("invalid capture latency"),
    };
    let mut input = DualInput::open_with_latency(None, latency)?;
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
    for track in &mut tracks {
        track.steps.reserve(1024);
    }
    let mut polls = 0;
    let mut peak = Duration::ZERO;
    let begin = Instant::now();
    while begin.elapsed() < Duration::from_secs(3) {
        let before = Instant::now();
        let poll = input.poll_timed_until(None, |packet| {
            let i = usize::from(packet.endpoint == Endpoint::Microphone);
            tracks[i].observe(
                packet.first_sample,
                packet.samples.len() as u64,
                packet.graph.cycle,
                packet.dispatch,
                packet.scheduler,
            );
            if let Some(mixer) = &mut mixer {
                // A deliberate post-capture omission must leave the raw trace intact.
                mixer.push(
                    i,
                    packet.first_sample,
                    packet.samples,
                    packet.discontinuity,
                    skip == Some(i) && tracks[i].packets == 100,
                );
            }
        })?;
        peak = peak.max(
            before
                .elapsed()
                .saturating_sub(poll.lock + poll.wait + poll.drain),
        );
        if let Some(mixer) = &mut mixer {
            mixer.drain();
        }
        polls += 1;
    }
    input.shutdown()?;
    println!("capture-request {}", latency as u32);
    println!("pair polls {polls} peak_other_ns {}", peak.as_nanos());
    for (name, t) in ["system", "microphone"].into_iter().zip(tracks) {
        println!(
            "pair {name} {} {} {} {} {} {}",
            t.packets, t.samples, t.gaps, t.missing, t.repeats, t.measured
        );
        // Only the private observer reads these clock positions. It publishes
        // counts and durations, never host clock values.
        for (index, step) in t.steps.iter().enumerate() {
            if step.missing > 0 {
                println!("raw-gap {name} {index} {}", step.previous_end);
            }
            println!(
                "step {name} {} {} {} {} {} {}",
                step.before,
                step.after,
                step.previous_frames,
                step.missing,
                step.dispatch.as_nanos(),
                step.wait_ns
                    .map_or_else(|| "-".to_owned(), |n| n.to_string())
            );
        }
        assert!(t.samples > 96000 && t.packets >= 2);
        assert_eq!(t.measured > 0, traced);
    }
    if let Some(mixer) = mixer {
        mixer.report(control);
    }
    Ok(())
}
