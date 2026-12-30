//! Publish an immutable scene overlay between output slots. A retry shares
//! commands, but an unrelated recording starts without a scene.
use super::Control;
use std::{io, sync::Arc};
use studio_platform::overlay::Overlay;

#[derive(Default)]
pub(super) struct Track {
    shown: Option<Arc<Overlay>>,
    fade: Option<Arc<Fade>>,
    elapsed: u32,
}

struct Fade {
    from: Option<Arc<Overlay>>,
    to: Option<Arc<Overlay>>,
    slots: u32,
}

fn snapshot(pixels: &[[u8; 4]]) -> io::Result<Arc<Overlay>> {
    let next = Overlay::new(pixels)?;
    if next.is_empty() {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "The overlay has no visible pixels",
        ));
    }
    Ok(Arc::new(next))
}

impl Control {
    /// Replace the applied 320x180 straight RGBA snapshot only after validation.
    pub fn apply_overlay(&self, pixels: &[[u8; 4]]) -> io::Result<()> {
        self.replace_overlay(Some(snapshot(pixels)?), false);
        Ok(())
    }

    /// Crossfade over 300 ms of output slots. A new command starts at the
    /// last published step, even when interrupting an earlier transition.
    pub fn fade_overlay(&self, pixels: &[[u8; 4]]) -> io::Result<()> {
        self.replace_overlay(Some(snapshot(pixels)?), true);
        Ok(())
    }

    pub fn clear_overlay(&self) {
        self.replace_overlay(None, false);
    }

    pub fn fade_out_overlay(&self) {
        self.replace_overlay(None, true);
    }

    fn replace_overlay(&self, next: Option<Arc<Overlay>>, fade: bool) {
        let mut track = self.0.commands.overlay.lock().unwrap();
        let replacement = if fade && (track.shown.is_some() || next.is_some()) {
            let from = track.shown.clone();
            Track {
                shown: from.clone(),
                fade: Some(Arc::new(Fade {
                    from,
                    to: next,
                    slots: self.mode().fps() * 3 / 10,
                })),
                elapsed: 0,
            }
        } else {
            Track {
                shown: next,
                ..Default::default()
            }
        };
        let old = std::mem::replace(&mut *track, replacement);
        drop(track);
        drop(old);
    }

    /// UI polling never advances the program clock.
    pub fn overlay_active(&self) -> bool {
        let track = self.0.commands.overlay.lock().unwrap();
        track.shown.is_some() || track.fade.is_some()
    }

    pub fn overlay_fading(&self) -> bool {
        self.0.commands.overlay.lock().unwrap().fade.is_some()
    }

    /// Single playout consumer. An edit arriving during the calculation
    /// owns the next slot and cannot be overwritten by the in-flight step.
    pub(crate) fn overlay(&self) -> Option<Arc<Overlay>> {
        let mut track = self.0.commands.overlay.lock().unwrap();
        let Some(fade) = track.fade.clone() else {
            return track.shown.clone();
        };
        let position = track.elapsed + 1;
        if position == fade.slots {
            let old = std::mem::replace(
                &mut *track,
                Track {
                    shown: fade.to.clone(),
                    ..Default::default()
                },
            );
            drop(track);
            drop(old);
            return fade.to.clone();
        }
        drop(track);
        let phase = ((position * 255 + fade.slots / 2) / fade.slots) as u8;
        let result = Arc::new(Overlay::crossfade(
            fade.from.as_deref(),
            fade.to.as_deref(),
            phase,
        ));
        let mut track = self.0.commands.overlay.lock().unwrap();
        if track
            .fade
            .as_ref()
            .is_some_and(|active| Arc::ptr_eq(active, &fade))
        {
            track.elapsed = position;
            let old = track.shown.replace(result.clone());
            drop(track);
            drop(old);
        }
        Some(result)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sharing_is_limited_to_the_same_session_and_failed_edits_preserve_the_last_snapshot() {
        let control = Control::with_preview();
        let retry = control.next_attempt();
        let mut frame = vec![[0; 4]; 320 * 180];
        assert!(!control.overlay_active());
        assert!(control.apply_overlay(&frame).is_err());
        frame[0] = [255, 0, 0, 255];
        control.apply_overlay(&frame).unwrap();
        let saved = retry.overlay().unwrap();
        assert!(control.apply_overlay(&frame[1..]).is_err());
        assert!(Arc::ptr_eq(&saved, &retry.overlay().unwrap()));
        frame[0] = [0, 255, 0, 255];
        control.apply_overlay(&frame).unwrap();
        assert!(!Arc::ptr_eq(&saved, &retry.overlay().unwrap()));
        assert!(!Control::with_preview().overlay_active());
        retry.clear_overlay();
        assert!(!control.overlay_active());
        assert!(!saved.is_empty());
    }

    #[test]
    fn overlay_fade_uses_slots_not_ui_polls_and_can_be_interrupted() {
        use studio_platform::Yuv420Layout;
        for mode in crate::RecordingMode::ALL {
            let control = Control(Arc::new(super::super::Shared::preview(mode)));
            let source = vec![16; mode.nv12_bytes()];
            let white = vec![[255; 4]; 320 * 180];
            let next = || {
                control.overlay().map_or(16, |o| {
                    o.compose(mode, Yuv420Layout::Nv12, &source).unwrap()[0]
                })
            };
            let slots = mode.fps() * 3 / 10;
            control.fade_overlay(&white).unwrap();
            for _ in 0..30 {
                assert!(control.overlay_active() && control.overlay_fading());
            }
            let mut last = 16;
            for _ in 0..slots {
                let v = next();
                assert!(v > last);
                last = v;
            }
            assert_eq!(last, 235);
            assert!(!control.overlay_fading());
            control.fade_out_overlay();
            let partial = next();
            assert!(partial < 235 && partial > 16);
            assert!(control.fade_overlay(&[]).is_err());
            let darker = next();
            assert!(darker < partial);
            control.fade_overlay(&white).unwrap();
            let brighter = next();
            assert!(brighter > darker && brighter < 235);
            control.clear_overlay();
            assert_eq!(next(), 16);
            assert!(!control.overlay_active());
            control.apply_overlay(&white).unwrap();
            control.fade_out_overlay();
            for _ in 1..slots {
                assert!(next() > 16);
            }
            assert_eq!(next(), 16);
            assert!(!control.overlay_active() && !control.overlay_fading());
        }
    }
}
