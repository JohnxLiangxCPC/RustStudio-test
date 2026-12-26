#![cfg(all(target_os = "linux", feature = "linux-portal"))]

//! A private message bus exercises request/response ordering and session
//! cleanup without talking to the user's desktop or opening real devices.
#[path = "fixtures/bus.rs"]
mod bus;
#[path = "fixtures/portal.rs"]
mod portal;
#[path = "fixtures/requests.rs"]
mod requests;
use portal::{CursorMode, Log};
use std::os::unix::net::UnixStream;
use studio_platform::linux::{CursorFailure, with_selection};

#[test]
fn private_bus() {
    if let Ok(case) = std::env::var("STUDIO_TEST_PORTAL") {
        return isolated_session(&case);
    }
    for case in [
        "cancel",
        "hidden-only",
        "embedded-only",
        "metadata-only",
        "success",
        "consumer-error",
        #[cfg(feature = "linux-pipewire")]
        "disconnected",
    ] {
        bus::run("private_bus", "STUDIO_TEST_PORTAL", case, "15s");
    }
}

fn isolated_session(case: &str) {
    let log = Log::default();
    let modes = match case {
        "hidden-only" => CursorMode::HIDDEN,
        "embedded-only" => CursorMode::EMBEDDED,
        "metadata-only" => CursorMode::METADATA,
        _ => CursorMode::HIDDEN | CursorMode::EMBEDDED,
    };
    let _service = portal::serve(
        log.clone(),
        42,
        None,
        (case == "cancel").then_some(1),
        modes,
    );
    if let Some(failure) = match case {
        "hidden-only" => Some(CursorFailure::CannotInclude),
        "embedded-only" => Some(CursorFailure::CannotHide),
        "metadata-only" => Some(CursorFailure::NoSupportedMode),
        _ => None,
    } {
        let rejected =
            with_selection::<()>(case != "embedded-only", |_, _| panic!("unexpected capture"))
                .unwrap_err();
        assert_eq!(CursorFailure::from_error(&rejected), Some(failure));
        assert!(log.lock().unwrap().is_empty());
        if case == "metadata-only" {
            return;
        }
    }
    let outcome = with_selection(case != "hidden-only", |selection, fd| {
        assert_eq!(selection.node, 42);
        assert_eq!(selection.logical_size, Some((1234, 567)));
        #[cfg(feature = "linux-pipewire")]
        if case == "disconnected" {
            let error = studio_platform::linux::video::first_frame(selection, fd).unwrap_err();
            assert_ne!(error.kind(), std::io::ErrorKind::TimedOut);
            return Err(std::io::Error::other("consumer failed"));
        }
        let _socket = UnixStream::from(fd.try_clone_to_owned()?);
        if case == "consumer-error" {
            return Err(std::io::Error::other("consumer failed"));
        }
        Ok(12)
    });
    let calls = log.lock().unwrap();
    if case == "cancel" {
        assert_eq!(outcome.unwrap(), None);
        assert_eq!(*calls, ["create", "select", "start", "close"]);
    } else {
        if matches!(case, "success" | "hidden-only" | "embedded-only") {
            assert_eq!(outcome.unwrap(), Some(12));
        } else {
            assert_eq!(outcome.unwrap_err().to_string(), "consumer failed");
        }
        assert_eq!(*calls, ["create", "select", "start", "remote", "close"]);
    }
}
