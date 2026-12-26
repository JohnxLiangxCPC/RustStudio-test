//! One grant and at most one image per CLI invocation. Never hold the state
//! lock while entering a framework that may call us back synchronously.
use super::Source;
use std::{
    io,
    sync::{Mutex, MutexGuard},
    time::{Duration, Instant},
};

pub(super) type Reply = io::Result<Option<Source>>;

pub(super) enum Request {
    Describe,
    Frame { cursor: bool },
}

enum Phase {
    Picking(Request, Instant),
    Waiting(Source, Instant),
    Finished(Reply),
    Closed,
}

pub(super) struct Probe(Mutex<Phase>);

impl Probe {
    pub fn new(request: Request, now: Instant) -> Self {
        Self(Mutex::new(Phase::Picking(
            request,
            now + Duration::from_secs(120),
        )))
    }

    fn state(&self, now: Instant) -> MutexGuard<'_, Phase> {
        let mut state = self.0.lock().unwrap_or_else(|err| err.into_inner());
        let timeout = match *state {
            Phase::Picking(_, end) if now >= end => "Source selection timed out.",
            Phase::Waiting(_, end) if now >= end => {
                "No image within five seconds. Check the selected source and retry."
            }
            _ => return state,
        };
        *state = Phase::Finished(Err(io::Error::new(io::ErrorKind::TimedOut, timeout)));
        state
    }

    /// Only the winning update can start a screenshot.
    pub fn selection(&self, now: Instant, reply: Reply) -> Option<(Source, bool)> {
        let mut state = self.state(now);
        let Phase::Picking(request, _) = &*state else {
            return None;
        };
        if let (Request::Frame { cursor }, Ok(Some(source))) = (request, &reply) {
            if let Err(error) = source.check_image_size() {
                *state = Phase::Finished(Err(error));
                return None;
            }
            let capture = (*source, *cursor);
            *state = Phase::Waiting(*source, now + Duration::from_secs(5));
            return Some(capture);
        }
        *state = Phase::Finished(reply);
        None
    }

    pub fn image(&self, now: Instant, size: io::Result<(usize, usize)>) {
        let mut state = self.state(now);
        let Phase::Waiting(source, _) = *state else {
            return;
        };
        *state = Phase::Finished(size.and_then(|(width, height)| {
            if (width, height) != (source.width as usize, source.height as usize) {
                return Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    "Unexpected ScreenCaptureKit image dimensions. Select the source again.",
                ));
            }
            Ok(Some(source))
        }));
    }

    pub fn take(&self, now: Instant) -> Option<Reply> {
        let mut state = self.state(now);
        if matches!(*state, Phase::Finished(_))
            && let Phase::Finished(reply) = std::mem::replace(&mut *state, Phase::Closed)
        {
            return Some(reply);
        }
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::macos::SourceKind;

    fn window() -> Source {
        Source::from_points(SourceKind::Window, 800.0, 450.0, 2.0).unwrap()
    }

    #[test]
    fn metadata_cancel_and_picker_failure_never_submit_an_image() {
        let now = Instant::now();
        let probe = Probe::new(Request::Describe, now);
        assert!(probe.selection(now, Ok(Some(window()))).is_none());
        assert_eq!(probe.take(now).unwrap().unwrap().unwrap().width, 1600);
        for cancel in [true, false] {
            let probe = Probe::new(Request::Frame { cursor: true }, now);
            let result = if cancel {
                Ok(None)
            } else {
                Err(io::Error::other("picker failed"))
            };
            assert!(probe.selection(now, result).is_none());
            assert!(probe.selection(now, Ok(Some(window()))).is_none());
            let reply = probe.take(now).unwrap();
            if cancel {
                assert!(reply.unwrap().is_none());
            } else {
                assert!(reply.is_err());
            }
        }
    }

    #[test]
    fn accept_one_matching_frame_and_preserve_cursor_choice() {
        let now = Instant::now();
        for cursor in [false, true] {
            let probe = Probe::new(Request::Frame { cursor }, now);
            assert_eq!(probe.selection(now, Ok(Some(window()))).unwrap().1, cursor);
            assert!(probe.selection(now, Ok(Some(window()))).is_none());
            assert!(probe.take(now).is_none());
            probe.image(now, Ok((1600, 900)));
            probe.image(now, Err(io::Error::other("duplicate")));
            assert_eq!(probe.take(now).unwrap().unwrap().unwrap().height, 900);
            assert!(probe.take(now).is_none());
        }
    }

    #[test]
    fn late_updates_cannot_restart_capture_or_overwrite_a_timeout() {
        let start = Instant::now();
        let probe = Probe::new(Request::Frame { cursor: true }, start);
        let late = start + Duration::from_secs(120);
        assert!(probe.selection(late, Ok(Some(window()))).is_none());
        assert_eq!(
            probe.take(late).unwrap().unwrap_err().kind(),
            io::ErrorKind::TimedOut
        );

        let probe = Probe::new(Request::Frame { cursor: true }, start);
        let selected = start + Duration::from_secs(119);
        assert!(probe.selection(selected, Ok(Some(window()))).is_some());
        assert!(probe.take(late).is_none());
        let expired = selected + Duration::from_secs(5);
        probe.image(expired, Ok((1600, 900)));
        assert_eq!(
            probe.take(expired).unwrap().unwrap_err().kind(),
            io::ErrorKind::TimedOut
        );
    }

    #[test]
    fn reject_oversized_sources_and_wrong_or_missing_images() {
        let now = Instant::now();
        let probe = Probe::new(Request::Frame { cursor: false }, now);
        let huge = Source {
            width: u32::MAX,
            ..window()
        };
        assert!(probe.selection(now, Ok(Some(huge))).is_none());
        assert!(probe.take(now).unwrap().is_err());
        for reply in [Ok((800, 450)), Ok((0, 0)), Err(io::Error::other("closed"))] {
            let probe = Probe::new(Request::Frame { cursor: false }, now);
            probe.selection(now, Ok(Some(window())));
            probe.image(now, reply);
            assert!(probe.take(now).unwrap().is_err());
        }
    }
}
