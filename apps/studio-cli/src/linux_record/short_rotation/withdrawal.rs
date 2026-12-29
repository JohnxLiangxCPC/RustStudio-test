//! Isolated PipeWire inputs with generated video. Keep the last confirmed
//! segment separate from an interrupted, unfinalized successor.
mod coverage;
use super::*;
use crate::audio_probe::Inputs;
use std::sync::mpsc::sync_channel;
use std::{env, path::PathBuf, sync::Arc, thread};
use studio_platform::linux::audio::{AudioFailure, MicrophonePin};
use studio_platform::linux::video::ENCODER_QUEUE_CAPACITY;

#[test]
#[ignore = "run through benches/pipewire_pin_retry.py --interrupted-mp4"]
fn last_published_audio() -> io::Result<()> {
    assert_eq!(
        env::var("PIPEWIRE_REMOTE").unwrap(),
        "ruststudio-audio-test"
    );
    let root = PathBuf::from(env::var_os("PIPEWIRE_RUNTIME_DIR").unwrap());
    assert_eq!(root.as_os_str(), env::var_os("XDG_RUNTIME_DIR").unwrap());
    let mode = match env::var("TEST_RATE").unwrap().as_str() {
        "30" => RecordingMode::Hd30,
        "60" => RecordingMode::Hd60,
        _ => panic!("unsupported rate"),
    };
    let cuts = match env::var("TEST_EVENT").unwrap().as_str() {
        "hide" => 1,
        "destroy" => 2,
        _ => panic!("unsupported event"),
    };
    let edited = env::var("TEST_EDITS").unwrap() == "1";
    let path = root.join("take");
    let pin = Arc::new(MicrophonePin::require_continuous_presence());
    let control = crate::Control::linux_recording(mode, None, Some(pin.clone()));
    let control = if edited {
        control.with_linux_aac_edits().unwrap()
    } else {
        control
    };
    let step = mode.ticks_per_frame() as usize;
    let full = env::var("TEST_BACKLOG").as_deref() == Ok("1");
    let queued = if full {
        ENCODER_QUEUE_CAPACITY as u32
    } else {
        0
    };
    // Hold the worker before the cut with a full queue, or just after
    // encoding the last submitted picture in the empty-queue control.
    // Match the number of submitted pictures and mixer reads in both arms.
    let slots = mode.fps() * cuts + ENCODER_QUEUE_CAPACITY as u32 / 2;
    let before = if full { cuts - 1 } else { cuts };
    let mut captured = coverage::Capture::new(slots as usize * step + 480);
    let mut saved = Vec::new();
    let deadline = Instant::now() + Duration::from_secs(12);
    let error = crate::record_with_progress::<()>(&path, NonZeroU32::MIN, &control, |session| {
        let mut encoder = Encoder::open_with(session, None)?;
        let layout = encoder.codecs.layout();
        let mut input = Inputs::open(&control)?;
        let progress = control.track_queue(ENCODER_QUEUE_CAPACITY)?;
        let (tx, rx) = sync_channel::<(Instant, (Vec<u8>, Vec<Stereo>))>(ENCODER_QUEUE_CAPACITY);
        let (ready, held) = sync_channel(0);
        let (release, resume) = sync_channel(0);
        let worker = thread::spawn(move || -> io::Result<Encoder> {
            for (sent, (picture, samples)) in rx {
                {
                    let _active = progress.received();
                    encoder.frame(layout, picture, &samples, sent.elapsed())?;
                }
                if encoder.frames == slots - queued {
                    ready.send(()).map_err(|_| io::ErrorKind::BrokenPipe)?;
                    resume.recv().map_err(|_| io::ErrorKind::BrokenPipe)?;
                }
            }
            progress.publish_report(encoder.frames, &encoder.timing);
            Ok(encoder)
        });
        let mut pressure = queue::Pressure {
            mode,
            ..Default::default()
        };
        let mut next = None;
        let mut pcm = Vec::with_capacity(step + 480);
        while control.frames() < slots {
            assert!(Instant::now() < deadline, "private capture timed out");
            input.poll()?;
            let [Some(a), Some(b)] = input.packet_starts() else {
                continue;
            };
            let first = next.get_or_insert(a.max(b));
            while control.frames() < slots && a.min(b) >= *first + 480 {
                pcm.extend_from_slice(&captured.read(&mut input, *first)?);
                *first += 480;
                if pcm.len() >= step {
                    let slot = control.frames();
                    let (picture, _) = crate::test_signal::frame(slot, mode);
                    pressure.submit(
                        &tx,
                        (picture, pcm.drain(..step).collect()),
                        deadline,
                        Instant::now,
                        || {
                            thread::yield_now();
                            Ok(())
                        },
                    )?;
                    control.submitted(slot + 1);
                }
            }
        }
        assert!(pin.is_bound());
        held.recv_timeout(Duration::from_secs(3)).unwrap();
        assert_eq!(control.encoder_backlog().unwrap().waiting, queued);
        assert_eq!(control.completed_segments(), before);
        for n in 1..=before {
            saved.push(fs::read(path.join(format!("{n:05}.mp4")))?);
        }
        assert!(
            path.join(format!("{:05}.partial.mp4", before + 1))
                .is_file()
        );
        if env::var("TEST_PROFILE_CUTS").as_deref() == Ok("1") {
            // Quantify the whole mixed interval, including the unused part
            // of the last 480-frame read. Freeze counts before withdrawal.
            let mixed = slots as usize * step + pcm.len();
            assert!(mixed.is_multiple_of(480) && pcm.len() < 480);
            let end = next.unwrap();
            let start = end - mixed as u64;
            let [(system, sg), (mic, mg)] = input.delivery_counts();
            let [sm, mm] = control.missing_audio_frames();
            let both = control.both_missing_frames();
            assert!(system > 0 && mic > 0 && both <= sm.min(mm));
            assert!(sm + mm - both <= mixed as u64);
            println!("BEFORE {start} {end} {system} {mic} {sg} {mg} {sm} {mm} {both}");
            // These are raw packet timestamps, not the mixer's loss mask.
            for (side, gap) in input.first_delivery_gaps().into_iter().enumerate() {
                if let Some(gap) = gap {
                    let relative = |t: u64| i128::from(t) - i128::from(start);
                    println!("JUMP {side} {} {}", relative(gap.start), relative(gap.end));
                }
            }
        }
        fs::write(root.join("interrupt"), [])?;
        while !root.join("worker-exited").try_exists()? {
            assert!(Instant::now() < deadline, "missing worker exit");
            thread::sleep(Duration::from_millis(1));
        }
        let first = next.unwrap();
        let result = input
            .refresh_before_mix(first..first + 480)
            .map_err(queue::capture_failure);
        let result = studio_platform::after_capture_cleanup(result, [input.shutdown()]);
        assert!(matches!(
            AudioFailure::from_error(result.as_ref().unwrap_err()),
            Some(AudioFailure::FixedMicrophone)
        ));
        assert_eq!(control.encoder_backlog().unwrap().waiting, queued);
        drop(tx);
        release.send(()).unwrap();
        let encoder = queue::joined(&result, worker.join().unwrap())?;
        assert_eq!(encoder.frames, slots);
        assert_eq!(control.encoder_backlog().unwrap().waiting, 0);
        assert!(control.encoder_report().is_some());
        assert_eq!(control.completed_segments(), cuts);
        Err(queue::finish_accepted(
            result.unwrap_err(),
            control.frames(),
            encoder.frames,
            |_| panic!("unverified microphone must not promote the open file"),
        ))
    })
    .unwrap_err();
    assert!(
        matches!(
            AudioFailure::from_error(&error),
            Some(AudioFailure::FixedMicrophone)
        ),
        "{error}"
    );
    assert!(
        crate::input_retry_hint(&error)
            .unwrap()
            .contains("original microphone")
    );
    assert!(studio_platform::DeliveryStall::from_error(&error).is_none());
    assert!(
        error
            .to_string()
            .contains(&format!("{:05}.partial.mp4 may be unplayable", cuts + 1))
    );
    assert_eq!(control.frames(), slots);
    assert_eq!(fs::read_dir(&path)?.count(), cuts as usize + 1);
    assert!(path.join(format!("{:05}.partial.mp4", cuts + 1)).is_file());
    let [system, mic] = control.missing_audio_frames();
    captured.check([system, mic, control.both_missing_frames()]);
    captured.check_full_mix_returns(&control);
    let mut packets = Vec::new();
    let mut decoded = Vec::new();
    let mut total = 0;
    let mut last = 0;
    for n in 1..=cuts {
        let file = path.join(format!("{n:05}.mp4"));
        if let Some(original) = saved.get(n as usize - 1) {
            assert_eq!(&fs::read(&file)?, original);
        }
        let pcm = decode(&file, &mut packets)?;
        assert!(rms(&pcm, 0) > 0.01 && rms(&pcm, 1) > 0.01);
        if edited {
            // Some FFmpeg versions return the entire final packet. The
            // controller checks the exact edit duration with ffprobe.
            assert!((CUT..CUT + AAC_FRAMES).contains(&pcm.len()));
        }
        coverage::append(&mut decoded, &pcm, edited);
        last = pcm.len();
        total += last;
    }
    let video = cuts as usize * CUT;
    let recovery = captured.recovery(&decoded, &packets, video, edited)?;
    captured.report(&decoded, video - AAC_DELAY, &recovery);
    assert_eq!(
        control.published_submission_frames(),
        Some((video - AAC_DELAY) as u64)
    );
    if edited {
        assert!(control.linux_aac_edit_report().is_some());
        assert!(control.linux_aac_tail_advice().is_none());
        assert!(total >= video);
    } else {
        assert_eq!(total, video.next_multiple_of(AAC_FRAMES));
        let extra = total - video;
        let advice = control.linux_aac_tail_advice().unwrap();
        assert!(advice.contains(&format!("extends {extra} stereo frames")));
        assert!(advice.contains(&format!("{}..{last} of {cuts:05}.mp4", last - extra)));
    }
    println!(
        "WITHDRAW {} edited={edited} queued={queued} before={before} files={cuts} submitted={slots} video={video} decoded={total} last={last}",
        mode.name()
    );
    Ok(())
}
