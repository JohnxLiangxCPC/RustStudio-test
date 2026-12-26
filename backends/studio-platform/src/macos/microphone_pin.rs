//! A selection belongs to one recording or Lite session. Keep the device UID
//! private and never retain a native audio queue across attempts.
use crate::FixedMicrophoneError;
use std::{
    io,
    sync::{
        OnceLock,
        atomic::{AtomicBool, Ordering},
    },
};

#[derive(Default)]
pub struct MicrophonePin(OnceLock<String>);

impl MicrophonePin {
    /// Selection survives a failed open. It does not guarantee availability.
    pub fn is_bound(&self) -> bool {
        self.0.get().is_some()
    }

    pub(super) fn apply(
        &self,
        current: impl Fn() -> io::Result<String>,
        select: impl FnOnce(&str) -> io::Result<()>,
    ) -> io::Result<()> {
        let expected = match self.0.get() {
            Some(uid) => uid,
            None => {
                let uid = current()?;
                if uid.is_empty() || uid.contains('\0') {
                    return Err(io::Error::other("Missing Core Audio microphone identity."));
                }
                self.0.get_or_init(|| uid)
            }
        };
        // Explicitly target even the first queue so it no longer tracks
        // changes to the system default. Never accept a substituted device.
        select(expected).map_err(selection_error)?;
        if current().map_err(selection_error)? != *expected {
            return Err(changed());
        }
        Ok(())
    }
}

fn selection_error(error: io::Error) -> io::Error {
    // Only an explicit device failure after binding identifies a lost input.
    if error.kind() == io::ErrorKind::NotFound {
        io::Error::new(error.kind(), FixedMicrophoneError::Unavailable(error))
    } else {
        error
    }
}

fn changed() -> io::Error {
    io::Error::other(FixedMicrophoneError::Changed)
}

/// Each queue has its own one-way stop signal. No locks, string comparisons
/// or device queries on the property notification thread.
#[derive(Default)]
pub(super) struct Route(AtomicBool);

impl Route {
    pub fn invalidate(&self) {
        self.0.store(true, Ordering::Release);
    }

    pub fn check(&self) -> io::Result<()> {
        if self.0.load(Ordering::Acquire) {
            return Err(changed());
        }
        Ok(())
    }

    /// The callback and teardown can both observe the same one-way
    /// notification. Report it once, without hiding independent failures.
    pub fn final_check<T>(&self, capture: &io::Result<T>) -> io::Result<()> {
        if matches!(
            capture
                .as_ref()
                .err()
                .and_then(FixedMicrophoneError::from_error),
            Some(FixedMicrophoneError::Changed)
        ) {
            return Ok(());
        }
        self.check()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::Cell;

    #[test]
    fn reopen_sets_original_before_reading_the_new_queue() {
        let pin = MicrophonePin::default();
        let selected = Cell::new(false);
        assert!(!pin.is_bound());
        pin.apply(
            || Ok("first".into()),
            |id| {
                assert_eq!(id, "first");
                selected.set(true);
                Ok(())
            },
        )
        .unwrap();
        assert!(selected.replace(false) && pin.is_bound());
        pin.apply(
            || {
                assert!(selected.get(), "reopen queried the new default");
                Ok("first".into())
            },
            |id| {
                assert_eq!(id, "first");
                selected.set(true);
                Ok(())
            },
        )
        .unwrap();
    }

    #[test]
    fn missing_identity_never_selects_or_binds() {
        let pin = MicrophonePin::default();
        for invalid in ["", "broken\0uid"] {
            assert!(
                pin.apply(|| Ok(invalid.into()), |_| panic!("unexpected selection"))
                    .is_err()
            );
        }
        let error = pin
            .apply(|| Err(io::ErrorKind::NotFound.into()), |_| unreachable!())
            .unwrap_err();
        assert!(FixedMicrophoneError::from_error(&error).is_none());
        assert!(!pin.is_bound());
    }

    #[test]
    fn disconnection_and_substitution_do_not_rebind_or_disclose_ids() {
        let pin = MicrophonePin::default();
        let error = pin
            .apply(
                || Ok("private-a".into()),
                |_| Err(io::ErrorKind::NotFound.into()),
            )
            .unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::NotFound);
        assert!(matches!(
            FixedMicrophoneError::from_error(&error),
            Some(FixedMicrophoneError::Unavailable(_))
        ));
        assert!(pin.is_bound());
        let error = pin
            .apply(
                || Ok("private-b".into()),
                |uid| {
                    assert_eq!(uid, "private-a");
                    Ok(())
                },
            )
            .unwrap_err();
        assert!(!error.to_string().contains("private"));
        assert!(matches!(
            FixedMicrophoneError::from_error(&error),
            Some(FixedMicrophoneError::Changed)
        ));
        pin.apply(
            || Ok("private-a".into()),
            |uid| {
                assert_eq!(uid, "private-a");
                Ok(())
            },
        )
        .unwrap();
    }

    #[test]
    fn a_bound_input_does_not_turn_denial_or_driver_faults_into_replacement_advice() {
        let pin = MicrophonePin::default();
        pin.apply(|| Ok("first".into()), |_| Ok(())).unwrap();
        for kind in [io::ErrorKind::PermissionDenied, io::ErrorKind::Other] {
            let error = pin
                .apply(|| unreachable!(), |_| Err(kind.into()))
                .unwrap_err();
            assert!(FixedMicrophoneError::from_error(&error).is_none());
        }
        let missing = pin
            .apply(|| Err(io::ErrorKind::NotFound.into()), |_| Ok(()))
            .unwrap_err();
        assert!(matches!(
            FixedMicrophoneError::from_error(&missing),
            Some(FixedMicrophoneError::Unavailable(_))
        ));
    }

    #[test]
    fn repeated_route_notification_keeps_one_typed_error_until_an_independent_failure() {
        let route = Route::default();
        route.invalidate();
        let capture = route.check();
        let final_check = route.final_check(&capture);
        let failure = crate::after_capture_cleanup(capture, [final_check]).unwrap_err();
        assert!(matches!(
            FixedMicrophoneError::from_error(&failure),
            Some(FixedMicrophoneError::Changed)
        ));
        assert_eq!(failure.to_string().matches("microphone changed").count(), 1);
        let conflict = crate::after_capture_cleanup::<(), _>(
            Err(failure),
            [Err(io::Error::other("dispose failed"))],
        )
        .unwrap_err();
        assert!(FixedMicrophoneError::from_error(&conflict).is_none());
        assert!(conflict.to_string().contains("dispose failed"));
    }

    #[test]
    fn route_loss_stops_this_queue_and_vetoes_stall_recovery() {
        let route = Route::default();
        route.check().unwrap();
        route.invalidate();
        for _ in 0..2 {
            assert!(route.check().is_err());
        }
        let stall = io::Error::new(io::ErrorKind::TimedOut, crate::DeliveryStall::Microphone);
        let error = crate::after_capture_cleanup::<(), _>(Err(stall), [route.check()]).unwrap_err();
        assert_eq!(crate::DeliveryStall::from_error(&error), None);
        Route::default().check().unwrap();
    }
}
