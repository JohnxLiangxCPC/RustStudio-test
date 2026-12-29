//! Native software encoder worker. Frames are owned CPU copies; D3D11 and
//! WASAPI leases never leave the capture thread.

use crate::{
    aac::AacInput,
    encoder_queue::{self, Pressure, Vacancies, WindowsItem},
    playout::{MAX_LATENESS, deadline_error},
};
use std::{
    io,
    path::Path,
    sync::{Arc, mpsc},
    thread,
    time::{Duration, Instant},
};
use studio_core::recording::RecordingSession;
use studio_media::{Stereo, codec::Track};
use studio_platform::windows::encoder::{AAC_FRAMES, FRAME_TICKS, Sample, SoftwareCodecs};

#[cfg(test)]
mod preroll;
#[cfg(test)]
mod retry_mix;

struct Input {
    video: Arc<Vec<u8>>,
    audio: Box<[Stereo; FRAME_TICKS as usize]>,
}

struct Queue {
    tx: mpsc::SyncSender<(Instant, WindowsItem<Input>)>,
    vacancies: Vacancies,
}

impl Queue {
    // Only synthetic offline producers may block without a deadline.
    fn offline(&self, input: Input) -> io::Result<()> {
        self.tx
            .send((Instant::now(), WindowsItem::Frame(input)))
            .map_err(|_| io::ErrorKind::BrokenPipe.into())
    }
}

fn write_video(output: &mut RecordingSession, packets: Vec<Sample>) -> io::Result<()> {
    for packet in packets {
        output.push(Track::Video, packet.ticks, packet.bytes)?;
    }
    Ok(())
}

fn encode(
    mut output: RecordingSession,
    inputs: mpsc::Receiver<(Instant, WindowsItem<Input>)>,
    notify: mpsc::SyncSender<()>,
    ready: mpsc::SyncSender<()>,
    frames: u32,
    live: Option<crate::Control>,
) -> io::Result<Option<u32>> {
    // Keep all Media Foundation work on this MTA worker. Offline segment
    // trials use their own generated input and have no real-time deadline.
    let checked = if let Some(control) = live {
        let Some(preflight) = crate::software_check::windows::run(&control)? else {
            return Ok(Some(0));
        };
        Some((control, preflight))
    } else {
        None
    };
    let mut codecs = SoftwareCodecs::open_for(output.profile_30()?)?;
    output.header(&codecs.sequence_header()?)?;
    let mut clock = crate::software_check::windows::AacClock::default();
    let mut write_audio = |output: &mut RecordingSession, packets: Vec<Sample>| -> io::Result<()> {
        let leading = output.aac_leading_frames().unwrap_or(0);
        for packet in packets {
            if let Some(ticks) = clock.presentation(packet.ticks, &packet.bytes, leading)? {
                output.push(Track::Audio, ticks, packet.bytes)?;
            }
        }
        Ok(())
    };
    // Warm up the AAC transform exactly once. MP4 retains the coded silence
    // before time zero and carries decoder history over subsequent cuts.
    // The shared MP4/FLV diagnostic has no edit list or extra input.
    if let Some(leading) = output.aac_leading_frames() {
        if leading as usize != AAC_FRAMES {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "unexpected AAC preroll",
            ));
        }
        write_audio(&mut output, codecs.audio(&[[0.0; 2]; AAC_FRAMES])?)?;
    }
    let checked_live = checked.is_some();
    let progress = if let Some((control, preflight)) = checked {
        if control.stop_requested() {
            return Ok(Some(0));
        }
        control.encoder_ready(crate::RecordingEncoder::MediaFoundationSoftware { preflight })?;
        eprintln!(
            "Software preflight: 32 video frames and 50 AAC blocks in {:.3} ms (Microsoft H.264 + AAC)",
            preflight.as_secs_f64() * 1000.0
        );
        Some(control.track_queue(encoder_queue::WINDOWS_CAPACITY)?)
    } else {
        None
    };
    ready
        .send(())
        .map_err(|_| io::Error::from(io::ErrorKind::BrokenPipe))?;
    let mut pcm = AacInput::default();
    let mut received = 0;
    let mut request_keys = true;
    // Only an explicit end marker permits the last segment to be published.
    let mut longest_wait = Duration::ZERO;
    loop {
        // A disconnect without a finish marker must not finalize the
        // partial segment or mask a real codec error.
        let Ok((sent, input)) = inputs.recv() else {
            return Ok(None);
        };
        let Some(input) = input.into_frame(received)? else {
            break;
        };
        let _active = progress.as_ref().map(|worker| worker.received());
        let _ = notify.try_send(());
        longest_wait = longest_wait.max(sent.elapsed());
        if received >= frames {
            return Err(io::Error::other("too many capture frames"));
        }
        // The first picture is already an IDR on a new transform. Older
        // encoders may only provide periodic IDRs on their own schedule.
        if request_keys
            && received != 0
            && output.keyframe_due(received)
            && let Err(error) = codecs.request_keyframe()
        {
            eprintln!(
                "H.264 keyframe request failed at frame {received}: {error}. Waiting for encoder IDRs for subsequent cuts."
            );
            request_keys = false;
        }
        received += 1;
        write_video(&mut output, codecs.video(&input.video)?)?;
        pcm.push(&input.audio[..], |block| {
            write_audio(&mut output, codecs.audio(block)?)
        })?;
    }
    if received == 0 {
        return Ok(Some(0));
    }
    if checked_live {
        eprintln!(
            "Windows encoder: {received} frames, max queue wait {:.3} ms",
            longest_wait.as_secs_f64() * 1000.0
        );
    }
    pcm.finish(|block| write_audio(&mut output, codecs.audio(block)?))?;
    let drained = codecs.finish_timed()?;
    let tail = drained.video.len();
    write_video(&mut output, drained.video)?;
    write_audio(&mut output, drained.audio)?;
    let segments = output.finish(received)?;
    if checked_live || cfg!(test) {
        let timing = drained.timing;
        eprintln!(
            "Media Foundation frames={} nv12_bytes={} prepare_ns={} encode_ns={} peak_ns={} over_budget={} drain_ns={} drain_samples={tail}",
            timing.frames,
            timing.copied_bytes,
            timing.prepare.as_nanos(),
            timing.encode.as_nanos(),
            timing.peak.as_nanos(),
            timing.over_budget,
            drained.video_time.as_nanos()
        );
    }
    Ok(Some(segments))
}

