//! Hold a real channel full without sleeping or relying on scheduler jitter.
//! Simulate submission and a held worker interval. Encode and decode real media.
use super::*;
use std::{process::Command, sync::mpsc::sync_channel};
use studio_platform::linux::video::ENCODER_QUEUE_CAPACITY;

#[test]
#[ignore = "requires OpenH264, VisualOn AAC, FFmpeg, ffprobe and Python 3"]
fn saturated_queue_yields_only_the_preview() -> io::Result<()> {
    let root = tempfile::tempdir()?;
    let path = root.path().join("take");
    let mut encoder = Encoder::open_with(RecordingSession::diagnostic(&path)?, None)?;
    let layout = encoder.codecs.layout();
    let control = crate::Control::with_preview();
    let registered = Instant::now() - crate::PreviewImage::INTERVAL;
    let progress = control.track_queue_at(ENCODER_QUEUE_CAPACITY, registered)?;
    let mut held = None;
    let (tx, rx) = sync_channel(ENCODER_QUEUE_CAPACITY);
    let mut pressure = queue::Pressure::default();
    let mut pictures = Vec::new();
    let start = Instant::now() + Duration::from_secs(60);
    control.start();
    for slot in 0..60 {
        let (picture, audio) = crate::test_signal::frame(slot, control.profile());
        let due = start + Duration::from_nanos(u64::from(slot) * 1_000_000_000 / 30);
        let mut consume = || -> io::Result<()> {
            let (sent, (index, video, pcm)): (_, (_, Vec<u8>, Box<[Stereo; 1600]>)) =
                rx.try_recv().expect("pending interval");
            // Model a long write on frame 15, separate from the initial full
            // queue. Release it just before the worker receives frame 16.
            drop(held.take());
            let active = progress.received_at(if index == 15 {
                registered
            } else {
                Instant::now()
            });
            assert_eq!(encoder.frames, index);
            encoder.frame(layout, video, &pcm[..], due.duration_since(sent))?;
            if index == 15 {
                held = Some(active);
            }
            Ok(())
        };
        control.present(
            slot,
            (layout, &picture),
            Instant::now(),
            || due,
            false,
            || {
                let mut retry = retry::Retry::default();
                pressure.submit(
                    &tx,
                    (slot, picture.clone(), audio),
                    due + crate::playout::MAX_LATENESS,
                    || due,
                    || {
                        retry.service(
                            due + crate::playout::MAX_LATENESS,
                            || consume().map(|()| true),
                            |_| panic!("fresh vacancy should admit this interval"),
                            None,
                        )
                    },
                )
            },
        )?;
        assert_eq!(control.frames(), slot + 1);
        if control.take_preview().is_some() {
            pictures.push(slot);
        }
        if slot == ENCODER_QUEUE_CAPACITY as u32 {
            // A single retry has freed one slot.
            assert_eq!(pressure.recovered, 1);
            assert!(control.preview_paused());
            assert_eq!(control.encoder_backlog().unwrap().waiting, slot);
        }
        if (16..18).contains(&slot) {
            continue;
        }
        if slot == 18 {
            assert_eq!(control.encoder_backlog().unwrap().waiting, 3);
            assert!(control.preview_paused());
            assert_eq!(control.early_encoder_skips(), 1);
        }
        if slot >= ENCODER_QUEUE_CAPACITY as u32 {
            while control.encoder_backlog().unwrap().waiting > 0 {
                consume()?;
            }
        }
    }
    assert_eq!(pressure.recovered, 1);
    assert_eq!(control.preview_skips(), 4);
    assert_eq!(control.early_encoder_skips(), 1);
    assert_eq!(control.active_encoder_time(), None);
    assert!(!control.preview_paused());
    assert_eq!(
        pictures,
        (0..60)
            .step_by(3)
            .filter(|i| !(6..=12).contains(i) && *i != 18)
            .collect::<Vec<_>>()
    );
    assert_eq!(encoder.finish(60)?, 1);
    let status = Command::new("python3")
        .current_dir(Path::new(env!("CARGO_MANIFEST_DIR")).join("../../benches"))
        .args(["-B", "-c", "import sys, pathlib, media_probe; media_probe.verify_native(pathlib.Path(sys.argv[1]), 'linux')"])
        .arg(path)
        .status()?;
    assert!(status.success());
    Ok(())
}

