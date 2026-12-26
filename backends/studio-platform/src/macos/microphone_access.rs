//! Keep microphone authorization independent of screen or playback access.
use std::io;

#[derive(PartialEq, Eq)]
enum Access {
    Undetermined,
    Restricted,
    Denied,
    Granted,
    Unknown,
}

fn check(
    request: bool,
    status: impl Fn() -> Access,
    prompt: impl FnOnce() -> io::Result<bool>,
) -> io::Result<()> {
    let initial = status();
    let reason = match initial {
        Access::Granted => return Ok(()),
        Access::Undetermined if request => {
            if prompt()? && status() == Access::Granted {
                return Ok(());
            }
            "Microphone access was not granted. Check System Settings > Privacy & Security > Microphone."
        }
        Access::Undetermined => {
            "Microphone access is undecided. Use probe-macos-mic-access --request to request it."
        }
        Access::Restricted => "Microphone access is restricted on this Mac.",
        Access::Denied => {
            "Microphone access denied. Check System Settings > Privacy & Security > Microphone."
        }
        Access::Unknown => "Unknown microphone authorization status.",
    };
    Err(io::Error::new(io::ErrorKind::PermissionDenied, reason))
}

#[cfg(all(target_os = "macos", feature = "macos-capture"))]
pub(crate) mod native {
    use super::{Access, check};
    use block2::RcBlock;
    use objc2::{rc::autoreleasepool, runtime::Bool};
    use objc2_av_foundation::{
        AVAuthorizationStatus, AVCaptureDevice, AVMediaType, AVMediaTypeAudio,
    };
    use objc2_foundation::{NSBundle, NSDate, NSRunLoop, NSString, ns_string};
    use std::{
        io,
        sync::mpsc::{TryRecvError, sync_channel},
        time::{Duration, Instant},
    };

    pub(crate) fn require_usage() -> io::Result<()> {
        let description = NSBundle::mainBundle()
            .objectForInfoDictionaryKey(ns_string!("NSMicrophoneUsageDescription"));
        if description
            .as_deref()
            .and_then(|v| v.downcast_ref::<NSString>())
            .is_some_and(|s| !s.to_string().trim().is_empty())
        {
            Ok(())
        } else {
            Err(io::Error::other(
                "Missing NSMicrophoneUsageDescription in the main executable. Rebuild the CLI with macos-capture.",
            ))
        }
    }

    fn prompt(audio: &AVMediaType) -> io::Result<bool> {
        require_usage()?;
        let (tx, rx) = sync_channel(1);
        let reply = RcBlock::new(move |granted: Bool| {
            let _ = tx.try_send(granted.as_bool());
        });
        let deadline = Instant::now() + Duration::from_secs(120);
        // SAFETY: Only AVMediaTypeAudio reaches this function. AVFoundation
        // copies the block, whose sender survives a late reply.
        unsafe { AVCaptureDevice::requestAccessForMediaType_completionHandler(audio, &reply) };
        let run_loop = NSRunLoop::currentRunLoop();
        while Instant::now() < deadline {
            match rx.try_recv() {
                Ok(granted) => return Ok(granted),
                Err(TryRecvError::Disconnected) => break,
                Err(TryRecvError::Empty) => autoreleasepool(|_| {
                    run_loop.runUntilDate(&NSDate::dateWithTimeIntervalSinceNow(0.02));
                }),
            }
        }
        Err(io::Error::new(
            io::ErrorKind::TimedOut,
            "No microphone authorization reply within 120 seconds.",
        ))
    }

    /// Check access without opening a device. Only an explicit request can
    /// display the system prompt when no decision has been made.
    pub fn check_microphone_access(request: bool) -> io::Result<()> {
        if !objc2::available!(macos = 14.0) {
            return Err(io::Error::new(
                io::ErrorKind::Unsupported,
                "Microphone checks require macOS 14+.",
            ));
        }
        autoreleasepool(|_| {
            // SAFETY: Immutable system constant. Only the audio media type
            // is passed to the authorization methods.
            let audio = unsafe { AVMediaTypeAudio }
                .ok_or_else(|| io::Error::other("AVFoundation audio unavailable."))?;
            let status = || match unsafe { AVCaptureDevice::authorizationStatusForMediaType(audio) }
            {
                AVAuthorizationStatus::Authorized => Access::Granted,
                AVAuthorizationStatus::NotDetermined => Access::Undetermined,
                AVAuthorizationStatus::Denied => Access::Denied,
                AVAuthorizationStatus::Restricted => Access::Restricted,
                _ => Access::Unknown,
            };
            check(request, status, || prompt(audio))
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::cell::Cell;

    #[test]
    fn queries_and_known_decisions_never_request_access() {
        let forbidden = || panic!("unexpected prompt");
        assert!(
            check(false, || Access::Undetermined, forbidden)
                .unwrap_err()
                .to_string()
                .contains("--request")
        );
        for request in [false, true] {
            check(request, || Access::Granted, forbidden).unwrap();
            for status in [|| Access::Denied, || Access::Restricted, || Access::Unknown] {
                assert_eq!(
                    check(request, status, forbidden).unwrap_err().kind(),
                    io::ErrorKind::PermissionDenied
                );
            }
        }
    }

    #[test]
    fn grant_needs_a_positive_reply_and_confirmed_status() {
        for reply in [true, false] {
            for confirmed in [true, false] {
                let prompted = Cell::new(false);
                let result = check(
                    true,
                    || {
                        if prompted.get() && confirmed {
                            Access::Granted
                        } else {
                            Access::Undetermined
                        }
                    },
                    || {
                        assert!(!prompted.replace(true));
                        Ok(reply)
                    },
                );
                assert_eq!(result.is_ok(), reply && confirmed);
                assert!(prompted.get());
            }
        }
    }

    #[test]
    fn missing_purpose_or_timeout_cannot_grant_access() {
        for kind in [io::ErrorKind::Other, io::ErrorKind::TimedOut] {
            let error = check(true, || Access::Undetermined, || Err(kind.into())).unwrap_err();
            assert_eq!(error.kind(), kind);
        }
    }
}
