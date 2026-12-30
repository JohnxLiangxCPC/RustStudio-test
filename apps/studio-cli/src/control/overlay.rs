//! Publish an immutable scene overlay between output slots. A retry shares
//! commands, but an unrelated recording starts without a scene.
use super::Control;
use std::{io, sync::Arc};
use studio_platform::overlay::Overlay;

impl Control {
    /// Replace the applied 320x180 straight RGBA snapshot only after validation.
    pub fn apply_overlay(&self, pixels: &[[u8; 4]]) -> io::Result<()> {
        let next = Overlay::new(pixels)?;
        if next.is_empty() {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "The overlay has no visible pixels",
            ));
        }
        self.replace_overlay(Some(Arc::new(next)));
        Ok(())
    }

    pub fn clear_overlay(&self) {
        self.replace_overlay(None);
    }

    fn replace_overlay(&self, next: Option<Arc<Overlay>>) {
        let old = std::mem::replace(&mut *self.0.commands.overlay.lock().unwrap(), next);
        drop(old);
    }

    pub fn overlay_active(&self) -> bool {
        self.overlay().is_some()
    }

    pub(crate) fn overlay(&self) -> Option<Arc<Overlay>> {
        self.0.commands.overlay.lock().unwrap().clone()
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
}
