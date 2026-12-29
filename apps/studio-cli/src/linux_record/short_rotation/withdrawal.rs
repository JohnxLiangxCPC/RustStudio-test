//! Isolated PipeWire inputs with generated video. Keep the last confirmed
//! segment separate from an interrupted, unfinalized successor.
use super::*;
use crate::audio_probe::Inputs;
use std::{env, path::PathBuf, sync::Arc, thread};
use studio_platform::linux::audio::{AudioFailure, MicrophonePin};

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
    let slots = mode.fps() * cuts + mode.fps() / 5;
    let mut saved = Vec::new();
    let deadline = Instant::now() + Duration::from_secs(12);
    let error = crate::record_with_progress::<()>(&path, NonZeroU32::MIN, &control, |session| {
        let mut encoder = Encoder::open_with(session, None)?;
        let layout = encoder.codecs.layout();
        let mut input = Inputs::open(&control)?;
        let mut next = None;
        let mut pcm = Vec::with_capacity(step + 480);
        while encoder.frames < slots {
            assert!(Instant::now() < deadline, "private capture timed out");
            input.poll()?;
            let [Some(a), Some(b)] = input.packet_starts() else {
                continue;
            };
            let first = next.get_or_insert(a.max(b));
            while encoder.frames < slots && a.min(b) >= *first + 480 {
                pcm.extend_from_slice(&input.mix(*first)?);
                *first += 480;
                if pcm.len() >= step {
                    let (picture, _) = crate::test_signal::frame(encoder.frames, mode);
                    encoder.frame(layout, picture, &pcm[..step], Duration::ZERO)?;
                    pcm.drain(..step);
                    control.submitted(encoder.frames);
                }
            }
        }
        assert!(pin.is_bound());
        assert_eq!(control.completed_segments(), cuts);
        for n in 1..=cuts {
            saved.push(fs::read(path.join(format!("{n:05}.mp4")))?);
        }
        assert!(path.join(format!("{:05}.partial.mp4", cuts + 1)).is_file());
        fs::write(root.join("interrupt"), [])?;
        while !root.join("worker-exited").try_exists()? {
            assert!(Instant::now() < deadline, "missing worker exit");
            thread::sleep(Duration::from_millis(1));
        }
        let first = next.unwrap();
        let result = input
            .refresh_before_mix(first..first + 480)
            .map_err(queue::capture_failure);
        let failure =
            studio_platform::after_capture_cleanup(result, [input.shutdown()]).unwrap_err();
        Err(queue::finish_accepted(
            failure,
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
    let mut total = 0;
    let mut last = 0;
    for (i, original) in saved.iter().enumerate() {
        let file = path.join(format!("{:05}.mp4", i + 1));
        assert_eq!(&fs::read(&file)?, original);
        let pcm = decode(&file, &mut Vec::new())?;
        assert!(rms(&pcm, 0) > 0.01 && rms(&pcm, 1) > 0.01);
        if edited {
            // Some FFmpeg versions return the entire final packet. The
            // controller checks the exact edit duration with ffprobe.
            assert!((CUT..CUT + AAC_FRAMES).contains(&pcm.len()));
        }
        last = pcm.len();
        total += last;
    }
    let video = cuts as usize * CUT;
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
        "WITHDRAW {} edited={edited} files={cuts} submitted={slots} video={video} decoded={total} last={last}",
        mode.name()
    );
    Ok(())
}
