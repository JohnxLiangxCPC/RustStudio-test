//! Private PipeWire trial. Observe two real previews in the same desktop instance.
use super::{Desktop, draw, packet_label, retry};
use eframe::egui;
use std::path::Path;
use std::time::{Duration, Instant};

pub(super) fn exercise(ctx: &egui::Context, app: &mut Desktop, markers: &Path) {
    assert_eq!(
        std::env::var("PIPEWIRE_REMOTE").unwrap(),
        "ruststudio-audio-test"
    );
    retry::click_text(ctx, app, "Keep audio period steady");
    assert!(app.recorder.hold_period);
    let watch = markers.join("watch").exists();
    for attempt in 1..=2 {
        let deadline = Instant::now() + Duration::from_secs(9);
        app.select_source();
        let signal = app.recorder.control().unwrap().clone();
        assert!(signal.linux_quantum_lock() && signal.waiting());
        assert_eq!(signal.audio_latency() as u32, 960);
        assert_eq!(signal.latest_input_packet_frames(), [None; 2]);
        assert_eq!(signal.missing_audio_frames(), [0; 2]);
        let resumed = markers.join(format!("resumed-{attempt}"));
        let mut observed = 0;
        while observed < if watch { 121 } else { 12 } {
            assert!(Instant::now() < deadline, "missing preview observations");
            draw(ctx, app, None, false);
            assert!(app.recorder.control().is_some() && signal.waiting());
            let start = studio_platform::linux::audio::GraphTime::monotonic_ns();
            let [s, m] = signal.missing_audio_frames();
            if resumed.is_file()
                && let [Some(system), Some(mic)] = signal.latest_input_packet_frames()
                && (watch || s > 0 || m > 0)
            {
                if watch {
                    let end = studio_platform::linux::audio::GraphTime::monotonic_ns();
                    println!("Preview watch {attempt} {start} {end} {system} {mic} {s} {m}");
                    observed += 1;
                    std::thread::sleep(Duration::from_millis(20));
                    continue;
                }
                let label = packet_label([Some(system), Some(mic)]);
                assert_eq!(
                    label,
                    format!("Packet frames  ·  System {system}  ·  Mic {mic}")
                );
                let hover = super::audio_report::preview_hover_periods(
                    [Some(system), Some(mic)],
                    [s, m],
                    signal.audio_latency(),
                    signal.linux_quantum_lock(),
                );
                assert!(hover.contains("960 frames (20.00 ms)"));
                assert!(hover.contains("on (preview request)"));
                assert!(hover.contains("before reopening preview"));
                for (name, frames, missing) in [("System audio", system, s), ("Microphone", mic, m)]
                {
                    let duration = frames as f64 / 48.0;
                    let line = format!("{name}  ·  Latest packet duration {duration:.2} ms");
                    assert_eq!(hover.contains(&line), missing > 0);
                }
                println!("Preview lengths {attempt} {system} {mic} {s} {m}");
                observed += 1;
            }
            std::thread::sleep(Duration::from_millis(20));
        }
        if watch {
            std::fs::File::create_new(markers.join(format!("sampled-{attempt}"))).unwrap();
            while !markers.join(format!("release-{attempt}")).is_file() {
                assert!(Instant::now() < deadline, "preview sampler did not finish");
                draw(ctx, app, None, false);
                std::thread::sleep(Duration::from_millis(10));
            }
        }
        retry::click_text(ctx, app, "Cancel preview");
        while app.recorder.control().is_some() {
            assert!(Instant::now() < deadline, "preview cancellation timed out");
            draw(ctx, app, None, false);
            std::thread::sleep(Duration::from_millis(10));
        }
        assert_eq!(signal.frames(), 0);
        assert!(signal.stop_requested());
        if attempt == 1 {
            std::fs::File::create_new(markers.join("closed")).unwrap();
            while !markers.join("reopen").is_file() {
                assert!(Instant::now() < deadline, "waiting for playback change");
                std::thread::sleep(Duration::from_millis(10));
            }
        }
    }
}
