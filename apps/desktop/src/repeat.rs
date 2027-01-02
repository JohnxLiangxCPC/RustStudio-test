//! Drive the real repeat button or local shortcut after a completed private PipeWire session.
use super::{Desktop, Key, State, draw, egui, retry};
use std::{
    collections::BTreeMap,
    fs,
    path::Path,
    time::{Duration, Instant},
};

pub(super) type Snapshot = BTreeMap<std::ffi::OsString, Vec<u8>>;

pub(super) fn snapshot(path: &Path) -> Snapshot {
    fs::read_dir(path)
        .unwrap()
        .map(|item| {
            let entry = item.unwrap();
            (entry.file_name(), fs::read(entry.path()).unwrap())
        })
        .collect()
}

pub(super) fn load_private(app: &mut Desktop) {
    let root = std::env::var_os("RUSTSTUDIO_PRIVATE_CONFIG").unwrap();
    let path = Path::new(&root).join("RustStudio/lite.json");
    assert_eq!(super::preferences::location().as_ref(), Some(&path));
    app.load_preferences(Some(path));
}

pub(super) fn reopened(ctx: &egui::Context, app: &mut Desktop, expected: &str, scenario: &str) {
    assert_eq!(app.folder, expected);
    assert!(!app.cursor);
    assert_eq!(app.gains(), [85, 95]);
    assert_eq!((app.minutes, app.segment_seconds), (1, 1));
    assert!(app.recorder.published_folder().is_none() && !app.recorder.has_saved_take());
    let (idle, _) = draw(ctx, app, Some(Key::F9), false);
    super::fonts::check_destination(ctx, &idle, expected);
    assert!(app.recorder.control().is_none() && app.can_repeat());
    let mut directories = fs::read_dir(expected).unwrap();
    let first = directories.next().unwrap().unwrap().path();
    assert!(directories.next().is_none());
    println!("Lite reopened with settings and no capture.");
    if scenario == "lite-key-edit-reopened" {
        edit_folder(ctx, app, expected);
    }
    check(
        ctx,
        app,
        first.to_str().unwrap(),
        false,
        scenario.starts_with("lite-key-"),
    );
}

fn edit_folder(ctx: &egui::Context, app: &mut Desktop, original: &str) {
    use egui::{Event, ImeEvent, TextEdit, text::CCursorRange};
    let target = Path::new(original).with_file_name("課程 錄影");
    let target = target.to_str().unwrap();
    assert!(fs::read_dir(target).unwrap().next().is_none());
    retry::click_text(ctx, app, original);
    let id = super::folder::editor_id();
    assert!(ctx.memory(|m| m.has_focus(id)));
    let mut state = TextEdit::load_state(ctx, id).unwrap();
    state
        .cursor
        .set_char_range(Some(CCursorRange::select_all_str(original)));
    state.store(ctx, id);
    // A chord on either the preedit or commit pass belongs to the editor.
    for event in [
        ImeEvent::Preedit {
            text: "ㄎㄜ".into(),
            active_range_chars: None,
        },
        ImeEvent::Commit(target.into()),
    ] {
        let mut input = super::local_keys::key_input();
        input.events.insert(0, Event::Ime(event));
        ctx.run_ui(input, |ui| app.view(ui)).textures_delta.clear();
        assert!(app.recorder.control().is_none() && ctx.text_edit_focused());
    }
    assert_eq!(app.folder, target);
    let (idle, _) = draw(ctx, app, Some(Key::Escape), false);
    assert!(
        !idle.viewport_output[&egui::ViewportId::ROOT]
            .commands
            .contains(&egui::ViewportCommand::Close)
    );
    assert!(!ctx.text_edit_focused() && app.recorder.control().is_none());
    super::fonts::check_destination(ctx, &idle, target);
    assert!(fs::read_dir(target).unwrap().next().is_none());
    println!("Lite confirmed the edited folder before repeat.");
}

pub(super) fn period_pair() -> Option<bool> {
    match std::env::var("RUSTSTUDIO_PRIVATE_PERIOD_ORDER").as_deref() {
        Ok("on-first") => Some(true),
        Ok("off-first") => Some(false),
        Err(std::env::VarError::NotPresent) => None,
        _ => panic!("invalid period order"),
    }
}