// A rendezvous with no reader models a full channel. Only the handoff
// clock advances, so the timeout is deterministic on fast and slow hosts.
fn blocked(mode: RecordingMode, backend: Option<&'static str>) -> io::Error {
    let (tx, _rx) = sync_channel(0);
    let start = Instant::now();
    let deadline = start + crate::playout::MAX_LATENESS;
    let mut clock = [start, deadline + Duration::from_nanos(1)].into_iter();
    queue::Pressure {
        mode,
        hardware: backend,
        ..Default::default()
    }
    .submit(&tx, (), deadline, || clock.next().unwrap(), || Ok(()))
    .unwrap_err()
}

// The time budget can also expire during selection or mixing. A free
// channel must stay empty, and the rejected interval must not be counted.
fn expired_before_send(control: &crate::Control, hardware: Option<&'static str>) -> io::Error {
    let (tx, rx) = sync_channel(1);
    let deadline = Instant::now();
    let mut pressure = queue::Pressure {
        mode: control.mode(),
        hardware,
        ..Default::default()
    };
    let before = control.frames();
    let error = control
        .present(
            before,
            (studio_platform::Yuv420Layout::I420, &[]),
            deadline,
            || deadline,
            false,
            || {
                pressure.submit(
                    &tx,
                    before,
                    deadline,
                    || deadline + Duration::from_micros(500),
                    || panic!("no retry"),
                )
            },
        )
        .unwrap_err();
    assert_eq!(control.frames(), before);
    assert!(rx.try_recv().is_err());
    assert_eq!(
        crate::PlayoutDeadline::from_error(&error),
        Some(crate::PlayoutDeadline::BeforeSubmission)
    );
    assert!(error.to_string().contains("before encoder submission"));
    assert!(!error.to_string().contains("queue full"));
    error
}

#[test]
fn initial_submission_timeout_requires_clean_shutdown_and_exact_drain() {
    let control = crate::Control::linux_recording(RecordingMode::Hd60, None, None);
    let empty = queue::finish_accepted(expired_before_send(&control, None), 0, 0, |_| panic!());
    assert!(!empty.to_string().contains("Saved"));
    control.submitted(12);
    let timeout = || expired_before_send(&control, None);
    let cleanup = studio_platform::after_capture_cleanup::<(), 1>(
        Err(timeout()),
        [Err(io::Error::other("audio close failed"))],
    )
    .unwrap_err();
    for error in [
        cleanup,
        io::Error::new(io::ErrorKind::TimedOut, timeout().to_string()),
    ] {
        let result = queue::finish_accepted(error, 12, 12, |_| panic!("untrusted timeout"));
        assert!(!result.to_string().contains("Saved"));
    }
    let incomplete = queue::finish_accepted(timeout(), 12, 11, |_| panic!("incomplete"));
    assert!(!control.suggests_30fps(&incomplete));
    let hardware = queue::finish_accepted(
        expired_before_send(&control, Some("vah264enc")),
        12,
        12,
        |_| Ok(1),
    );
    assert!(
        hardware
            .to_string()
            .contains("Saved all 12 submitted frames.")
    );
    assert!(!control.suggests_30fps(&hardware));
}

#[test]
#[ignore = "requires OpenH264, VisualOn AAC, FFmpeg, ffprobe and Python 3"]
fn late_first_attempt_keeps_only_previously_submitted_frames() -> io::Result<()> {
    let mode = RecordingMode::Hd60;
    let root = tempfile::tempdir()?;
    let path = root.path().join("late-handoff");
    let control = crate::Control::linux_recording(mode, None, None);
    let error =
        crate::record_with_progress::<()>(&path, std::num::NonZeroU32::MIN, &control, |session| {
            let encoder = encode_intervals(session, &control, 70)?;
            Err(queue::finish_accepted(
                expired_before_send(&control, None),
                control.frames(),
                encoder.frames,
                |n| encoder.finish(n),
            ))
        })
        .unwrap_err();
    assert_eq!(error.kind(), io::ErrorKind::TimedOut);
    assert!(control.suggests_30fps(&error));
    assert!(error.to_string().contains("Saved all 70 submitted frames."));
    assert_eq!(control.completed_segments(), 2);
    check_files(&path, mode, 70)
}

