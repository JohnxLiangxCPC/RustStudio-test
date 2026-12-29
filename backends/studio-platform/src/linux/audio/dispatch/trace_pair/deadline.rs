//! Replay callback metadata only, after the private graph has stopped.
//! Clock correction and coverage depend on packet positions, not amplitudes.
use std::time::Duration;
use studio_core::audio::{ClockedInput, FRAMES, SharedGaps};
use studio_media::SAMPLE_RATE;

pub(super) struct Delivery {
    pub at: Duration,
    pub first: u64,
    pub len: usize,
    pub reset: bool,
}

#[derive(Default, Debug, PartialEq)]
struct Coverage {
    missing: [u64; 2],
    both: u64,
    late: [u64; 2],
}

fn callback_epoch(tracks: &[Vec<Delivery>; 2]) -> Duration {
    tracks[0][0].at.max(tracks[1][0].at)
}

fn media_epoch(tracks: &[Vec<Delivery>; 2]) -> Duration {
    let frame = tracks[0][0].first.max(tracks[1][0].first);
    let rate = u64::from(SAMPLE_RATE);
    Duration::from_secs(frame / rate)
        + Duration::from_nanos(((frame % rate) * 1_000_000_000 + rate / 2) / rate)
}

// Keep the same first media frame, varying only the deadline clock origin.
fn replay(
    tracks: &[Vec<Delivery>; 2],
    epoch: Duration,
    fps: u64,
    hold: bool,
    lookahead_ms: u64,
) -> Coverage {
    let origin = tracks[0][0].first.max(tracks[1][0].first);
    let mut inputs = [ClockedInput::default(), ClockedInput::default()];
    let mut shared = SharedGaps::default();
    let mut result = Coverage::default();
    let mut read = 0;
    let mut silence = Vec::new();
    let mut cursors = [0; 2];
    let release = hold.then(|| tracks[1][99].at + Duration::from_millis(80));
    // Measure the same 2.5 seconds in both modes. The remaining observations
    // include the full late-frame window after the last deadline.
    for slot in 1..=fps * 5 / 2 {
        let due = epoch
            + Duration::from_millis(lookahead_ms)
            + Duration::from_nanos(slot * 1_000_000_000 / fps);
        for (i, track) in tracks.iter().enumerate() {
            while let Some(packet) = track.get(cursors[i]) {
                // Hold the microphone queue in order, never change media PTS.
                let held = i == 1 && cursors[i] >= 99 && release.is_some_and(|end| due < end);
                if held || packet.at > due {
                    break;
                }
                silence.resize(packet.len, [0.0; 2]);
                inputs[i]
                    .push(packet.first, &silence, packet.reset)
                    .unwrap();
                cursors[i] += 1;
            }
        }
        // A partial final block is already consumed when the next slot starts.
        while read < slot * u64::from(SAMPLE_RATE) / fps {
            let masks: [_; 2] = std::array::from_fn(|i| {
                let mask = inputs[i].read_coverage(origin + read, &mut [[0.0; 2]; FRAMES]);
                result.missing[i] += (FRAMES - mask.received()) as u64;
                mask
            });
            result.both += shared.observe(&masks[0], &masks[1]).unwrap() as u64;
            read += FRAMES as u64;
        }
    }
    assert_eq!(read, 120_000);
    for (i, track) in tracks.iter().enumerate() {
        assert!(track.last().unwrap().at >= epoch + Duration::from_millis(2750));
        for packet in &track[cursors[i]..] {
            silence.resize(packet.len, [0.0; 2]);
            inputs[i]
                .push(packet.first, &silence, packet.reset)
                .unwrap();
        }
        result.late[i] = inputs[i].late_frames().total();
    }
    result
}

// Find the contiguous range of complete integer offsets ending at 50 ms.
// Stop at the first failed replay, without assuming coverage is monotonic.
fn lookahead(
    tracks: &[Vec<Delivery>; 2],
    epoch: Duration,
    fps: u64,
    normal: Coverage,
) -> (Option<u64>, Coverage) {
    if normal.missing != [0; 2] {
        return (None, normal);
    }
    for ms in (0..50).rev() {
        let result = replay(tracks, epoch, fps, false, ms);
        if result.missing != [0; 2] {
            return (Some(ms + 1), result);
        }
    }
    (Some(0), Coverage::default())
}

