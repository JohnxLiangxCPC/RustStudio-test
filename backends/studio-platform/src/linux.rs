//! Single-use XDG ScreenCast sessions. Only the portal authorizes a source.
//! Never reconnect using an old node number or a saved restore token.
use ashpd::{
    Error, PortalError,
    desktop::{
        PersistMode, ResponseError,
        screencast::{CursorMode, Screencast, SelectSourcesOptions, SourceType},
    },
};
use std::{
    io,
    os::fd::{AsFd, BorrowedFd},
};

#[cfg(feature = "linux-pipewire")]
pub mod audio;
#[cfg(feature = "linux-pipewire")]
pub use crate::schedstat::{ThreadCost, ThreadMeter, current_thread_counters, measure_thread};
#[cfg(feature = "linux-pipewire")]
pub mod video;

#[cfg(feature = "linux-folder")]
pub(crate) mod folder;

#[cfg(feature = "linux-shortcuts")]
pub mod shortcuts;

pub struct Selection {
    /// Compositor coordinates may differ from negotiated pixel dimensions.
    pub logical_size: Option<(i32, i32)>,
    pub node: u32,
    pub serial: Option<u64>,
}

/// Only modes supported by both the portal and our pixel pipeline are useful.
/// Separate pointer metadata is not part of the captured image.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum CursorFailure {
    CannotInclude,
    CannotHide,
    NoSupportedMode,
}

impl CursorFailure {
    /// Follow the recording progress report without matching diagnostic text.
    pub fn from_error(error: &io::Error) -> Option<Self> {
        let mut cause: &(dyn std::error::Error + 'static) = error;
        loop {
            if let Some(failure) = cause.downcast_ref::<Self>().or_else(|| {
                cause
                    .downcast_ref::<io::Error>()?
                    .get_ref()?
                    .downcast_ref::<Self>()
            }) {
                return Some(*failure);
            }
            cause = cause.source()?;
        }
    }
}

impl std::fmt::Display for CursorFailure {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(match self {
            Self::CannotInclude => "The screen sharing portal cannot include the cursor. To hide it, clear Include cursor or use --no-cursor.",
            Self::CannotHide => "The screen sharing portal cannot hide the cursor. Only continue if it is safe to show it. Select Include cursor or omit --no-cursor.",
            Self::NoSupportedMode => "The screen sharing portal offers neither hidden nor embedded cursors. Check the desktop portal backend.",
        })
    }
}

impl std::error::Error for CursorFailure {}

fn options(
    version: u32,
    sources: SourceType,
    modes: CursorMode,
    cursor: bool,
) -> io::Result<SelectSourcesOptions> {
    let types = sources & (SourceType::MONITOR | SourceType::WINDOW);
    if types.is_empty() {
        return Err(io::Error::new(
            io::ErrorKind::Unsupported,
            "portal offers no monitor or window",
        ));
    }
    let mode = if cursor {
        CursorMode::EMBEDDED
    } else {
        CursorMode::HIDDEN
    };
    if !modes.contains(mode) {
        let failure = if modes.contains(CursorMode::HIDDEN) {
            CursorFailure::CannotInclude
        } else if modes.contains(CursorMode::EMBEDDED) {
            CursorFailure::CannotHide
        } else {
            CursorFailure::NoSupportedMode
        };
        return Err(io::Error::new(io::ErrorKind::Unsupported, failure));
    }
    let mut options = SelectSourcesOptions::default()
        .set_sources(types)
        .set_multiple(false);
    if version >= 2 {
        options = options.set_cursor_mode(mode);
    }
    if version >= 4 {
        options = options.set_persist_mode(PersistMode::DoNot);
    }
    Ok(options)
}

fn result<T>(response: Result<T, Error>) -> io::Result<Option<T>> {
    match response {
        Ok(value) => Ok(Some(value)),
        Err(
            Error::Response(ResponseError::Cancelled) | Error::Portal(PortalError::Cancelled(_)),
        ) => Ok(None),
        Err(error) => Err(io::Error::other(format!("XDG ScreenCast portal: {error}"))),
    }
}

fn validate(
    count: usize,
    node: u32,
    source: Option<SourceType>,
    allowed: SourceType,
) -> io::Result<()> {
    if count != 1
        || node == u32::MAX
        || source.is_some_and(|kind| {
            !(kind == SourceType::MONITOR || kind == SourceType::WINDOW) || !allowed.contains(kind)
        })
    {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "expected exactly one selected monitor or window",
        ));
    }
    Ok(())
}