#[test]
#[ignore = "requires OpenH264, VisualOn AAC, FFmpeg, ffprobe and Python 3"]
fn late_poll_saves_only_the_prefix_before_the_failed_slot() -> io::Result<()> {
    let mode = RecordingMode::Hd30;
    let root = tempfile::tempdir()?;
    let path = root.path().join("late-poll");
    let control = crate::Control::linux_recording(mode, None, None);
    let error =
        crate::record_with_progress::<()>(&path, std::num::NonZeroU32::MIN, &control, |session| {
            let encoder = encode_intervals(session, &control, 36)?;
            let late = crate::linux_av::missed_wake(
                &control,
                mode,
                crate::PlayoutDeadline::AudioPoll(36),
                Duration::from_millis(15),
            );
            Err(queue::finish_accepted(
                late,
                control.frames(),
                encoder.frames,
                |n| encoder.finish(n),
            ))
        })
        .unwrap_err();
    assert!(error.to_string().contains("Saved all 36 submitted frames."));
    assert_eq!(error.kind(), io::ErrorKind::TimedOut);
    assert_eq!(control.completed_segments(), 2);
    assert_eq!(
        crate::PlayoutDeadline::from_error(&error),
        Some(crate::PlayoutDeadline::AudioPoll(36))
    );
    assert_eq!(control.published_video_duration().as_millis(), 1233);
    check_files(&path, mode, 36)
}

fn dispatch_overflow() -> io::Error {
    use studio_platform::linux::audio::{DispatchOverflow, Endpoint};
    io::Error::other(DispatchOverflow {
        endpoint: Endpoint::Microphone,
        queued_frames: 9216,
        incoming_frames: 512,
        queued_packets: 18,
        incoming_packets: 1,
    })
}

#[test]
fn late_or_untyped_dispatch_errors_cannot_authorize_publication() {
    let cleanup = studio_platform::after_capture_cleanup::<(), 1>(
        Err(queue::capture_failure(dispatch_overflow())),
        [Err(io::Error::other("portal close failed"))],
    )
    .unwrap_err();
    for error in [
        cleanup,
        dispatch_overflow(),
        queue::capture_failure(io::Error::other(dispatch_overflow().to_string())),
    ] {
        let error = queue::finish_accepted(error, 20, 20, |_| panic!("unexpected drain"));
        assert!(!error.to_string().contains("Saved"));
    }
    for (sent, encoded) in [(0, 0), (20, 19), (20, 21)] {
        let error = queue::finish_accepted(
            queue::capture_failure(dispatch_overflow()),
            sent,
            encoded,
            |_| panic!("unexpected drain"),
        );
        assert!(!error.to_string().contains("Saved"));
    }
    let error = queue::finish_accepted(queue::capture_failure(dispatch_overflow()), 20, 20, |_| {
        Err(io::ErrorKind::StorageFull.into())
    });
    assert_eq!(error.kind(), io::ErrorKind::StorageFull);
    assert!(!error.to_string().contains("Saved"));
}

#[test]
#[ignore = "requires OpenH264, VisualOn AAC, FFmpeg, ffprobe and Python 3"]
fn live_audio_overflow_preserves_submitted_media_without_authorizing_retry() -> io::Result<()> {
    use std::num::NonZeroU32;
    for (mode, frames) in [(RecordingMode::FullHd30, 116), (RecordingMode::Hd60, 70)] {
        let root = tempfile::tempdir()?;
        let path = root.path().join("audio-overflow");
        let control = crate::Control::linux_recording(mode, None, None);
        let error =
            crate::record_with_progress::<()>(&path, NonZeroU32::MIN, &control, |session| {
                let encoder = encode_intervals(session, &control, frames)?;
                Err(queue::finish_accepted(
                    queue::capture_failure(dispatch_overflow()),
                    control.frames(),
                    encoder.frames,
                    |n| encoder.finish(n),
                ))
            })
            .unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::Other);
        assert!(
            error
                .to_string()
                .contains("PipeWire audio dispatch queue full (microphone")
        );
        assert!(
            error
                .to_string()
                .contains(&format!("Saved all {frames} submitted frames."))
        );
        assert!(!control.suggests_30fps(&error));
        assert!(crate::input_retry_hint(&error).is_none());
        check_files(&path, mode, frames)?;
    }
    Ok(())
}