pub(super) fn report(tracks: &[Vec<Delivery>; 2], control: bool) {
    let callback = callback_epoch(tracks);
    let media = media_epoch(tracks);
    // Emit only differences, never absolute wall-clock or graph positions.
    println!(
        "origin {} {} {}",
        callback.as_nanos() as i128 - media.as_nanos() as i128,
        tracks[1][0].at.as_nanos() as i128 - tracks[0][0].at.as_nanos() as i128,
        i128::from(tracks[1][0].first) - i128::from(tracks[0][0].first)
    );
    report_at(tracks, callback, "", control);
    report_at(tracks, media, "media-", false);
}

fn report_at(tracks: &[Vec<Delivery>; 2], epoch: Duration, prefix: &str, control: bool) {
    for fps in [30, 60] {
        for hold in [false, true].into_iter().take(1 + usize::from(control)) {
            let r = replay(tracks, epoch, fps, hold, 50);
            println!(
                "{prefix}deadline {fps} {} {} {} {} {} {}",
                u8::from(hold),
                r.missing[0],
                r.missing[1],
                r.both,
                r.late[0],
                r.late[1]
            );
            if !hold {
                let (ms, edge) = lookahead(tracks, epoch, fps, r);
                println!(
                    "{prefix}lookahead {fps} {} {} {} {} {} {}",
                    ms.map_or_else(|| "-".to_string(), |n| n.to_string()),
                    edge.missing[0],
                    edge.missing[1],
                    edge.both,
                    edge.late[0],
                    edge.late[1]
                );
            }
        }
    }
}

fn regular_packets() -> [Vec<Delivery>; 2] {
    let epoch = Duration::ZERO;
    std::array::from_fn(|_| {
        (0..300)
            .map(|n| Delivery {
                at: epoch + Duration::from_millis(n * 10),
                first: n * FRAMES as u64,
                len: FRAMES,
                reset: false,
            })
            .collect::<Vec<_>>()
    })
}

#[test]
fn lookahead_keeps_last_failed_offset_separate_from_complete_coverage() {
    let mut tracks = regular_packets();
    let epoch = callback_epoch(&tracks);
    for fps in [30, 60] {
        assert_eq!(
            lookahead(&tracks, epoch, fps, replay(&tracks, epoch, fps, false, 50)).0,
            Some(0)
        );
    }
    for packet in &mut tracks[1][1..] {
        packet.at += Duration::from_millis(14);
    }
    for fps in [30, 60] {
        let (ms, edge) = lookahead(&tracks, epoch, fps, replay(&tracks, epoch, fps, false, 50));
        assert_eq!(ms, Some(11));
        assert_eq!(edge.missing[0], 0);
        assert!(edge.missing[1] > 0);
        assert_eq!(edge.missing, edge.late);
    }
    tracks[1].remove(99);
    let gap = replay(&tracks, epoch, 30, false, 50);
    assert_eq!(lookahead(&tracks, epoch, 30, gap).0, None);
}

#[test]
fn delayed_packets_are_distinct_from_lost_audio() {
    let mut tracks = regular_packets();
    let epoch = callback_epoch(&tracks);
    for (fps, late) in [(30, 480), (60, 1440)] {
        assert_eq!(replay(&tracks, epoch, fps, false, 50), Coverage::default());
        let held = replay(&tracks, epoch, fps, true, 50);
        assert_eq!(held.missing, [0, late]);
        assert_eq!(held.late, held.missing);
        assert_eq!(held.both, 0);
    }
    for track in &mut tracks {
        track.remove(99);
    }
    let gap = replay(&tracks, epoch, 30, false, 50);
    assert_eq!(gap.missing, [480; 2]);
    assert_eq!(gap.both, 480);
    assert_eq!(gap.late, [0; 2]);
}

#[test]
fn media_clock_exposes_delay_hidden_by_both_first_callbacks() {
    let mut tracks = regular_packets();
    for packet in tracks.iter_mut().flatten() {
        packet.at += Duration::from_millis(20);
    }
    for fps in [30, 60] {
        for (epoch, expected) in [(callback_epoch(&tracks), 0), (media_epoch(&tracks), 17)] {
            let normal = replay(&tracks, epoch, fps, false, 50);
            assert_eq!(lookahead(&tracks, epoch, fps, normal).0, Some(expected));
        }
    }
    tracks[0][0].first = 48_001;
    assert_eq!(media_epoch(&tracks).as_nanos(), 1_000_020_833);
    tracks[1][0].first = 48_002;
    assert_eq!(media_epoch(&tracks).as_nanos(), 1_000_041_667);
}