/// Call on a worker thread. A successful selection supplies a scoped PipeWire
/// remote. Close the session after consuming the stream or on any error.
pub fn with_selection<T>(
    cursor: bool,
    consume: impl FnOnce(&Selection, BorrowedFd<'_>) -> io::Result<T>,
) -> io::Result<Option<T>> {
    futures_lite::future::block_on(async {
        let unavailable = |error| {
            io::Error::other(format!(
                "XDG ScreenCast portal unavailable. Check the desktop session and portal backend. {error}"
            ))
        };
        let proxy = Screencast::new().await.map_err(unavailable)?;
        let version = proxy.version();
        let types = proxy.available_source_types().await.map_err(unavailable)?;
        let modes = if version >= 2 {
            proxy.available_cursor_modes().await.map_err(unavailable)?
        } else {
            CursorMode::HIDDEN
        };
        let request = options(version, types, modes, cursor)?;
        let Some(session) = result(proxy.create_session(Default::default()).await)? else {
            return Ok(None);
        };
        let outcome = async {
            let selected = proxy
                .select_sources(&session, request)
                .await
                .and_then(|r| r.response());
            if result(selected)?.is_none() {
                return Ok(None);
            }
            let started = proxy
                .start(&session, None, Default::default())
                .await
                .and_then(|r| r.response());
            let Some(streams) = result(started)? else {
                return Ok(None);
            };
            let stream = streams.streams().first().ok_or_else(|| {
                io::Error::new(io::ErrorKind::InvalidData, "portal returned no stream")
            })?;
            let node = stream.pipe_wire_node_id();
            validate(streams.streams().len(), node, stream.source_type(), types)?;
            let selection = Selection {
                node,
                serial: stream.pipewire_serial(),
                logical_size: stream.size(),
            };
            let remote = proxy
                .open_pipe_wire_remote(&session, Default::default())
                .await
                .map_err(io::Error::other)?;
            consume(&selection, remote.as_fd()).map(Some)
        }
        .await;
        // A dismissed picker can already have invalidated the session. Preserve
        // that result or the original failure while still attempting cleanup.
        let closed = session.close().await;
        if matches!(outcome, Ok(None)) {
            return outcome;
        }
        crate::after_capture_cleanup(outcome, [closed.map_err(io::Error::other)])
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn request_only_supported_sources_and_never_persist() {
        let selected = options(
            4,
            SourceType::WINDOW | SourceType::VIRTUAL,
            CursorMode::EMBEDDED,
            true,
        )
        .unwrap();
        let selected = serde_json::to_value(selected).unwrap();
        assert_eq!(selected["multiple"]["value"], false);
        assert_eq!(selected["types"]["value"], SourceType::WINDOW.bits());
        assert_eq!(
            selected["cursor_mode"]["value"],
            CursorMode::EMBEDDED.bits()
        );
        assert_eq!(selected["persist_mode"]["value"], 0);
        assert!(selected.get("restore_token").is_none());
        let old = options(1, SourceType::MONITOR, CursorMode::HIDDEN, false).unwrap();
        let old = serde_json::to_value(old).unwrap();
        assert!(old.get("cursor_mode").is_none());
        assert!(old.get("persist_mode").is_none());
    }

    #[test]
    fn unsupported_capabilities_do_not_change_the_request() {
        assert!(options(4, SourceType::VIRTUAL, CursorMode::HIDDEN, false).is_err());
        assert!(options(4, SourceType::WINDOW, CursorMode::METADATA, true).is_err());
        assert!(options(4, SourceType::WINDOW, CursorMode::EMBEDDED, false).is_err());
    }

    #[test]
    fn cursor_recovery_depends_on_the_advertised_pixel_modes() {
        use CursorFailure::*;
        for (modes, requested, expected) in [
            (CursorMode::HIDDEN, true, CannotInclude),
            (CursorMode::EMBEDDED, false, CannotHide),
            (
                CursorMode::METADATA | CursorMode::HIDDEN,
                true,
                CannotInclude,
            ),
            (
                CursorMode::METADATA | CursorMode::EMBEDDED,
                false,
                CannotHide,
            ),
            (CursorMode::METADATA, false, NoSupportedMode),
            (CursorMode::empty(), true, NoSupportedMode),
        ] {
            let error = options(4, SourceType::WINDOW, modes, requested).unwrap_err();
            assert_eq!(error.kind(), io::ErrorKind::Unsupported);
            assert_eq!(CursorFailure::from_error(&error), Some(expected));
            let copy = io::Error::new(error.kind(), error.to_string());
            assert_eq!(CursorFailure::from_error(&copy), None);
        }
    }

    #[test]
    fn distinguish_cancellation_and_invalid_streams_from_success() {
        assert_eq!(
            result::<()>(Err(Error::Response(ResponseError::Cancelled))).unwrap(),
            None
        );
        assert!(result::<()>(Err(Error::Response(ResponseError::Other))).is_err());
        let allowed = SourceType::WINDOW;
        assert!(validate(1, 12, Some(allowed), allowed).is_ok());
        assert!(validate(1, 12, None, allowed).is_ok());
        assert!(validate(2, 12, None, allowed).is_err());
        assert!(validate(1, u32::MAX, None, allowed).is_err());
        assert!(validate(1, 12, Some(SourceType::MONITOR), allowed).is_err());
    }
}