#[test]
#[ignore = "requires OpenH264, VisualOn AAC, FFmpeg, ffprobe and Python 3"]
fn late_video_preserves_381_accepted_full_hd_frames() -> io::Result<()> {
    let mode = RecordingMode::FullHd30;
    let root = tempfile::tempdir()?;
    let path = root.path().join("late-picture");
    let control = crate::Control::linux_recording(mode, None, None);
    let error =
        crate::record_with_progress::<()>(&path, std::num::NonZeroU32::MIN, &control, |session| {
            let encoder = encode_intervals(session, &control, 381)?;
            let lag = crate::recovery::load_error(mode, io::ErrorKind::Other, "Video lag.".into());
            Err(queue::finish_accepted(
                queue::preserve_submitted(lag),
                control.frames(),
                encoder.frames,
                |n| encoder.finish(n),
            ))
        })
        .unwrap_err();
    assert_eq!(
        crate::suggested_profile(&error),
        Some(crate::RecordingProfile::Hd30)
    );
    assert!(
        error
            .to_string()
            .contains("Saved all 381 submitted frames.")
    );
    assert_eq!(control.completed_segments(), 13);
    check_files(&path, mode, 381)
}

#[test]
fn only_an_intact_queue_failure_with_a_complete_drain_can_publish() {
    let mode = RecordingMode::Hd60;
    let control = crate::Control::linux_recording(mode, None, None);
    let timeout = || blocked(mode, None);
    let cleanup = studio_platform::after_capture_cleanup::<(), 1>(
        Err(timeout()),
        [Err(io::Error::other("portal close failed"))],
    )
    .unwrap_err();
    for error in [
        cleanup,
        io::Error::new(io::ErrorKind::TimedOut, timeout().to_string()),
        crate::playout::deadline_error(
            mode,
            None,
            crate::PlayoutDeadline::AudioPoll(20),
            Duration::ZERO,
        ),
        io::Error::new(
            io::ErrorKind::TimedOut,
            studio_platform::DeliveryStall::Screen,
        ),
    ] {
        let before = error.to_string();
        let error = queue::finish_accepted(error, 20, 20, |_| panic!("unexpected drain"));
        assert_eq!(error.to_string(), before);
    }
    for encoded in [0, 19, 21] {
        let error = queue::finish_accepted(timeout(), 20, encoded, |_| panic!("incomplete"));
        assert!(error.to_string().contains("Incomplete encoder drain"));
        assert!(!control.suggests_30fps(&error));
    }
    let empty = queue::finish_accepted(timeout(), 0, 0, |_| panic!("empty take"));
    assert!(!empty.to_string().contains("Saved"));
    let disk = queue::finish_accepted(
        timeout(),
        20,
        20,
        |_| Err(io::ErrorKind::StorageFull.into()),
    );
    assert_eq!(disk.kind(), io::ErrorKind::StorageFull);
    assert!(!disk.to_string().contains("Saved"));
    assert!(!control.suggests_30fps(&disk));
    let hardware = queue::finish_accepted(blocked(mode, Some("vah264enc")), 20, 20, |_| Ok(1));
    assert!(
        hardware
            .to_string()
            .contains("Saved all 20 submitted frames.")
    );
    assert!(!control.suggests_30fps(&hardware));
}

#[test]
#[ignore = "requires OpenH264, VisualOn AAC, FFmpeg, ffprobe and Python 3"]
fn queue_timeout_saves_only_accepted_intervals_and_keeps_retry_advice() -> io::Result<()> {
    use RecordingMode::{Hd30, Hd60};
    use std::num::NonZeroU32;

    for (mode, frames, segments) in [
        (Hd30, 13, 1),
        (Hd60, 13, 1),
        (Hd60, 59, 2),
        (Hd60, 70, 2),
        (Hd60, 419, 7),
    ] {
        let root = tempfile::tempdir()?;
        let path = root.path().join("take");
        let control = crate::Control::linux_recording(mode, None, None);
        let error =
            crate::record_with_progress::<()>(&path, NonZeroU32::MIN, &control, |session| {
                let encoder = encode_intervals(session, &control, frames)?;
                Err(queue::finish_accepted(
                    blocked(mode, None),
                    control.frames(),
                    encoder.frames,
                    |n| encoder.finish(n),
                ))
            })
            .unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::TimedOut);
        assert_eq!(
            crate::PlayoutDeadline::from_error(&error),
            Some(crate::PlayoutDeadline::EncoderQueue)
        );
        assert_eq!(control.suggests_30fps(&error), mode == Hd60);
        assert_eq!(control.completed_segments(), segments);
        assert_eq!(
            control.published_video_duration().as_nanos(),
            u128::from(frames + lead_frames(mode)) * 1_000_000_000 / u128::from(mode.fps())
        );
        assert_eq!(
            control.published_video_report(),
            Some(format!(
                "Published video {} segments={segments} duration_ms={}",
                mode.name(),
                (frames + lead_frames(mode)) * 1000 / mode.fps()
            ))
        );
        let timing = control.slowest_finalization().unwrap();
        assert!((1..=segments).contains(&timing.segment));
        assert!(control.next_attempt().slowest_finalization().is_none());
        assert!(control.next_attempt().published_video_duration().is_zero());
        let message = error.to_string();
        assert!(message.contains(&format!("Saved all {frames} submitted frames.")));
        assert!(!message.contains(".partial.mp4"));
        let failure = crate::segment_trial::tests::failure_report(&control, &error);
        let report = crate::segment_trial::tests::inspect_segments(
            "linux_segments.py",
            &path,
            mode.name(),
            Some(&failure),
        );
        // A one-picture final file has a single distinct seek target.
        assert_eq!(
            report["verified_seeks"],
            if frames == 59 { 5 } else { segments * 4 }
        );
        assert_eq!(report["saved_frames"], frames);
        assert_eq!(report["frames"], frames + lead_frames(mode));
        assert_eq!(report["segments"], segments);
        assert_eq!(
            report["reported_published_ms"],
            (frames + lead_frames(mode)) * 1000 / mode.fps()
        );
    }
    Ok(())
}

