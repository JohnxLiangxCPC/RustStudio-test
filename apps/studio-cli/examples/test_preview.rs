//! Run only under the isolated portal and audio graphs in benches/pipewire_av.py.
#[cfg(all(
    target_os = "linux",
    feature = "linux-codecs",
    feature = "linux-pipewire"
))]
fn main() {
    use std::{
        env,
        num::NonZeroU32,
        path::PathBuf,
        thread,
        time::{Duration, Instant},
    };
    use studio_recorder::{Control, Outcome, record};

    assert_eq!(
        env::var("PIPEWIRE_REMOTE").unwrap(),
        "ruststudio-audio-test"
    );
    let mut args = env::args_os().skip(1);
    let folder = PathBuf::from(args.next().unwrap());
    let cancel = args.next().unwrap() == "preview-cancel";
    let control = Control::with_preview();
    control.set_volume([0, 100]);
    let signal = control.clone();
    let target = folder.clone();
    let job = thread::spawn(move || {
        record(
            &target,
            NonZeroU32::new(2).unwrap(),
            NonZeroU32::new(300).unwrap(),
            false,
            &signal,
        )
    });
    let deadline = Instant::now() + Duration::from_secs(6);
    let mut pictures = 0;
    let mut levels = [0.0_f32; 2];
    while pictures < 5 && !job.is_finished() && Instant::now() < deadline {
        if let Some(rgb) = control.take_preview() {
            assert_eq!(rgb.len(), 320 * 180 * 3);
            assert!(rgb.iter().any(|&v| v > 120));
            pictures += 1;
        }
        for (peak, value) in levels.iter_mut().zip(control.take_peaks()) {
            *peak = peak.max(value);
        }
        assert_eq!(control.frames(), 0);
        assert!(!folder.exists());
        thread::sleep(Duration::from_millis(10));
    }
    if cancel || pictures < 5 {
        control.stop();
    } else {
        control.set_volume([100, 100]);
        control.start();
    }
    let outcome = job.join().unwrap().unwrap();
    assert_eq!(pictures, 5);
    assert_eq!(levels[0], 0.0);
    assert!(levels[1] > 0.02);
    if cancel {
        assert_eq!(outcome, Outcome::Cancelled);
        assert!(!folder.exists());
    } else {
        assert_eq!(outcome, Outcome::Saved { segments: 1 });
        assert_eq!(control.frames(), 60);
        assert!(control.take_peaks().into_iter().all(|v| v > 0.02));
    }
}

#[cfg(not(all(
    target_os = "linux",
    feature = "linux-codecs",
    feature = "linux-pipewire"
)))]
fn main() {}
