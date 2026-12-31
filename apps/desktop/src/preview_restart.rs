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
        while observed < 12 {
            assert!(Instant::now() < deadline, "missing preview observations");
            draw(ctx, app, None, false);
            assert!(app.recorder.control().is_some() && signal.waiting());
            let [s, m] = signal.missing_audio_frames();
            if resumed.is_file()
                && let [Some(system), Some(mic)] = signal.latest_input_packet_frames()
                && (s > 0 || m > 0)
            {
                let label = packet_label([Some(system), Some(mic)]);
                assert_eq!(
                    label,
                    format!("Packet frames  ·  System {system}  ·  Mic {mic}")
                );
                println!("Preview lengths {attempt} {system} {mic} {s} {m}");
                observed += 1;
            }
            std::thread::sleep(Duration::from_millis(20));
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