fn check_repeat_interval(
    report: &str,
    name: &str,
    dequeue: Option<studio_recorder::DequeueTiming>,
) {
    let interval = dequeue.and_then(|t| t.first_repeat_timing);
    let prefix = format!("Return to first rejected repeat  ·  {name}  ·  ");
    let mut intervals = report.lines().filter_map(|s| s.strip_prefix(&prefix));
    assert_eq!(intervals.next(), interval.map(|v| v.to_string()).as_deref());
    assert!(intervals.next().is_none());
    let prefix = format!("First repeat dispatch  ·  {name}  ·  ");
    let mut rows = report.lines().filter_map(|s| s.strip_prefix(&prefix));
    let expected = interval.and_then(|v| v.dispatch).map(|s| s.to_string());
    assert_eq!(rows.next(), expected.as_deref());
    assert!(rows.next().is_none());
    assert_eq!(
        interval.is_some(),
        dequeue.is_some_and(|t| t.rejected_repeat_after_gap > 0)
    );
}

fn copy_failure_audio(ctx: &egui::Context, app: &mut Desktop, previous: bool) -> String {
    let animation = ctx.global_style().animation_time;
    ctx.global_style_mut(|style| style.animation_time = 0.0);
    let header = "Previous failed recording";
    let label = if previous {
        "Copy previous audio report"
    } else {
        "Copy interrupted audio report"
    };
    retry::scroll_report(ctx, app, 2.0);
    for target in [header, label] {
        if target == header && !previous {
            continue;
        }
        for _ in 0..32 {
            let (frame, _) = draw(ctx, app, None, false);
            if frame.shapes.iter().any(|s| {
                matches!(&s.shape, egui::Shape::Text(t)
                    if t.galley.text() == target
                        && s.clip_rect.contains_rect(t.visual_bounding_rect()))
            }) {
                break;
            }
            retry::scroll_report(ctx, app, -0.1);
        }
        if target == header {
            retry::click_text(ctx, app, header);
        }
    }
    let copied = retry::click_text(ctx, app, label);
    let [egui::OutputCommand::CopyText(text)] = copied.platform_output.commands.as_slice() else {
        panic!("missing interrupted audio clipboard");
    };
    assert!(!text.contains(&app.folder));
    ctx.global_style_mut(|style| style.animation_time = animation);
    retry::scroll_report(ctx, app, 2.0);
    text.clone()
}

