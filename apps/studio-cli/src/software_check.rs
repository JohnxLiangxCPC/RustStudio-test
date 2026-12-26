//! One moving test pattern and one real-time budget for H.264 + AAC.
#[cfg(any(windows, test))]
pub(crate) mod windows;

use crate::{Control, aac::SIZE, test_signal};
use std::{
    io,
    time::{Duration, Instant},
};
use studio_media::{Stereo, codec::RecordingMode};

// 32 pictures at 30 fps or 64 at 60 fps span the same 50 full AAC blocks.
pub(crate) const BLOCKS: usize = 50;
#[cfg(any(test, windows))]
const FRAMES: u32 = pictures(RecordingMode::Hd30);

/// Video pictures and full AAC input blocks in the Linux or Windows encoder check.
pub const fn preflight_counts(mode: RecordingMode) -> (u32, usize) {
    (pictures(mode), BLOCKS)
}

pub(crate) const fn pictures(mode: RecordingMode) -> u32 {
    (BLOCKS * SIZE) as u32 / mode.ticks_per_frame()
}

#[cfg(any(test, windows))]
pub(crate) fn check_budget(control: &Control, elapsed: Duration) -> io::Result<()> {
    #[cfg(all(
        target_os = "linux",
        feature = "linux-pipewire",
        feature = "linux-codecs"
    ))]
    let hardware = control.required_backend().map(|backend| backend.factory());
    #[cfg(not(all(
        target_os = "linux",
        feature = "linux-pipewire",
        feature = "linux-codecs"
    )))]
    let hardware = None;
    check_time(control.profile().mode(), hardware, elapsed)
}

pub(crate) fn check_time(
    profile: RecordingMode,
    hardware: Option<&str>,
    elapsed: Duration,
) -> io::Result<()> {
    let frames = pictures(profile);
    if elapsed.as_nanos() * u128::from(profile.fps()) > u128::from(frames) * 1_000_000_000 {
        if let Some(backend) = hardware {
            return Err(io::Error::new(
                io::ErrorKind::TimedOut,
                format!(
                    "{} {} preflight exceeded the {frames}-frame budget ({:.1} ms used). Check device load and driver support.",
                    backend,
                    profile.name(),
                    elapsed.as_secs_f64() * 1000.0,
                ),
            ));
        }
        return Err(crate::recovery::load_error(
            profile,
            io::ErrorKind::TimedOut,
            format!(
                "Software {} preflight exceeded the {frames}-frame budget ({:.1} ms used).",
                profile.name(),
                elapsed.as_secs_f64() * 1000.0,
            ),
        ));
    }
    Ok(())
}

/// The caller owns a disposable encoder pair. Do not submit any test media
/// to the live session. None means Stop was requested before the picker.
pub(crate) fn exercise(
    control: &Control,
    mode: RecordingMode,
    hardware: Option<&str>,
    mut submit: impl FnMut(u32, Vec<u8>, &[Stereo]) -> io::Result<()>,
) -> io::Result<Option<Duration>> {
    let start = Instant::now();
    feed(control, mode, hardware, &mut submit, || start.elapsed())
}

fn feed(
    control: &Control,
    profile: RecordingMode,
    hardware: Option<&str>,
    submit: &mut impl FnMut(u32, Vec<u8>, &[Stereo]) -> io::Result<()>,
    elapsed: impl Fn() -> Duration,
) -> io::Result<Option<Duration>> {
    let mut used = Duration::ZERO;
    for index in 0..pictures(profile) {
        if control.stop_requested() {
            return Ok(None);
        }
        let (mut video, audio) = test_signal::frame(index, profile);
        // Move a grey rectangle across the generated luma plane.
        let x = (960 * index / profile.fps()) as usize;
        let center = profile.height() / 2;
        for row in center - 80..center + 80 {
            let offset = row * profile.width() + x;
            video[offset..offset + 240].fill(128);
        }
        submit(index, video, &audio[..profile.ticks_per_frame() as usize])?;
        if control.stop_requested() {
            return Ok(None);
        }
        used = elapsed();
        check_time(profile, hardware, used)?;
    }
    Ok(Some(used))
}