fn run(
    output: RecordingSession,
    frames: u32,
    live: Option<&crate::Control>,
    produce: impl FnOnce(Queue) -> io::Result<()>,
) -> io::Result<u32> {
    run_worker(
        output,
        frames,
        live.cloned(),
        || live.map_or(0, crate::Control::frames),
        produce,
    )
}

fn run_worker(
    output: RecordingSession,
    frames: u32,
    worker_control: Option<crate::Control>,
    submitted: impl FnOnce() -> u32,
    produce: impl FnOnce(Queue) -> io::Result<()>,
) -> io::Result<u32> {
    let (tx, rx) = mpsc::sync_channel(encoder_queue::WINDOWS_CAPACITY);
    let (notify, vacancies) = encoder_queue::vacancies();
    let (ready, started) = mpsc::sync_channel(0);
    let worker = thread::Builder::new()
        .name("software-encoder".into())
        .spawn(move || encode(output, rx, notify, ready, frames, worker_control))?;
    let capture = if started.recv().is_ok() {
        produce(Queue {
            tx: tx.clone(),
            vacancies,
        })
    } else {
        Err(io::Error::from(io::ErrorKind::BrokenPipe))
    };
    encoder_queue::windows_stop(capture, submitted(), tx, || {
        worker
            .join()
            .unwrap_or_else(|_| Err(io::Error::other("encoder worker panicked")))
    })
}

/// Exercise the entire codec and muxing path without requesting capture.
pub fn synthetic(path: &Path) -> io::Result<()> {
    run_synthetic(path, false)
}

pub fn synthetic_with_lead(path: &Path) -> io::Result<()> {
    run_synthetic(path, true)
}

fn run_synthetic(path: &Path, with_lead: bool) -> io::Result<()> {
    let session = RecordingSession::diagnostic(path)?.with_audio_bitrate(crate::AAC_BITRATE)?;
    session.preflight(60, studio_platform::windows::available_space)?;
    let count = run(session, 60, None, |tx| {
        for i in 0..60 {
            let (nv12, audio) = crate::test_signal::windows_trial(i, with_lead);
            tx.offline(Input {
                video: Arc::new(nv12),
                audio,
            })?;
        }
        Ok(())
    })?;
    println!(
        "{}: {count} synthetic MP4 segment(s) and shared.flv",
        path.display()
    );
    Ok(())
}

