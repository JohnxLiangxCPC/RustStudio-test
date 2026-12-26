//! A session retains only the opaque WASAPI endpoint ID, never a COM object.
use std::{io, sync::OnceLock};
use windows::{
    Win32::{
        Media::Audio::{IMMDevice, IMMDeviceEnumerator, eCapture, eConsole},
        System::Com::CoTaskMemFree,
    },
    core::HSTRING,
};

/// Share this between explicitly linked previews or attempts to keep the original
/// microphone, even if Windows changes the default after disconnection.
#[derive(Default)]
pub struct MicrophonePin(OnceLock<HSTRING>);

impl MicrophonePin {
    /// Whether a capture endpoint was selected. This does not imply it is
    /// still available, or that activation succeeded.
    pub fn is_bound(&self) -> bool {
        self.0.get().is_some()
    }

    pub(super) fn device(&self, devices: &IMMDeviceEnumerator) -> io::Result<IMMDevice> {
        // SAFETY: the caller holds the worker's COM apartment. The endpoint
        // ID remains live through GetDevice and no interface leaves the worker.
        unsafe {
            self.resolve(
                || {
                    devices
                        .GetDefaultAudioEndpoint(eCapture, eConsole)
                        .map_err(io::Error::other)
                },
                |id| devices.GetDevice(id).map_err(io::Error::other),
                |device| {
                    let id = device.GetId().map_err(io::Error::other)?;
                    if id.is_null() {
                        return Err(io::Error::other("Missing WASAPI microphone identity."));
                    }
                    // GetId allocates a NUL-terminated string with the COM allocator.
                    let copy = HSTRING::from_wide(id.as_wide());
                    CoTaskMemFree(Some(id.0.cast()));
                    Ok(copy)
                },
            )
        }
    }

    fn resolve<T>(
        &self,
        default: impl FnOnce() -> io::Result<T>,
        lookup: impl FnOnce(&HSTRING) -> io::Result<T>,
        identity: impl FnOnce(&T) -> io::Result<HSTRING>,
    ) -> io::Result<T> {
        if let Some(id) = self.0.get() {
            let device = lookup(id)?;
            if identity(&device)? != *id {
                return Err(io::Error::other(crate::FixedMicrophoneError::Changed));
            }
            return Ok(device);
        }

        let device = default()?;
        let id = identity(&device)?;
        if id.is_empty() || self.0.set(id).is_err() {
            return Err(io::Error::other(
                "Could not fix the microphone for this recording.",
            ));
        }
        Ok(device)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn retry_uses_only_the_original_id_even_after_lookup_failure() {
        let pin = MicrophonePin::default();
        assert!(!pin.is_bound());
        let id = HSTRING::from("Mic-舊");
        let initial = pin
            .resolve(|| Ok(1), |_| panic!(), |_| Ok(id.clone()))
            .unwrap();
        assert_eq!(initial, 1);
        assert!(pin.is_bound());
        let missing = pin
            .resolve::<u8>(
                || panic!("must not use the new default"),
                |key| {
                    assert_eq!(key, &id);
                    Err(io::ErrorKind::NotFound.into())
                },
                |_| panic!(),
            )
            .unwrap_err();
        assert!(pin.is_bound());
        assert_eq!(missing.kind(), io::ErrorKind::NotFound);
        let changed = pin
            .resolve(|| panic!(), |_| Ok(2), |_| Ok(HSTRING::from("Mic-new")))
            .unwrap_err();
        assert!(!changed.to_string().contains("Mic-"));
        let changed = super::super::failure::context(
            super::super::Endpoint::Microphone,
            "opening fixed",
            changed,
        );
        assert!(matches!(
            crate::FixedMicrophoneError::from_error(&changed),
            Some(crate::FixedMicrophoneError::Changed)
        ));
        let restored = pin
            .resolve(
                || panic!(),
                |key| {
                    assert_eq!(key, &id);
                    Ok(3)
                },
                |_| Ok(id.clone()),
            )
            .unwrap();
        assert_eq!(restored, 3);
    }

    #[test]
    fn unavailable_or_empty_identity_cannot_start_a_fixed_session() {
        for bad in [
            Ok(HSTRING::new()),
            Err(io::ErrorKind::PermissionDenied.into()),
        ] {
            let pin = MicrophonePin::default();
            assert!(pin.resolve(|| Ok(1), |_| panic!(), |_| bad).is_err());
            assert!(!pin.is_bound());
        }
    }
}