// A failed take can leave a playable segment. It must not replace a
// successful take in the comparison or start another recording by itself.
fn retry_after_disconnect(ctx: &egui::Context, app: &mut Desktop, first: &str) -> (String, String) {
    let source = std::env::var("RUSTSTUDIO_PRIVATE_COMPARE_RETRY").unwrap();
    let (missing, hint) = match source.as_str() {
        "microphone" => ("Microphone missing ", "microphone"),
        "system" => ("System missing ", "playback device"),
        _ => panic!("unknown interrupted input"),
    };
    let control = app.recorder.control().unwrap().clone();
    let deadline = Instant::now() + Duration::from_secs(10);
    while app.recorder.control().is_some() {
        assert!(Instant::now() < deadline, "expected input loss");
        draw(ctx, app, None, false);
        std::thread::sleep(Duration::from_millis(20));
    }
    assert!(matches!(app.recorder.state(), State::Failed(_)));
    let message = app.recorder.result.as_ref().unwrap().as_ref().unwrap_err();
    assert!(message.contains(missing));
    assert!(app.recorder.retry_hint.unwrap().contains(hint));
    let archived = message.clone();
    assert!(message.contains("00002.partial.mp4"));
    assert_ne!(app.recorder.published_folder().unwrap(), first);
    let files = app.recorder.interrupted_files().unwrap();
    assert_eq!(files.count.get(), 1);
    assert_eq!(control.latest_input_packet_frames(), [Some(256); 2]);
    println!(
        "Lite intervening failure {} {}",
        app.recorder.frames, files.count
    );
    let audio = copy_failure_audio(ctx, app, false);
    assert_eq!(app.recorder.interrupted_audio.as_ref(), Some(&audio));
    let inputs = control.input_diagnostics().unwrap();
    let mut counts = [0; 2];
    for (i, name) in ["System audio", "Microphone"].into_iter().enumerate() {
        let dequeue = inputs[i].timing.unwrap().dequeue.unwrap();
        check_repeat_interval(&audio, name, Some(dequeue));
        counts[i] = dequeue.rejected_repeat_after_gap;
    }
    println!("Lite intervening repeats {} {}", counts[0], counts[1]);
    retry::click_text(ctx, app, "Retry preview");
    if std::env::var_os("RUSTSTUDIO_PRIVATE_COMPARE_CANCEL").is_some() {
        let preview = app.recorder.control().unwrap().clone();
        let deadline = Instant::now() + Duration::from_secs(10);
        while app.texture.is_none() {
            assert!(Instant::now() < deadline && app.recorder.control().is_some());
            draw(ctx, app, None, false);
            std::thread::sleep(Duration::from_millis(20));
        }
        assert!(preview.waiting() && !app.recorder.repeat_pending());
        retry::click_text(ctx, app, "Cancel preview");
        while app.recorder.control().is_some() {
            assert!(Instant::now() < deadline);
            draw(ctx, app, None, false);
            std::thread::sleep(Duration::from_millis(20));
        }
        assert_eq!(
            app.recorder.outcome,
            Some(studio_recorder::Outcome::Cancelled)
        );
        assert!(preview.waiting() && preview.stop_requested());
        assert_eq!(preview.frames(), 0);
        assert_eq!(preview.completed_segments(), 0);
        assert_eq!(fs::read_dir(&app.folder).unwrap().count(), 2);
        let failure = app.recorder.previous_failure.as_ref().unwrap();
        assert_eq!(failure.message, archived);
        assert_eq!(failure.audio_report.as_ref(), Some(&audio));
        // The earlier failure is above the idle preview in a small window.
        for _ in 0..12 {
            let (frame, _) = draw(ctx, app, None, false);
            if frame.shapes.iter().any(|s| {
                matches!(&s.shape, egui::Shape::Text(t)
                    if t.galley.text() == "Select source"
                        && s.clip_rect.contains_rect(t.visual_bounding_rect()))
            }) {
                break;
            }
            retry::scroll_report(ctx, app, -0.1);
        }
        retry::click_text(ctx, app, "Select source");
        retry::scroll_report(ctx, app, 1.0);
        println!("Lite retry preview cancelled before recording");
    }
    assert!(app.recorder.control().unwrap().waiting());
    assert!(!app.recorder.repeat_pending());
    assert_eq!(app.recorder.frames, 0);
    assert!(app.texture.is_none());
    (archived, audio)
}