/// Exercise the live recording worker, segment rotation and drain without
/// opening WGC or WASAPI. Block on the bounded queue for offline generation.
pub fn synthetic_segments(path: &Path, profile: crate::RecordingProfile) -> io::Result<()> {
    use crate::segment_trial::{TRIAL_FRAMES, generate};
    let control = crate::Control::with_profile(profile);
    let count =
        crate::record_with_progress(path, std::num::NonZeroU32::MIN, &control, |session| {
            session.preflight(TRIAL_FRAMES, studio_platform::windows::available_space)?;
            let count = run(session, TRIAL_FRAMES, None, |tx| {
                generate(profile, |_, image, pcm| {
                    tx.offline(Input {
                        video: Arc::new(image.to_vec()),
                        audio: Box::new(*pcm),
                    })
                })
            })?;
            if count != 3 {
                return Err(io::Error::other(format!(
                    "Expected three MP4 files at one-second keyframe intervals, got {count}."
                )));
            }
            Ok(count)
        })?;
    println!(
        "Media Foundation {} frames={TRIAL_FRAMES} segments={count}",
        profile.name()
    );
    Ok(())
}

#[test]
#[ignore = "requires Media Foundation, FFmpeg, ffprobe and Python 3 on Windows"]
fn windows_worker_finishes_counted_deadline_without_source_selection() {
    use crate::{Control, RecordingProfile, segment_trial};
    use std::num::NonZeroU32;
    for profile in [RecordingProfile::Hd30, RecordingProfile::FullHd30] {
        let root = tempfile::tempdir().unwrap();
        let path = root.path().join("deadline");
        let control = Control::with_profile(profile);
        let error = crate::record_with_progress(&path, NonZeroU32::MIN, &control, |session| {
            // Offline producer: use the native encoder and its real end marker
            // without a picker, live devices or a machine-speed preflight.
            run_worker(
                session,
                segment_trial::TRIAL_FRAMES,
                None,
                || control.frames(),
                |queue| {
                    segment_trial::generate(profile, |index, image, pcm| {
                        let input = Input {
                            video: Arc::new(image.to_vec()),
                            audio: Box::new(*pcm),
                        };
                        if index == 59 {
                            let due = Instant::now();
                            return Pressure {
                                mode: profile.mode(),
                                ..Default::default()
                            }
                            .submit(
                                &queue.tx,
                                WindowsItem::Frame(input),
                                due,
                                || due + Duration::from_millis(1),
                                || panic!("late interval was retried"),
                            );
                        }
                        queue.offline(input)?;
                        control.submitted(index + 1);
                        Ok(())
                    })
                },
            )
        })
        .unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::TimedOut, "{error}");
        assert!(
            error.to_string().contains("Saved all 59 submitted frames."),
            "{error}"
        );
        assert_eq!(control.frames(), 59);
        assert_eq!(control.completed_segments(), 2);
        segment_trial::tests::verify_deadline(&path, &control, &error);
    }
}

