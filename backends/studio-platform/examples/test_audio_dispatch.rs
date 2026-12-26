//! Used only by benches/pipewire_audio.py with private synthetic sources.
#[cfg(target_os = "linux")]
fn main() -> std::io::Result<()> {
    use std::{
        env, thread,
        time::{Duration, Instant},
    };
    use studio_platform::linux::audio::{DispatchOverflow, DualInput, Endpoint};

    assert_eq!(
        env::var("PIPEWIRE_REMOTE").unwrap(),
        "ruststudio-audio-test"
    );
    assert_eq!(
        env::var("PIPEWIRE_RUNTIME_DIR").unwrap(),
        env::var("XDG_RUNTIME_DIR").unwrap()
    );
    let mut input = DualInput::open()?;
    let mut ready = [false; 2];
    let start = Instant::now();
    while ready.contains(&false) {
        assert!(start.elapsed() < Duration::from_secs(4), "no private audio");
        let before = Instant::now();
        let timing = input.poll_timed_until(None, |packet| {
            ready[usize::from(packet.endpoint == Endpoint::Microphone)] = true;
        })?;
        assert!(timing.budget <= Duration::from_millis(10));
        assert!(timing.lock + timing.wait + timing.drain <= before.elapsed());
    }

    let mut batched = [0_u32; 2];
    for _ in 0..9 {
        // Only stop the consumer. Each graph continues to produce 512 frames
        // about every 10.7 ms on a separate event loop.
        thread::sleep(Duration::from_millis(35));
        let mut last = [None; 2];
        let mut counts = [0; 2];
        // Catch-up must drain existing packets even with no wait budget.
        let timing = input.poll_timed_until(Some(Instant::now()), |packet| {
            let i = usize::from(packet.endpoint == Endpoint::Microphone);
            if last[i].is_none_or(|t| packet.first_sample > t) {
                last[i] = Some(packet.first_sample);
                counts[i] += 1;
            }
        })?;
        assert_eq!(timing.budget, Duration::ZERO);
        assert_eq!(timing.wait, Duration::ZERO);
        for (total, count) in batched.iter_mut().zip(counts) {
            *total += u32::from(count >= 2);
        }
    }
    println!(
        "Multiple advancing packets after 35 ms pauses: system {}, microphone {} of 9",
        batched[0], batched[1]
    );
    assert!(
        batched.into_iter().all(|n| n >= 5),
        "capture did not keep up with a paused reader"
    );

    // A reader which stops for longer than the 200 ms bound must get
    // an explicit error instead of silently losing packets.
    thread::sleep(Duration::from_millis(400));
    let error = input
        .poll_until(Some(Instant::now()), |_| {
            panic!("delivered stale data after overflow")
        })
        .unwrap_err();
    let overflow = error
        .get_ref()
        .and_then(|e| e.downcast_ref::<DispatchOverflow>())
        .expect("expected audio dispatch overflow");
    assert!(
        overflow.queued_frames + overflow.incoming_frames > 9600
            || overflow.queued_packets + overflow.incoming_packets > 128
    );
    let timing = input.overflow_timing().expect("missing overflow timing");
    assert_eq!(&timing.overflow, overflow);
    let last_poll = timing.since_poll.expect("missing final poll");
    let last_take = timing.since_take.expect("missing final take");
    assert!(timing.newest <= timing.oldest);
    assert!(timing.oldest <= last_poll && last_poll <= last_take);
    println!("{overflow}");
    println!("{timing}");
    println!("A 400 ms pause hit the bounded queue limit.");
    Ok(())
}

#[cfg(not(target_os = "linux"))]
fn main() {}