pub(super) fn check(
    ctx: &egui::Context,
    app: &mut Desktop,
    first: &str,
    cancel: bool,
    keyboard: bool,
) {
    let original = snapshot(Path::new(first));
    let compare = std::env::var_os("RUSTSTUDIO_PRIVATE_COMPARE").is_some();
    let print_holes = |app: &Desktop| {
        let [system, mic] = app.recorder.published_input_holes.expect("saved holes");
        let both = app.recorder.published_shared_holes.expect("saved overlap");
        println!("Lite saved holes {system} {mic} {both}");
        if let Some(summary) = &app.recorder.saved_mix_returns {
            let report = app.audio_report();
            for line in summary.lines().filter(|line| {
                line.starts_with("Longest recovered wait")
                    || line.starts_with("Continuous coverage after last miss")
            }) {
                assert_eq!(report.lines().filter(|s| *s == line).count(), 1);
                println!("Lite {line}");
            }
        }
        let start = app.recorder.saved_audio_cpus_at_open.expect("initial worker mask");
        let first = format!("Audio worker at open  ·  Allowed logical CPUs {start}");
        assert_eq!(app.audio_report().lines().filter(|s| *s == first).count(), 1);
        let cpus = app.recorder.saved_audio_cpus.expect("saved worker mask");
        let line = format!("Audio worker at stop  ·  Allowed logical CPUs {cpus}");
        assert_eq!(app.audio_report().lines().filter(|s| *s == line).count(), 1);
        println!("Lite opened worker CPUs {start}");
        println!("Lite saved worker CPUs {cpus}");
        let report = app.audio_report();
        for (scope, label, timing) in [
            (
                "saved",
                "including preview",
                app.recorder.saved_worker_timing,
            ),
            (
                "recording",
                "after preview",
                app.recorder.recording_worker_timing,
            ),
        ] {
            if let Some(t) = timing {
                println!(
                    "Lite {scope} scheduling {} {} {}",
                    t.elapsed.as_nanos(),
                    t.runtime_ns,
                    t.runnable_wait_ns
                );
                let prefix = format!("Audio worker {label}  ·");
                let mut lines = report.lines().skip_while(|s| !s.starts_with(&prefix));
                lines.next().expect("worker counter interval");
                let rate = lines.next().expect("worker rates").trim_start();
                assert!(rate.starts_with("CPU ") && rate.ends_with(" scheduling slices/s"));
                println!("Lite {scope} slices {} {rate}", t.timeslices);
            } else {
                println!("Lite {scope} scheduling unavailable");
                println!("Lite {scope} slices unavailable");
            }
        }
        if std::env::var_os("RUSTSTUDIO_PRIVATE_REPEAT_SLICE").is_some() {
            let count = report.matches("500 µs CPU time slice").count();
            assert_eq!(count, usize::from(app.recorder.short_audio_slice));
            println!("Lite slice request {count}");
        }
        if std::env::var_os("RUSTSTUDIO_PRIVATE_REPEAT_LOCK").is_some() {
            let message = "Requested a steady PipeWire period during preview and recording.";
            let count = report.lines().filter(|line| *line == message).count();
            assert_eq!(count, usize::from(app.recorder.hold_period));
            println!("Lite period request {count}");
            let early = report.matches("before starting the next preview").count();
            let ordinary = report.matches("Compare input gaps with other low-latency playback paused.").count();
            println!("Lite playback advice {ordinary} {early}");
            let mut tips = report
                .lines()
                .filter(|line| line.contains("Try Keep audio period steady"));
            let route = match tips.next() {
                None => 0,
                Some(line) if line.starts_with("System audio ") => 1,
                Some(line) if line.starts_with("Microphone ") => 2,
                Some(line) if line.starts_with("Both inputs ") => 3,
                _ => panic!("unknown steady period suggestion"),
            };
            assert!(tips.next().is_none());
            println!("Lite steady suggestion {route}");
            let mut short = report
                .lines()
                .filter_map(|s| s.strip_prefix("Last save had gaps. "));
            let route = match short.next() {
                None => 0,
                Some(s) if s.starts_with("Both inputs ") || s.contains(" and the microphone at ") => {
                    3
                }
                Some(s) if s.starts_with("System audio ") => 1,
                Some(s) if s.starts_with("The microphone ") => 2,
                _ => panic!("unexpected fixed-packet suggestion"),
            };
            assert!(short.next().is_none());
            println!("Lite fixed short suggestion {route}");
        }
        let mut rates = report.lines().filter(|s| s.starts_with("Saved buffer gaps  ·"));
        println!("Lite rates {}", rates.next().expect("saved buffer rates"));
        assert!(rates.next().is_none());
        let saved = app.recorder.saved_inputs.as_ref().unwrap();
        for (input, name) in saved.iter().zip(["System audio", "Microphone"]) {
            let timing = input.timing.unwrap();
            let sizes = timing.packet_sizes.unwrap();
            println!("Lite saved packets {} {}", sizes.minimum, sizes.maximum);
            check_repeat_interval(&report, name, timing.dequeue);
            if let Some(interval) = timing.dequeue.and_then(|t| t.first_repeat_timing) {
                println!("Lite saved interval {name} {interval}");
            } else {
                println!("Lite saved interval {name} none");
            }
            if let Some(sample) = timing.dequeue.and_then(|t| t.first_repeat_timing?.dispatch) {
                println!(
                    "Lite saved first dispatch {name} {} {}",
                    sample.same_dispatch, sample.queue_change
                );
            } else {
                println!("Lite saved first dispatch {name} none");
            }
            let prefix = format!("First rejected repeat  ·  {name}  ·  ");
            let mut rows = report.lines().filter_map(|s| s.strip_prefix(&prefix));
            if let Some(first) = timing.dequeue.and_then(|t| t.first_repeat) {
                let expected = format!("Compared with buffered audio at rejection  ·  {first}");
                assert_eq!(rows.next(), Some(expected.as_str()));
                println!(
                    "Lite first repeat {name} {} {} {}",
                    first.equal, first.different, first.unavailable
                );
            } else {
                println!("Lite first repeat {name} none");
            }
            assert!(rows.next().is_none());
            if let Some(t) = timing.dequeue {
                println!(
                    "Lite saved repeats {} {} {}",
                    t.packets, timing.gaps, t.rejected_repeat_after_gap
                );
            } else {
                println!("Lite saved repeats unavailable");
            }
            println!(
                "Lite raw totals {} {} {}",
                sizes.packets, sizes.raw_frames, sizes.changes
            );
        }
        for line in report.lines().filter(|s| s.starts_with("Raw packet lengths  ·")) {
            println!("Lite length report {line}");
        }
        println!("Lite length report end");
    };
    if compare {
        print_holes(app);
        if std::env::var_os("RUSTSTUDIO_PRIVATE_REPEAT_SLICE").is_some() {
            assert!(!app.recorder.short_audio_slice);
            let saved = app.audio_report();
            retry::click_text(ctx, app, "Short audio time slice (experimental)");
            assert!(app.recorder.short_audio_slice);
            assert_eq!(saved, app.audio_report());
        }
        if std::env::var_os("RUSTSTUDIO_PRIVATE_REPEAT_LOCK").is_some() {
            let initial = period_pair().unwrap_or(false);
            assert_eq!(app.recorder.hold_period, initial);
            let saved = app.audio_report();
            retry::click_text(ctx, app, "Keep audio period steady");
            assert_ne!(app.recorder.hold_period, initial);
            assert_eq!(saved, app.audio_report());
        }
        if let Ok(frames) = std::env::var("RUSTSTUDIO_PRIVATE_REPEAT_FRAMES") {
            use studio_platform::linux::audio::AudioLatency;
            assert!(app.recorder.control().is_none());
            app.recorder.audio_latency = match frames.as_str() {
                "1024" => AudioLatency::Frames1024,
                "2048" => AudioLatency::Frames2048,
                _ => panic!("invalid repeat latency"),
            };
        }
    }
    assert!(app.can_repeat());
    println!("Lite repeat requested after {first}");
    if keyboard {
        ctx.run_ui(super::local_keys::key_input(), |ui| app.view(ui))
            .textures_delta
            .clear();
        println!("Lite requested another source with Shift+F9.");
    } else {
        retry::click_text(ctx, app, "Record again…");
    }
    assert!(app.recorder.repeat_pending());
    assert!(app.texture.is_none() && app.previous_rgb.is_none());
    assert_eq!(app.recorder.frames, 0);
    assert_eq!(app.recorder.published_folder(), None);
    assert!(app.recording_action().is_none());
    let interrupted = std::env::var_os("RUSTSTUDIO_PRIVATE_COMPARE_RETRY").is_some();
    let archived = interrupted.then(|| {
        assert!(compare && !cancel && !keyboard);
        retry_after_disconnect(ctx, app, first)
    });
    let control = app.recorder.control().unwrap().clone();
    assert_eq!(control.audio_latency(), app.recorder.audio_latency);
    let target = if period_pair().is_some() { 123 } else { 33 };
    let deadline = Instant::now() + Duration::from_secs(8);
    let mut saw_preview = false;
    let mut stopped = false;
    while app.recorder.control().is_some() {
        assert!(Instant::now() < deadline, "repeat stalled");
        // Only the manual retry requires F9 to start.
        let stop = !stopped && app.recorder.frames >= target;
        if stop {
            assert!(saw_preview && !cancel);
            stopped = true;
        }
        draw(ctx, app, stop.then_some(Key::F9), false);
        if !saw_preview && app.texture.is_some() {
            if interrupted {
                assert!(control.waiting());
                assert_eq!(control.frames(), 0);
                draw(ctx, app, Some(Key::F9), false);
            }
            assert!(!control.waiting() && !app.recorder.repeat_pending());
            saw_preview = true;
        }
        if !saw_preview {
            assert!(control.waiting());
            assert_eq!(control.frames(), 0);
        }
        std::thread::sleep(Duration::from_millis(20));
    }
    assert_eq!(
        app.recorder.state(),
        State::Idle,
        "{:?}",
        app.recorder.result
    );
    assert_eq!(snapshot(Path::new(first)), original);
    assert!(!app.recorder.repeat_pending());
    assert_eq!(
        fs::read_dir(&app.folder).unwrap().count(),
        usize::from(Path::new(first).parent() == Some(Path::new(&app.folder)))
            + usize::from(!cancel)
            + usize::from(interrupted)
    );
    if let Some((message, audio)) = archived {
        let failure = app.recorder.previous_failure.as_ref().unwrap();
        assert_eq!(failure.message, message);
        assert_eq!(failure.audio_report.as_ref(), Some(&audio));
        assert!(copy_failure_audio(ctx, app, true) == audio);
    }
    if cancel {
        assert!(!saw_preview && !stopped && !app.can_repeat());
        assert_eq!(app.recorder.published_folder(), None);
        assert_eq!(app.recorder.frames, 0);
        assert_eq!(app.recorder.cancelled_repeat_folder(), Some(first));
        let (idle, _) = draw(ctx, app, None, false);
        assert!(idle.shapes.iter().any(|s| matches!(&s.shape, egui::Shape::Text(t)
            if t.galley.text() == "Copy previous folder" && s.clip_rect.contains_rect(t.visual_bounding_rect())
        )));
        assert!(
            !idle
                .platform_output
                .commands
                .iter()
                .any(|cmd| matches!(cmd, egui::OutputCommand::CopyText(_)))
        );
        let clicked = retry::click_text(ctx, app, "Copy previous folder");
        let copied: Vec<_> = clicked
            .platform_output
            .commands
            .iter()
            .filter_map(|cmd| match cmd {
                egui::OutputCommand::CopyText(text) => Some(text.as_str()),
                _ => None,
            })
            .collect();
        assert_eq!(copied, [first]);
        println!("Lite copied the earlier folder after cancelling repeat.");
        println!("Lite repeat cancelled without output.");
    } else {
        assert!(saw_preview && stopped && app.can_repeat());
        assert!(app.recorder.cancelled_repeat_folder().is_none());
        if compare {
            print_holes(app);
            let latency = std::env::var_os("RUSTSTUDIO_PRIVATE_REPEAT_FRAMES").is_some();
            if latency || std::env::var_os("RUSTSTUDIO_PRIVATE_REPEAT_SLICE").is_some() {
                let name = if latency { "latency" } else { "slice" };
                let is_tip = |text: &str| {
                    if latency {
                        text.starts_with("Input latency request rose")
                    } else {
                        text.contains(" with the short time slice on.")
                    }
                };
                let ctx = egui::Context::default();
                let mut output = ctx.run_ui(Default::default(), |ui| app.settings(ui));
                output.textures_delta.clear();
                let mut tips = output.shapes.iter().filter_map(|item| match &item.shape {
                    egui::Shape::Text(t) if is_tip(t.galley.text()) => Some(t.galley.text()),
                    _ => None,
                });
                println!("Lite {name} tip {}", tips.next().unwrap_or("none"));
                assert!(tips.next().is_none());
            }
            let text =
                super::audio_report::comparison::copy_comparison(app, egui::vec2(640.0, 900.0));
            assert!(!text.contains(&app.folder));
            for line in text.lines() {
                println!("Lite comparison {line}");
            }
        }
        if period_pair().is_some()
            && std::env::var_os("RUSTSTUDIO_PRIVATE_AAC_PREROLL").as_deref() == Some("1".as_ref())
        {
            assert!(app.recorder.saved_aac_preroll && app.recorder.aac_preroll);
            let edits = control.linux_aac_edit_report().unwrap();
            let report = app.recorder.encoder_report.as_deref().unwrap();
            assert_eq!(report.lines().filter(|line| *line == edits).count(), 1);
            println!("{edits}");
        }
        let second = app.recorder.published_folder().unwrap();
        assert_ne!(second, first);
        assert_eq!(Path::new(second).parent(), Some(Path::new(&app.folder)));
        assert_eq!(control.frames(), app.recorder.frames);
        println!("Lite repeat saved in {second}");
        println!("Lite saved {} frames", app.recorder.frames);
    }
}