#[test]
#[ignore = "requires Media Foundation, FFmpeg, ffprobe and Python 3 on Windows"]
fn interrupted_windows_worker_preserves_first_segment() {
    use crate::{RecordingProfile, segment_trial};
    use studio_platform::DeliveryStall;
    for (profile, stall) in [
        (RecordingProfile::Hd30, DeliveryStall::Screen),
        (RecordingProfile::FullHd30, DeliveryStall::Microphone),
    ] {
        let tmp = tempfile::tempdir().unwrap();
        let path = tmp.path().join("interrupted");
        let retry = tmp.path().join("retry");
        let control = crate::Control::with_profile(profile);
        let mut failure = None;
        let mut completion = None;
        let (saved, count) = crate::with_recovery(
            &path,
            Some(&retry),
            5,
            &control,
            |destination, seconds, current| {
                let first = destination == path;
                assert_eq!(seconds, if first { 5 } else { 3 });
                assert_eq!(current.frames(), 0);
                assert_eq!(current.completed_segments(), 0);
                let count = crate::record_with_progress(
                    destination,
                    std::num::NonZeroU32::MIN,
                    current,
                    |session| {
                        run(session, seconds * 30, None, |tx| {
                            let mut usage = crate::control::PictureTracker::new(current);
                            segment_trial::generate(profile, |index, image, pcm| {
                                // Close the first queue without a finalization marker.
                                // The replacement must drain a fresh pair of codecs.
                                if first && index == 59 {
                                    return Err(io::Error::new(io::ErrorKind::TimedOut, stall));
                                }
                                tx.offline(Input {
                                    video: Arc::new(image.to_vec()),
                                    audio: Box::new(*pcm),
                                })?;
                                current.submitted(index + 1);
                                usage.observe(u64::from(index) * 1600);
                                if !first && index + 1 == segment_trial::TRIAL_FRAMES {
                                    current.stop();
                                }
                                Ok(())
                            })
                        })
                    },
                )?;
                assert_eq!(current.frames(), segment_trial::TRIAL_FRAMES);
                assert_eq!(current.completed_segments(), count);
                completion = Some(segment_trial::tests::replacement_report(current));
                Ok(Some(count))
            },
            |error, remaining| {
                assert_eq!(remaining, 3);
                assert_eq!(control.frames(), 59);
                assert_eq!(control.completed_segments(), 1);
                assert_eq!(DeliveryStall::from_error(error), Some(stall));
                let report = error.to_string();
                assert!(report.contains(&stall.to_string()), "{report}");
                assert!(report.contains("Published MP4: 00001.mp4"), "{report}");
                assert!(report.contains("00002.partial.mp4"), "{report}");
                assert!(!retry.exists());
                failure = Some(segment_trial::tests::retry_report(
                    &control, error, 5, remaining,
                ));
            },
        )
        .unwrap()
        .unwrap();
        assert_eq!(saved, retry);
        assert_eq!(count, 3);
        assert_eq!(control.completed_segments(), 1);
        let failure = failure.unwrap();
        segment_trial::tests::verify_recovery(
            &path,
            &retry,
            &failure,
            &completion.unwrap(),
            59,
            30,
        );
        segment_trial::tests::verify(&path, profile, Some(&failure));
        segment_trial::tests::verify(&retry, profile, None);
    }
}

