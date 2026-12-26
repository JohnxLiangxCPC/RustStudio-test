//! The picker and capture driver stay on the caller thread. Construct and
//! destroy both native encoders on the worker, even when capture is cancelled.
use super::{Interval, STEP, Stereo, invalid};
use std::{io, sync::mpsc, thread};

const QUEUE: usize = 6;

pub(super) trait Writer {
    type Output: Send;
    fn write(&mut self, index: u32, nv12: &[u8], pcm: &[Stereo; STEP]) -> io::Result<()>;
    fn finish(self, frames: u32) -> io::Result<Self::Output>;
}

struct Frame {
    pixels: Vec<u8>,
    pcm: Box<[Stereo; STEP]>,
}

// The cleanup helpers preserve the typed cause only when every capture
// resource closed successfully. Other WouldBlock errors must still abort.
#[derive(Debug)]
struct QueueFull(u32);

impl std::fmt::Display for QueueFull {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("macOS encoder queue full.")
    }
}
impl std::error::Error for QueueFull {}

// A failed channel operation just reflects the worker's own error. After
// a cleanup failure the caller instead returns a distinct combined error.
#[derive(Debug)]
struct WorkerStopped;

impl std::fmt::Display for WorkerStopped {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str("macOS encoder stopped.")
    }
}
impl std::error::Error for WorkerStopped {}

enum Message {
    Frame(Frame),
    Finish(u32),
}

