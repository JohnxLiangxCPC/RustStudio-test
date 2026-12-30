//! Drive only the generated playback source in the private Lite trial.
use super::{Desktop, retry};
use eframe::egui;
use std::{fs::File, path::PathBuf};

fn notify_player(marker: &str) {
    let dir = std::env::var_os("RUSTSTUDIO_PRIVATE_ACTIVITY").unwrap();
    File::create_new(PathBuf::from(dir).join(marker)).unwrap();
}

#[derive(Default)]
pub(super) enum Check {
    #[default]
    Playing,
    Quiet,
    Restarting,
    Recovered(u32),
    Muted(u32),
    Unmuted(u32),
    Done,
}

impl Check {
    pub(super) fn ready(&self) -> bool {
        matches!(self, Self::Done)
    }

    pub(super) fn observe(
        &mut self,
        ctx: &egui::Context,
        desktop: &mut Desktop,
        output: &egui::FullOutput,
    ) {
        let frame = desktop.recorder.frames;
        let audible = desktop.rms.iter().all(|&level| level > 0.015);
        let hint = output.shapes.iter().any(|shape| {
            matches!(&shape.shape, egui::Shape::Text(t)
                if t.galley.text().starts_with("Silent input. Play audio")
                && shape.clip_rect.contains(t.visual_bounding_rect().center()))
        });
        let (next, event) = match *self {
            Self::Playing if frame >= 30 && audible => {
                assert!(!hint);
                notify_player("quiet");
                (Self::Quiet, "quiet")
            }
            Self::Quiet if hint && desktop.rms[0] == 0.0 => {
                assert_ne!(desktop.gains()[0], 0);
                notify_player("resume");
                (Self::Restarting, "warning")
            }
            Self::Restarting if audible && !hint => (Self::Recovered(frame), "restored"),
            Self::Recovered(start) if frame >= start + 24 && audible => {
                assert!(!hint);
                retry::click_text(ctx, desktop, "Mute");
                assert_eq!(desktop.muted, [true, false]);
                (Self::Muted(frame), "mute")
            }
            Self::Muted(start) => {
                assert!(!hint && desktop.gains()[0] == 0);
                if frame < start + 30 {
                    return;
                }
                assert_eq!(desktop.rms[0], 0.0);
                retry::click_text(ctx, desktop, "Mute");
                assert_eq!(desktop.muted, [false, false]);
                (Self::Unmuted(frame), "unmute")
            }
            Self::Unmuted(start) if frame >= start + 24 && audible => {
                assert!(!hint);
                (Self::Done, "done")
            }
            _ => return,
        };
        *self = next;
        println!("Lite activity at frame {frame}: {event}");
    }
}

fn lose_microphone_access(ctx: &egui::Context, desktop: &mut Desktop) {
    use std::time::{Duration, Instant};

    retry::click_text(ctx, desktop, "Select source");
    let deadline = Instant::now() + Duration::from_secs(8);
    let mut baseline = None;
    let mut observed = None;
    while let Some(control) = desktop.recorder.control() {
        assert!(
            Instant::now() < deadline,
            "no permission failure during preview"
        );
        assert!(control.waiting() && !control.stop_requested());
        if let Some(snapshot) = control.preview_loss() {
            if let Some(before) = baseline {
                // Require fresh loss, even if startup already had missing frames.
                if observed.is_none() && snapshot.missing[0] >= before + 480 {
                    observed = Some(snapshot.missing[0]);
                    notify_player("preview-gap-observed");
                }
            } else if desktop.texture.is_some()
                && snapshot.through >= 4_800
                && control.latest_input_packet_frames().iter().all(Option::is_some)
            {
                baseline = Some(snapshot.missing[0]);
                notify_player("preview-active");
            }
        }
        super::draw(ctx, desktop, None, false);
        std::thread::sleep(Duration::from_millis(10));
    }
    check_pin_failure(ctx, desktop, "audio permissions");
    check_failed_preview_copy(ctx, desktop, baseline.unwrap(), observed.unwrap());
    notify_player("permission-failure");
    let ready = PathBuf::from(std::env::var_os("RUSTSTUDIO_PRIVATE_ACTIVITY").unwrap())
        .join("permission-retry");
    while !ready.is_file() {
        assert!(
            Instant::now() < deadline,
            "missing permission retry handoff"
        );
        super::draw(ctx, desktop, None, false);
        assert!(desktop.recorder.control().is_none());
        std::thread::sleep(Duration::from_millis(10));
    }
}

