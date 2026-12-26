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