fn encode_intervals(
    session: RecordingSession,
    control: &crate::Control,
    frames: u32,
) -> io::Result<Encoder> {
    let mode = control.mode();
    let mut encoder = Encoder::open_with(session, None)?;
    for slot in 0..frames {
        // The synthetic frames have neutral chroma in either layout.
        let (picture, audio) = crate::test_signal::frame(slot, mode);
        encoder.frame(
            encoder.codecs.layout(),
            picture,
            &audio[..mode.ticks_per_frame() as usize],
            Duration::ZERO,
        )?;
        control.submitted(slot + 1);
    }

    Ok(encoder)
}

fn check_files(path: &Path, mode: RecordingMode, frames: u32) -> io::Result<()> {
    let status = Command::new("python3")
            .current_dir(Path::new(env!("CARGO_MANIFEST_DIR")).join("../../benches"))
            .args(["-B", "-c", r#"
import pathlib, sys
from pipewire_av import inspect_recorded_segment, MODES
folder, profile, total = sys.argv[1:]
paths = sorted(pathlib.Path(folder).iterdir())
segments = [inspect_recorded_segment(path, profile, rotating=path != paths[-1]) for path in paths]
assert sum(s['video_packets'] for s in segments) == int(total)
assert sum(s['audio_packets'] for s in segments) == (int(total) * MODES[profile].step + 1023) // 1024
"#])
            .arg(path).arg(mode.name()).arg((frames + lead_frames(mode)).to_string())
            .status()?;
    assert!(status.success());
    Ok(())
}

#[test]
#[ignore = "requires OpenH264, VisualOn AAC, FFmpeg, ffprobe and Python 3"]
fn salvaged_queue_timeout_survives_a_separate_retry_or_cancel() -> io::Result<()> {
    use crate::{Control, Retry, record_with_progress, with_retry_policy};
    use RecordingMode::{Hd30, Hd60};
    use std::{fs, num::NonZeroU32};

    use crate::segment_trial::tests::{failure_report, inspect_segments};

    // At 59 submissions the two black pictures push the published duration
    // past one second. They must not consume another second of retry time.
    // The last two rows replay the two observed five-second deadlines.
    for (frames, limit, budget, segments, cancel) in [
        (70, 3, 1, 2, true),
        (70, 3, 1, 2, false),
        (59, 3, 2, 2, true),
        (59, 3, 2, 2, false),
        (211, 5, 1, 4, false),
        (263, 5, 0, 5, false),
    ] {
        let root = tempfile::tempdir()?;
        let first = root.path().join("first");
        let next = root.path().join("retry");
        let control = Control::linux_recording(Hd60, None, None);
        let snapshot = || {
            (1..=segments)
                .map(|n| fs::read(first.join(format!("{n:05}.mp4"))))
                .collect::<io::Result<Vec<_>>>()
        };
        let mut original = None;
        let mut failure = None;
        let mut calls = 0;
        let result = with_retry_policy(
            &first,
            Some(Retry::At30Fps(&next)),
            limit,
            &control,
            |path, seconds, attempt| {
                calls += 1;
                assert_eq!(attempt.frames(), 0);
                assert!(attempt.published_video_duration().is_zero());
                if path == first {
                    assert_eq!((seconds, attempt.mode()), (limit, Hd60));
                    let error =
                        record_with_progress::<()>(path, NonZeroU32::MIN, attempt, |session| {
                            let encoder = encode_intervals(session, attempt, frames)?;
                            Err(queue::finish_accepted(
                                blocked(Hd60, None),
                                attempt.frames(),
                                encoder.frames,
                                |n| encoder.finish(n),
                            ))
                        })
                        .unwrap_err();
                    original = Some(snapshot()?);
                    failure = Some(failure_report(attempt, &error));
                    return Err(error);
                }
                assert_ne!(budget, 0);
                assert_eq!(
                    (path, seconds, attempt.mode()),
                    (next.as_path(), budget, Hd30)
                );
                if cancel {
                    return Ok(None);
                }
                record_with_progress(path, NonZeroU32::MIN, attempt, |session| {
                    let count = seconds * Hd30.fps();
                    let encoder = encode_intervals(session, attempt, count)?;
                    encoder.finish(count).map(Some)
                })
            },
            |error, remaining| {
                assert!(remaining > 0);
                assert_eq!(remaining, budget);
                assert!(
                    error
                        .to_string()
                        .contains(&format!("Saved all {frames} submitted frames."))
                );
            },
        );
        assert_eq!(calls, if budget == 0 { 1 } else { 2 });
        if cancel || budget == 0 {
            let kind = if cancel {
                io::ErrorKind::Interrupted
            } else {
                io::ErrorKind::TimedOut
            };
            assert_eq!(result.unwrap_err().kind(), kind);
            assert!(!next.exists());
        } else {
            assert_eq!(result?, Some((next.as_path(), budget + 1)));
            let saved = inspect_segments("linux_segments.py", &next, Hd30.name(), None);
            assert_eq!(saved["captured_frames"], budget * 30);
            assert_eq!(
                saved["audio_packets"],
                (budget * 48000 + 1600).div_ceil(1024)
            );
        }
        assert_eq!(control.completed_segments(), segments);
        assert_eq!(fs::read_dir(&first)?.count(), segments as usize);
        assert!(
            original.unwrap() == snapshot()?,
            "replacement changed original MP4s"
        );
        let saved = inspect_segments(
            "linux_segments.py",
            &first,
            Hd60.name(),
            Some(&failure.unwrap()),
        );
        let ticks = frames * 800 + 1600;
        assert_eq!(saved["saved_frames"], frames);
        assert_eq!(saved["reported_published_ms"], ticks / 48);
        assert_eq!(saved["audio_packets"], ticks.div_ceil(1024));
        assert_eq!(saved["audio_excess_frames"], (1024 - ticks % 1024) % 1024);
        if frames == 59 {
            assert_eq!(saved["verified_seeks"], 5);
        }
    }
    Ok(())
}

#[test]
#[ignore = "requires OpenH264 and VisualOn AAC"]
fn publication_collision_during_queue_drain_vetoes_the_replacement() -> io::Result<()> {
    use crate::{Control, Retry, record_with_progress, with_retry_policy};
    use std::{fs, num::NonZeroU32};

    let root = tempfile::tempdir()?;
    let first = root.path().join("original");
    let next = root.path().join("replacement");
    let mode = RecordingMode::Hd60;
    let control = Control::linux_recording(mode, None, None);
    let destination = first.join("00002.mp4");
    let error = with_retry_policy::<()>(
        &first,
        Some(Retry::At30Fps(&next)),
        5,
        &control,
        |path, _, attempt| {
            assert_eq!(path, first);
            record_with_progress(path, NonZeroU32::MIN, attempt, |session| {
                let encoder = encode_intervals(session, attempt, 70)?;
                assert_eq!(attempt.completed_segments(), 1);
                fs::write(&destination, b"unrelated file")?;
                Err(queue::finish_accepted(
                    blocked(mode, None),
                    attempt.frames(),
                    encoder.frames,
                    |n| encoder.finish(n),
                ))
            })
        },
        |_, _| panic!("must not retry an output failure"),
    )
    .unwrap_err();
    assert_eq!(error.kind(), io::ErrorKind::AlreadyExists);
    let message = error.to_string();
    assert!(message.contains("encoder queue full"));
    assert!(message.contains("00002.partial.mp4 was finalized and synced"));
    assert_eq!(message.matches("Recording directory:").count(), 1);
    assert!(!message.contains("Saved all"));
    assert_eq!(control.published_video_duration(), Duration::from_secs(1));
    assert_eq!(control.completed_segments(), 1);
    assert_eq!(fs::read(destination)?, b"unrelated file");
    assert!(first.join("00002.partial.mp4").is_file());
    assert!(!next.exists());
    Ok(())
}