pub fn capture(
    session: RecordingSession,
    path: &Path,
    frames: u32,
    cursor: bool,
    control: &crate::Control,
) -> io::Result<crate::Outcome> {
    use crate::{
        audio_probe::Inputs,
        playout::{Audio, Pictures, readback::Buffers},
    };
    use studio_platform::windows::{Source, readback::Readback};

    let profile = session.profile_30()?;
    let mut shared = Default::default();
    let mut totals = Default::default();
    let mut picker_cancelled = false;
    let mut pressure = Pressure {
        control: Some(control),
        mode: profile.mode(),
        ..Pressure::default()
    };
    let mut record = |queue: Queue, source: &mut Source, devices: &mut Inputs| {
        let mut readback = Readback::default();
        let mut buffers = Buffers::new(profile);
        let mut launched = Instant::now();
        let mut pictures = Pictures::new();
        let mut usage = crate::control::PictureTracker::new(control);
        let mut epoch = None;
        let mut audio_start = None;
        let mut next = 0u32;
        let mut waiting = control.waiting();
        while (waiting || next < frames) && !control.stopping(if waiting { 0 } else { next }) {
            if waiting && !control.waiting() {
                waiting = false;
                next = 0;
                epoch = None;
                audio_start = None;
                pictures = Pictures::new();
                devices.reset_timeline();
                launched = Instant::now();
            }
            if let Some(first) = devices.poll()? {
                audio_start.get_or_insert(first);
            }
            let wait = Duration::from_millis(3);
            source.poll_frame(wait, |info, surface| {
                let Some(first) = audio_start else {
                    return Ok(());
                };
                let stamp = u64::try_from(i128::from(info.ticks) * 48_000 / 10_000_000)
                    .map_err(|_| io::Error::other("invalid WGC timestamp"))?;
                // Discard queued images from before both audio inputs were ready.
                if stamp < first && epoch.is_none() {
                    return Ok(());
                }
                let (origin, _, _) =
                    epoch.get_or_insert_with(|| (stamp, Instant::now(), Audio::new(stamp)));
                if let Some(elapsed) = stamp.checked_sub(*origin)
                    && (waiting || elapsed < u64::from(frames) * u64::from(FRAME_TICKS))
                {
                    pictures.offer(u64::from(next), elapsed, || {
                        let nv12 =
                            buffers.convert(|out| readback.convert_for(profile, surface, out))?;
                        Ok((elapsed, info.received, nv12))
                    })?;
                }
                Ok(())
            })?;
            let Some((_, clock, audio)) = &mut epoch else {
                if launched.elapsed() > Duration::from_secs(5) {
                    return Err(devices.startup_error("five", "no synchronized WGC and WASAPI input within five seconds. Check the selected window and timestamps"));
                }
                continue;
            };
            // Derive every deadline from the first picture, avoiding cumulative rounding.
            let target = |slot: u64| {
                Duration::from_millis(50) + Duration::from_nanos((slot + 1) * 1_000_000_000 / 30)
            };
            let deadline = target(u64::from(next));
            let Some(late) = clock.elapsed().checked_sub(deadline) else {
                continue;
            };
            if late > MAX_LATENESS {
                return Err(encoder_queue::preserve_submitted(deadline_error(
                    profile,
                    None,
                    crate::PlayoutDeadline::SourcePoll,
                    late - MAX_LATENESS,
                )));
            }
            devices.poll()?;
            let (stamp, receipt, video) = pictures.take(u64::from(next))?;
            let mut samples = audio.read(|first| devices.sum_for_playout(first))?;
            control.present(
                next,
                (studio_platform::Yuv420Layout::Nv12, &video),
                receipt,
                || *clock + target(u64::from(next) + 1),
                waiting,
                || {
                    let clipping = studio_core::audio::limit_interval(&mut samples[..]);
                    let input = Input {
                        video: Arc::clone(&video),
                        audio: samples,
                    };
                    let limit = *clock + deadline + MAX_LATENESS;
                    pressure.submit(
                        &queue.tx,
                        WindowsItem::Frame(input),
                        limit,
                        Instant::now,
                        || queue.vacancies.wait(limit, |_| devices.poll().map(drop)),
                    )?;
                    control.accept_audio(next, clipping);
                    usage.observe(stamp);
                    Ok(())
                },
            )?;
            next += 1;
        }
        if !waiting && next > 0 && !devices.received_both() {
            return Err(io::Error::other("missing system or microphone samples"));
        }
        shared = devices.shared_losses().longest_breakdown();
        totals = devices.shared_losses().totals();
        Ok(())
    };
    let result = run(session, frames, Some(control), |queue| {
        // The original capture thread enters the picker only after the
        // disposable test and the fresh recording transforms are ready.
        if control.stopping(0) {
            return Ok(());
        }
        let microphone = match control.microphone_pin() {
            Some(pin) if pin.is_bound() => "the previously selected microphone",
            Some(_) => "the default microphone (kept for subsequent attempts)",
            None => "the default microphone",
        };
        eprintln!(
            "Select a screen or window to record with default system audio and {microphone}. Software H.264 {} + AAC, {} s.",
            profile.name(),
            frames / 30
        );
        let Some(mut source) = Source::pick(cursor)? else {
            picker_cancelled = true;
            return Ok(());
        };
        if control.stopping(0) {
            return source.shutdown();
        }
        let capture = match Inputs::open(control) {
            Ok(mut devices) => {
                let result = record(queue, &mut source, &mut devices);
                studio_platform::after_capture_cleanup(result, [devices.shutdown()])
            }
            Err(error) => Err(error),
        };
        studio_platform::after_capture_cleanup(capture, [source.shutdown()])
    });
    if pressure.recovered != 0 {
        eprintln!(
            "Encoder queue recovered on {} intervals, longest retry {:.3} ms",
            pressure.recovered,
            pressure.longest.as_secs_f64() * 1000.0
        );
    }
    let count = result?;
    if count == 0 {
        if picker_cancelled {
            println!("Selection cancelled. No audio or recording started.");
        } else {
            println!("Stopped before the first frame. No MP4 published.");
        }
        return Ok(crate::Outcome::Cancelled);
    }
    println!(
        "{}",
        crate::audio_probe::mix_gap_summary(
            control.longest_incomplete_gap(),
            control.longest_shared_gap(),
            shared,
            totals
        )
    );
    println!("{}: {count} completed MP4 segment(s)", path.display());
    Ok(crate::Outcome::Saved { segments: count })
}