#[test]
fn compare_elapsed_time_to_exact_media_duration() {
    let control = Control::with_profile(crate::RecordingProfile::FullHd30);
    check_budget(&control, Duration::from_nanos(1_066_666_666)).unwrap();
    let error = check_budget(&control, Duration::from_nanos(1_066_666_667)).unwrap_err();
    assert_eq!(error.kind(), io::ErrorKind::TimedOut);
    assert!(error.to_string().contains("1080p30"));
    assert!(error.to_string().contains("Reduce CPU load"));
    assert_eq!(
        crate::suggested_profile(&error),
        Some(crate::RecordingProfile::Hd30)
    );
}

#[test]
fn signal_covers_both_profiles_and_exactly_fifty_complete_audio_blocks() {
    use crate::aac::AacInput;
    for profile in RecordingMode::ALL {
        let control = Control::default();
        let mut pictures = 0;
        let mut blocks = 0;
        let mut pcm = AacInput::default();
        let result = feed(
            &control,
            profile,
            None,
            &mut |index, pixels, samples| {
                assert_eq!(samples.len(), profile.ticks_per_frame() as usize);
                assert_eq!(index, pictures);
                assert_eq!(pixels.len(), profile.nv12_bytes());
                let offset =
                    profile.height() / 2 * profile.width() + (960 * index / profile.fps()) as usize;
                assert_eq!(&pixels[offset..offset + 240], &[128; 240]);
                assert_ne!(pixels[offset + 240], 128);
                pictures += 1;
                pcm.push(samples, |_| {
                    blocks += 1;
                    Ok(())
                })
            },
            || Duration::from_millis(20),
        )
        .unwrap();
        assert_eq!(result, Some(Duration::from_millis(20)));
        pcm.finish(|_| panic!("incomplete AAC block")).unwrap();
        assert_eq!(
            (pictures, blocks),
            (if profile.fps() == 60 { 64 } else { 32 }, 50)
        );
        assert_eq!(control.frames(), 0);
        assert_eq!(control.encoder(), None);
    }
}

#[test]
fn stop_and_overrun_end_the_check_before_the_next_frame() {
    let control = Control::default();
    let mut submitted = 0;
    let error = feed(
        &control,
        RecordingMode::Hd30,
        None,
        &mut |_, _, _| {
            submitted += 1;
            Ok(())
        },
        || Duration::from_secs(2),
    )
    .unwrap_err();
    assert_eq!(submitted, 1);
    assert_eq!(crate::suggested_profile(&error), None);
    let stopped = exercise(&control, RecordingMode::Hd60, None, |index, _, _| {
        assert_eq!(index, 0);
        control.stop();
        Ok(())
    })
    .unwrap();
    assert_eq!(stopped, None);
    assert_eq!(
        exercise(&control, RecordingMode::Hd60, None, |_, _, _| panic!()).unwrap(),
        None
    );
}

#[test]
fn preflight_budget_spans_fifty_blocks_for_all_modes_and_backends() {
    for mode in RecordingMode::ALL {
        for hardware in [None, Some("vah264enc")] {
            check_time(mode, hardware, Duration::from_nanos(1_066_666_666)).unwrap();
            let err = check_time(mode, hardware, Duration::from_nanos(1_066_666_667)).unwrap_err();
            assert_eq!(err.kind(), io::ErrorKind::TimedOut);
            let message = err.to_string();
            assert!(
                message.contains(mode.name()) && message.contains(hardware.unwrap_or("Software"))
            );
            assert!(message.contains(if mode.fps() == 60 {
                "64-frame"
            } else {
                "32-frame"
            }));
            if hardware.is_some() || mode.fps() == 60 {
                assert_eq!(crate::suggested_profile(&err), None);
            }
        }
    }
}