fn check_failed_preview_copy(
    ctx: &egui::Context,
    desktop: &mut Desktop,
    before: u64,
    observed: u64,
) {
    let failure = desktop.recorder.result.clone().unwrap().unwrap_err();
    let expected = desktop.recorder.last_preview_report.clone().unwrap();
    let copy = retry::click_text(ctx, desktop, "Copy last preview gaps");
    let [egui::OutputCommand::CopyText(report)] = copy.platform_output.commands.as_slice() else {
        panic!("missing failed preview gap copy");
    };
    assert_eq!(*report, expected);
    assert!(report.contains("Failed preview. Last available snapshot. No recording saved."));
    assert!(!report.contains("Cancelled preview") && !report.contains("Live snapshot"));
    assert!(!report.contains("tone-mic") && !report.contains(&failure));
    assert!(desktop.folder.is_empty() || !report.contains(&desktop.folder));
    let total = report
        .lines()
        .find_map(|line| line.strip_prefix("System audio  ·  Missing frames  ·  "))
        .unwrap()
        .split_whitespace()
        .next()
        .unwrap()
        .parse::<u64>()
        .unwrap();
    assert!(total >= observed && observed >= before + 480);
    assert_eq!(desktop.recorder.missing, [0; 2]);
    assert!(desktop.recorder.control().is_none());
    assert!(desktop.recorder.interrupted_audio.is_none());
    assert_eq!(desktop.recorder.result.as_ref().unwrap().as_ref().unwrap_err(), &failure);
    println!("Failed preview system loss (frames): {before} {observed} {total}");
}

fn check_pin_failure(ctx: &egui::Context, desktop: &mut Desktop, reason: &str) {
    assert!(desktop.recorder.failed_microphone_pin());
    assert!(desktop.recorder.fixed_microphone().unwrap().is_bound());
    assert_eq!(desktop.recorder.frames, 0);
    assert!(desktop.texture.is_none() && desktop.recorder.published_folder().is_none());
    assert_eq!(std::fs::read_dir(&desktop.folder).unwrap().count(), 0);
    let hint = desktop.recorder.retry_hint.unwrap();
    assert!(hint.contains(reason), "{hint}");
    let frame = super::draw(ctx, desktop, None, false).0;
    for label in ["Preview with default mic", "Retry preview"] {
        assert!(frame.shapes.iter().any(|shape| matches!(&shape.shape, egui::Shape::Text(t)
            if t.galley.text() == label && shape.clip_rect.contains_rect(t.visual_bounding_rect()))),
            "missing visible microphone guidance: {label}");
    }
}

pub(super) fn permission_trial(ctx: &egui::Context, desktop: &mut Desktop) {
    use std::time::{Duration, Instant};
    retry::click_text(ctx, desktop, "Keep the same microphone");
    lose_microphone_access(ctx, desktop);
    retry::click_text(ctx, desktop, "Retry preview");
    assert!(desktop.recorder.fixed_microphone().unwrap().is_bound());
    assert!(desktop.recorder.last_preview_report.is_none());
    assert!(desktop.recorder.retry_hint.is_none() && !desktop.recorder.failed_microphone_pin());
    assert!(desktop.recorder.control().unwrap().waiting());
    let deadline = Instant::now() + Duration::from_secs(8);
    loop {
        super::draw(ctx, desktop, None, false);
        assert!(Instant::now() < deadline, "retry never delivered audio and video");
        let signal = desktop.recorder.control().expect("retry exited early");
        assert!(signal.waiting() && signal.frames() == 0);
        if desktop.texture.is_some() && desktop.rms.iter().all(|&r| r > 0.001)
            && signal.preview_loss().is_some_and(|s| s.joint.current >= 4_800) {
            notify_player("retry-active");
            break;
        }
        std::thread::sleep(Duration::from_millis(10));
    }
    let finish = PathBuf::from(std::env::var_os("RUSTSTUDIO_PRIVATE_ACTIVITY").unwrap()).join("finish");
    while !finish.is_file() {
        assert!(Instant::now() < deadline);
        std::thread::sleep(Duration::from_millis(10));
    }
    retry::click_text(ctx, desktop, "Cancel preview");
    while desktop.recorder.control().is_some() {
        assert!(Instant::now() < deadline);
        super::draw(ctx, desktop, None, false);
        std::thread::sleep(Duration::from_millis(10));
    }
    assert_eq!(desktop.recorder.outcome, Some(studio_recorder::Outcome::Cancelled));
    assert_eq!(std::fs::read_dir(&desktop.folder).unwrap().count(), 0);
    println!("Pinned retry delivered fresh audio and video without saving.");
}