#[test]
fn windows_preflight_stop_skips_codecs_and_source_selection() {
    let root = tempfile::tempdir().unwrap();
    let path = root.path().join("cancelled");
    let control = crate::Control::with_preview();
    control.stop();
    let session =
        RecordingSession::with_profile(&path, std::num::NonZeroU32::MIN, control.profile())
            .unwrap();
    let count = run(session, 30, Some(&control), |_| panic!("opened picker")).unwrap();
    assert_eq!(count, 0);
    assert_eq!(control.encoder(), None);
    assert!(!path.exists());
}

#[test]
#[ignore = "requires Windows Media Foundation software H.264 and AAC"]
fn windows_preflight_gates_the_picker_without_any_capture() {
    use crate::{Control, RecordingProfile};
    for profile in [RecordingProfile::Hd30, RecordingProfile::FullHd30] {
        let root = tempfile::tempdir().unwrap();
        let path = root.path().join("unselected");
        let control = Control::preview_for(profile);
        let mut ready = false;
        let result =
            crate::record_with_progress(&path, std::num::NonZeroU32::MIN, &control, |session| {
                run(session, 30, Some(&control), |_| {
                    ready = true;
                    let elapsed = control.software_preflight().unwrap();
                    assert!(!elapsed.is_zero());
                    crate::software_check::check_budget(&control, elapsed)?;
                    assert!(control.waiting());
                    Ok(())
                })
            });
        match result {
            Ok(0) => assert!(ready),
            Err(error) if error.kind() == io::ErrorKind::TimedOut => {
                assert!(!ready && control.encoder().is_none());
                assert!(error.to_string().contains("preflight exceeded"));
                assert_eq!(
                    crate::suggested_profile(&error),
                    (profile == RecordingProfile::FullHd30).then_some(RecordingProfile::Hd30)
                );
                eprintln!(
                    "{} failed the software throughput check: {error}",
                    profile.name()
                );
            }
            other => panic!("Unexpected preflight outcome: {other:?}"),
        }
        assert_eq!(control.frames(), 0);
        assert_eq!(control.completed_segments(), 0);
        assert!(!path.exists());
    }
}

#[test]
#[ignore = "requires Windows Media Foundation, FFmpeg, ffprobe and Python 3"]
fn windows_minute_reports_input_and_drain_times_720p30() {
    windows_minute(crate::RecordingProfile::Hd30);
}

#[test]
#[ignore = "requires Windows Media Foundation, FFmpeg, ffprobe and Python 3"]
fn windows_minute_reports_input_and_drain_times_1080p30() {
    windows_minute(crate::RecordingProfile::FullHd30);
}

#[cfg(test)]
fn windows_minute(profile: crate::RecordingProfile) {
    use crate::{
        Control,
        segment_trial::minute::{self, FRAMES},
    };
    use std::num::NonZeroU32;
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("minute");
    let control = Control::with_profile(profile);
    let start = Instant::now();
    let segments =
        crate::record_with_progress(&path, NonZeroU32::new(30).unwrap(), &control, |session| {
            session.preflight(FRAMES, studio_platform::windows::available_space)?;
            run(session, FRAMES, None, |tx| {
                minute::feed(profile, |_, image, pcm| {
                    tx.offline(Input {
                        video: Arc::new(image.to_vec()),
                        audio: Box::new(*pcm),
                    })
                })
            })
        })
        .unwrap();
    let elapsed = start.elapsed();
    assert_eq!(segments, 2);
    // Report the independent whole-file result even if a later seek fails.
    let verified = minute::continuous(&path, profile);
    assert_eq!(verified["aac_leading_frames"], AAC_FRAMES);
    assert_eq!(
        verified["audio_packets"],
        1 + (FRAMES * FRAME_TICKS).div_ceil(1024)
    );
    println!(
        "Minute {} hardware=false elapsed_ns={} decoded={verified}",
        profile.name(),
        elapsed.as_nanos()
    );
    let seeks = minute::verify(&path, profile);
    assert_eq!(seeks["audio_packets"], verified["audio_packets"]);
}