pub(super) fn run<W: Writer, R>(
    open: impl FnOnce() -> io::Result<W> + Send,
    capture: impl FnOnce(&mut dyn FnMut(Interval<'_>) -> io::Result<()>) -> io::Result<Option<(R, u32)>>,
) -> io::Result<Option<(R, W::Output)>> {
    let (send, receive) = mpsc::sync_channel(QUEUE);
    let (recycle, spare) = mpsc::sync_channel(QUEUE + 1);
    let (ready, started) = mpsc::sync_channel(0);
    thread::scope(|scope| {
        let worker = thread::Builder::new()
            .name("macos-mp4".into())
            .spawn_scoped(scope, move || {
                let mut writer = open()?;
                if ready.send(()).is_err() {
                    return Ok(None);
                }
                let mut frames = 0;
                for message in receive {
                    match message {
                        Message::Frame(frame) => {
                            writer.write(frames, &frame.pixels, &frame.pcm)?;
                            frames += 1;
                            let _ = recycle.try_send(frame);
                        }
                        Message::Finish(count) => {
                            if count == 0 || count != frames {
                                return Err(invalid("Capture and encoder frame counts differ."));
                            }
                            return writer.finish(count).map(Some);
                        }
                    }
                }
                // Dropping the sender without Finish always aborts publication.
                Ok(None)
            })?;
        let mut next = None;
        let mut count = 0;
        let result = if started.recv().is_ok() {
            capture(&mut |i| {
                if count != i.index || next.is_some_and(|t| t != i.host) {
                    return Err(invalid("Discontinuous recording interval."));
                }
                next = Some(
                    i.host
                        .checked_add(STEP as u64)
                        .ok_or_else(|| invalid("Host time overflow."))?,
                );
                let mut frame = spare.try_recv().unwrap_or_else(|_| Frame {
                    pixels: Vec::with_capacity(i.nv12.len()),
                    pcm: Box::new([[0.0; 2]; STEP]),
                });
                frame.pixels.clear();
                frame.pixels.extend_from_slice(i.nv12);
                frame.pcm.copy_from_slice(i.pcm);
                send.try_send(Message::Frame(frame))
                    .map_err(|error| match error {
                        mpsc::TrySendError::Full(_) => {
                            io::Error::new(io::ErrorKind::WouldBlock, QueueFull(count))
                        }
                        mpsc::TrySendError::Disconnected(_) => io::Error::other(WorkerStopped),
                    })?;
                count += 1;
                Ok(())
            })
        } else {
            Err(io::Error::other(WorkerStopped))
        };
        let overflow = result
            .as_ref()
            .err()
            .and_then(io::Error::get_ref)
            .and_then(|cause| cause.downcast_ref::<QueueFull>())
            .is_some_and(|full| count != 0 && count == full.0);
        // The picker and capture devices have closed. Only now may we wait
        // for a free slot. Never send the interval rejected by try_send.
        let finish = match &result {
            Ok(Some((_, frames))) => Some(*frames),
            Err(_) if overflow => Some(count),
            _ => None,
        };
        if let Some(frames) = finish {
            let _ = send.send(Message::Finish(frames));
        }
        drop(send);
        let output = worker
            .join()
            .unwrap_or_else(|_| Err(io::Error::other("macOS encoder panicked.")))
            .map_err(|cause| match &result {
                Err(input) if !input.get_ref().is_some_and(|e| e.is::<WorkerStopped>()) => {
                    studio_core::recording::RecordingProgress::worker_failure(input, cause)
                }
                _ => cause,
            })?;
        if overflow && let Err(error) = &result {
            return Err(match output {
                Some(_) => io::Error::new(
                    error.kind(),
                    format!(
                        "{error}\nRecording stopped early. Saved all {count} submitted frames."
                    ),
                ),
                None => invalid("Incomplete recording worker result."),
            });
        }
        match (result?, output) {
            (Some((report, _)), Some(encoded)) => Ok(Some((report, encoded))),
            (None, None) => Ok(None),
            _ => Err(invalid("Incomplete recording worker result.")),
        }
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::atomic::{AtomicBool, Ordering};

    #[derive(Default)]
    struct Sink<'a> {
        finished: Option<&'a AtomicBool>,
        wait: Option<mpsc::Receiver<()>>,
        fail: bool,
    }

    impl Writer for Sink<'_> {
        type Output = u32;
        fn write(&mut self, i: u32, image: &[u8], audio: &[Stereo; STEP]) -> io::Result<()> {
            if let Some(wait) = self.wait.take() {
                wait.recv().unwrap();
            }
            if self.fail {
                return Err(io::Error::other("codec failure"));
            }
            assert_eq!(image, &[i as u8]);
            assert!(audio.iter().all(|s| *s == [i as f32, 0.0]));
            Ok(())
        }
        fn finish(self, count: u32) -> io::Result<u32> {
            self.finished.unwrap().store(true, Ordering::SeqCst);
            Ok(count)
        }
    }

    fn submit(send: &mut dyn FnMut(Interval<'_>) -> io::Result<()>, index: u32) -> io::Result<()> {
        send(Interval {
            index,
            host: 7000 + u64::from(index) * STEP as u64,
            nv12: &[index as u8],
            pcm: &[[index as f32, 0.0]; STEP],
        })
    }

    #[test]
    fn only_successful_teardown_and_matching_nonzero_counts_publish() {
        let published = AtomicBool::new(false);
        for n in [None, Some(0), Some(1), Some(2), Some(3)] {
            let result = run(
                || {
                    Ok(Sink {
                        finished: Some(&published),
                        ..Default::default()
                    })
                },
                |send| {
                    if n != Some(0) {
                        submit(send, 0)?;
                        submit(send, 1)?;
                    }
                    assert!(!published.load(Ordering::SeqCst));
                    if n == Some(3) {
                        return Err(io::Error::other("teardown"));
                    }
                    Ok(n.map(|count| ("report", count)))
                },
            );
            match n {
                None => assert_eq!(result.unwrap(), None),
                Some(2) => assert_eq!(result.unwrap(), Some(("report", 2))),
                _ => assert!(result.is_err()),
            }
            assert_eq!(published.swap(false, Ordering::SeqCst), n == Some(2));
        }
    }

    #[test]
    fn setup_and_write_errors_survive_join() {
        let err = run::<Sink, ()>(
            || Err(io::Error::other("setup")),
            |_| panic!("opened capture"),
        )
        .unwrap_err();
        assert_eq!(err.to_string(), "setup");
        let err = run(
            || {
                Ok(Sink {
                    fail: true,
                    ..Default::default()
                })
            },
            |send| {
                submit(send, 0)?;
                Ok(Some(((), 1)))
            },
        )
        .unwrap_err();
        assert_eq!(err.to_string(), "codec failure");
    }

    #[test]
    fn only_the_live_full_queue_can_publish_after_clean_shutdown() {
        for (cleanup, fail) in [(true, false), (false, false), (true, true), (false, true)] {
            let published = AtomicBool::new(false);
            let (release, wait) = mpsc::channel();
            let mut accepted = 0;
            let err = run::<_, ()>(
                || {
                    Ok(Sink {
                        finished: Some(&published),
                        wait: Some(wait),
                        fail,
                    })
                },
                |send| {
                    let result = (0..QUEUE as u32 + 2).try_for_each(|i| {
                        submit(send, i)?;
                        accepted += 1;
                        Ok(())
                    });
                    // One interval may already be in the worker. Capture
                    // must return an error before the worker is released.
                    release.send(()).unwrap();
                    assert!((QUEUE as u32..=QUEUE as u32 + 1).contains(&accepted));
                    let status = if cleanup {
                        Ok(())
                    } else {
                        Err(io::Error::other("detach"))
                    };
                    studio_platform::after_capture_cleanup(result, [status])?;
                    panic!("capture accepted an unbounded queue")
                },
            )
            .unwrap_err();
            let message = err.to_string();
            assert!(message.contains("macOS encoder queue full."), "{message}");
            assert_eq!(published.load(Ordering::SeqCst), cleanup && !fail);
            assert_eq!(message.contains("Saved all"), cleanup && !fail);
            assert_eq!(message.contains("detach"), !cleanup);
            if fail {
                assert!(message.contains("codec failure"));
            } else if cleanup {
                assert_eq!(err.kind(), io::ErrorKind::WouldBlock);
                assert!(message.contains(&format!("Saved all {accepted} submitted frames.")));
            }
        }
    }

    #[test]
    fn identical_text_and_error_kind_cannot_authorize_publication() {
        let published = AtomicBool::new(false);
        let err = run::<_, ()>(
            || {
                Ok(Sink {
                    finished: Some(&published),
                    ..Default::default()
                })
            },
            |send| {
                submit(send, 0)?;
                Err(io::Error::new(
                    io::ErrorKind::WouldBlock,
                    "macOS encoder queue full.",
                ))
            },
        )
        .unwrap_err();
        assert_eq!(err.to_string(), "macOS encoder queue full.");
        assert!(!published.load(Ordering::SeqCst));
    }

    #[test]
    fn reordered_intervals_abort_the_worker() {
        let result = run(
            || Ok(Sink::default()),
            |send| {
                submit(send, 0)?;
                submit(send, 0)?;
                Ok(Some(((), 2)))
            },
        );
        assert_eq!(result.unwrap_err().kind(), io::ErrorKind::InvalidData);
    }
}
