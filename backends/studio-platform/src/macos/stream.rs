//! Timed ScreenCaptureKit diagnostic. The main thread owns the
//! stream and delegate. Mixing runs on the driver after swapping bounded PCM batches.
use super::{
    InputAlignment, MicrophonePin, MicrophoneReport, Source,
    audio::{AudioReport, Packet},
    handoff::{Batch, Consumer, InputKind, Playback, host_position},
    input_queue, picker,
    pixels::{ConversionReport, Converter, Frame},
    probe::Request,
    sample::stamp,
    session::{CaptureAction, Observation, Session, Tracks},
    timeline::{Report, Sample, SampleTime},
};
use block2::RcBlock;
use dispatch2::{DispatchQueue, DispatchRetained, MainThreadBound, run_on_main};
use objc2::rc::autoreleasepool;
use objc2::{
    AnyThread, DefinedClass, define_class, msg_send, rc::Retained, runtime::ProtocolObject,
};
use objc2_core_media::{CMClock, CMSampleBuffer, CMSyncConvertTime, CMTime, CMTimeFlags};
use objc2_core_video::kCVPixelFormatType_32BGRA;
use objc2_foundation::{NSError, NSObject, NSObjectProtocol};
use objc2_screen_capture_kit::{
    SCStream, SCStreamConfiguration, SCStreamDelegate, SCStreamOutput, SCStreamOutputType,
};
use std::{
    io,
    sync::{Arc, Mutex, mpsc::sync_channel},
    time::{Duration, Instant},
};

struct State {
    scratch: Option<Mutex<Playback>>,
    system_audio: bool,
    source: Source,
    session: Arc<Mutex<Session>>,
}

fn failure(stage: &str, error: &NSError) -> io::Error {
    io::Error::other(format!(
        "ScreenCaptureKit {stage} (code {}). Check the selected source and screen access before retrying.",
        error.code()
    ))
}

define_class!(
    // SAFETY: NSObject permits subclassing. State contains no borrowed data
    // or AppKit objects and can be accessed from arbitrary callback threads.
    #[unsafe(super = NSObject)]
    #[ivars = State]
    struct RustStudioScreenOutput;

    unsafe impl NSObjectProtocol for RustStudioScreenOutput {}

    // SAFETY: Both selectors use the protocol signatures. This output is
    // registered on one serial queue for all requested tracks.
    unsafe impl SCStreamOutput for RustStudioScreenOutput {
        #[unsafe(method(stream:didOutputSampleBuffer:ofType:))]
        fn sample(&self, _stream: &SCStream, buffer: &CMSampleBuffer, kind: SCStreamOutputType) {
            let state = self.ivars();
            if kind == SCStreamOutputType::Audio && state.system_audio {
                // Only this serial output accesses the preallocated scratch.
                let mut scratch = state
                    .scratch
                    .as_ref()
                    .map(|slot| slot.lock().unwrap_or_else(|e| e.into_inner()));
                if let Some(pcm) = scratch.as_deref_mut() {
                    pcm.clear();
                }
                // SAFETY: ScreenCaptureKit lends an immutable audio sample
                // for this callback. No native buffers escape.
                let packet = unsafe { Packet::from_audio_buffer(buffer, scratch.as_deref_mut()) };
                if let Ok(mut session) = state.session.lock() {
                    let pcm = scratch.as_deref().map_or(&[][..], Playback::samples);
                    session.audio(Instant::now(), packet, pcm);
                }
                return;
            }
            if kind != SCStreamOutputType::Screen {
                return;
            }
            // SAFETY: Buffer and attachments are borrowed only for this callback.
            let result = unsafe { Sample::from_screen_buffer(buffer, state.source) };
            if let Ok(mut session) = state.session.lock() {
                session.screen(Instant::now(), result, |dst| {
                    // SAFETY: The same immutable callback sample passed all
                    // complete-frame checks above. No native address escapes.
                    unsafe { super::sample::copy_screen(buffer, dst) }
                });
            }
        }
    }

    unsafe impl SCStreamDelegate for RustStudioScreenOutput {
        #[unsafe(method(stream:didStopWithError:))]
        fn stopped(&self, _stream: &SCStream, error: &NSError) {
            let error = failure("stream interrupted", error);
            if let Ok(mut session) = self.ivars().session.lock() {
                session.fail(error);
            }
        }
    }
);

impl RustStudioScreenOutput {
    fn new(
        source: Source,
        system_audio: bool,
        mix: bool,
        session: Arc<Mutex<Session>>,
    ) -> Retained<Self> {
        let output = Self::alloc().set_ivars(State {
            scratch: mix.then(|| Mutex::new(Playback::new())),
            source,
            system_audio,
            session,
        });
        // SAFETY: NSObject initializer with Rust ivars installed.
        unsafe { msg_send![super(output), init] }
    }
}

/// Select a display or window. Observe complete frames from the first image
/// for the requested number of seconds without storing or mapping pixels.
pub fn probe_stream(seconds: u32, cursor: bool) -> io::Result<Option<(Source, Report)>> {
    run(
        seconds,
        cursor,
        Tracks::Screen,
        None,
        None,
        PROBE,
        |source, _, report| Ok((source, report.video)),
    )
}

/// Explicit screen-only CPU conversion. The driver borrows NV12 bytes for
/// one call and passes the original stream PTS, without holding callback state.
pub fn probe_nv12(
    seconds: u32,
    cursor: bool,
    profile: studio_media::codec::RecordingProfile,
    mut consume: impl FnMut(SampleTime, &[u8]) -> io::Result<()>,
) -> io::Result<Option<(Source, Report, ConversionReport)>> {
    let mut video = |time, _: Instant, bytes: &[u8]| consume(time, bytes);
    let mut converter = Converter::new(profile, &mut video);
    let selection = run(
        seconds,
        cursor,
        Tracks::Screen,
        None,
        Some(&mut converter),
        PROBE,
        |source, _, report| Ok((source, report.video)),
    )?;
    selection
        .map(|(source, report)| Ok((source, report, converter.finish(report.complete)?)))
        .transpose()
}

/// Explicitly include system playback. The two tracks share a selection and
/// a stream. Microphone capture remains disabled.
pub fn probe_system_audio(
    seconds: u32,
    cursor: bool,
) -> io::Result<Option<(Source, Report, AudioReport)>> {
    run(
        seconds,
        cursor,
        Tracks::Playback,
        None,
        None,
        PROBE,
        |source, _, report| {
            let audio = report
                .audio
                .ok_or_else(|| io::Error::other("Missing system audio measurements."))?;
            Ok((source, report.video, audio))
        },
    )
}

#[derive(Debug)]
pub struct DualReport {
    pub source: Source,
    pub video: Report,
    pub playback: AudioReport,
    pub microphone: MicrophoneReport,
    pub alignment: InputAlignment,
}

/// Measure both inputs after selection. Never prompt for microphone permission.
pub fn probe_dual_audio(seconds: u32, cursor: bool) -> io::Result<Option<DualReport>> {
    dual(seconds, cursor, None, None, PROBE)
}

/// Deliver normalized 48 kHz samples outside native callbacks, after selection.
/// The first sample index uses the shared host clock. Stop on consumer failure.
pub fn probe_dual_audio_with_pcm(
    seconds: u32,
    cursor: bool,
    mut consume: impl FnMut(InputKind, u64, &[studio_media::Stereo]) -> io::Result<()>,
) -> io::Result<Option<DualReport>> {
    dual(seconds, cursor, Some(&mut consume), None, PROBE)
}

/// The same 48 kHz host time base as the incoming media packets.
pub fn host_position_now() -> io::Result<u64> {
    // SAFETY: Core Media provides the live system host clock. Reject
    // non-numeric timestamps before rescaling to the audio clock.
    host_position(stamp(unsafe { CMClock::host_time_clock().time() })?)
}

/// Both payloads borrow driver storage only for the consumer call.
/// Positions are absolute 48 kHz host ticks.
pub enum HostSample<'a> {
    /// The local receipt precedes the pixel copy and is independent of host ticks.
    Video(u64, Instant, &'a [u8]),
    Audio(InputKind, u64, &'a [studio_media::Stereo]),
}

/// One picker and one SCStream deliver screen and playback, with the
/// default microphone on the same host timeline. No native buffers escape.
pub fn probe_host_av(
    seconds: u32,
    cursor: bool,
    profile: studio_media::codec::RecordingProfile,
    consume: impl FnMut(HostSample<'_>) -> io::Result<()>,
) -> io::Result<Option<(DualReport, ConversionReport)>> {
    capture_host_av(
        seconds,
        cursor,
        profile,
        || CaptureAction::Continue,
        consume,
    )
}

/// Poll the control outside callback locks, before selection, after selection
/// and before each driver batch. Cancellation still requires clean teardown.
/// An initial Preview action requires a worker and a running AppKit event
/// loop on the main thread. Immediate CLI capture runs on the main thread.
pub fn capture_host_av(
    seconds: u32,
    cursor: bool,
    profile: studio_media::codec::RecordingProfile,
    action: impl Fn() -> CaptureAction,
    consume: impl FnMut(HostSample<'_>) -> io::Result<()>,
) -> io::Result<Option<(DualReport, ConversionReport)>> {
    capture_host_av_with_microphone(seconds, cursor, profile, None, action, consume)
}

/// As in capture_host_av, with optional source identity shared across grants.
/// The pin is first consulted after the user confirms a screen selection.
pub fn capture_host_av_with_microphone(
    seconds: u32,
    cursor: bool,
    profile: studio_media::codec::RecordingProfile,
    microphone: Option<&MicrophonePin>,
    action: impl Fn() -> CaptureAction,
    consume: impl FnMut(HostSample<'_>) -> io::Result<()>,
) -> io::Result<Option<(DualReport, ConversionReport)>> {
    // Both adapters run serially on the driver, never on a device queue.
    let sink = std::cell::RefCell::new(consume);
    let mut video = |time: SampleTime, received: Instant, bytes: &[u8]| {
        sink.borrow_mut()(HostSample::Video(host_position(time)?, received, bytes))
    };
    let mut audio = |kind, first, pcm: &[studio_media::Stereo]| {
        sink.borrow_mut()(HostSample::Audio(kind, first, pcm))
    };
    let mut converter = Converter::new(profile, &mut video);
    let selection = dual(
        seconds,
        cursor,
        Some(&mut audio),
        Some(&mut converter),
        Driver {
            action: &action,
            microphone,
        },
    )?;
    selection
        .map(|capture| {
            let stats = converter.finish(capture.video.complete)?;
            Ok((capture, stats))
        })
        .transpose()
}

fn dual(
    seconds: u32,
    cursor: bool,
    consume: Option<&mut Consumer<'_>>,
    converter: Option<&mut Converter<'_>>,
    driver: Driver<'_>,
) -> io::Result<Option<DualReport>> {
    run(
        seconds,
        cursor,
        Tracks::Dual,
        consume,
        converter,
        driver,
        |source, clock, report| {
            let playback = report
                .audio
                .ok_or_else(|| io::Error::other("Missing system playback."))?;
            let mic = report
                .microphone
                .ok_or_else(|| io::Error::other("Missing microphone."))?;
            let clock = clock.ok_or_else(|| {
                io::Error::other("ScreenCaptureKit did not provide a synchronization clock.")
            })?;
            let host = |time| stream_to_host(clock, time);
            let alignment = InputAlignment::from_host_times(
                host(report.video.first)?,
                (host(playback.first)?, host(playback.last)?),
                mic.host,
            )?;
            Ok(DualReport {
                source,
                video: report.video,
                playback,
                microphone: mic.report,
                alignment,
            })
        },
    )
}

fn stream_to_host(clock: &CMClock, time: SampleTime) -> io::Result<SampleTime> {
    let pts = CMTime {
        value: time.pts.ticks,
        timescale: i32::try_from(time.pts.ticks_per_second.get())
            .map_err(|_| io::Error::other("Invalid stream timescale."))?,
        flags: CMTimeFlags::Valid,
        epoch: time.epoch,
    };
    // SAFETY: Both clocks are live. Reject non-numeric conversion results.
    stamp(unsafe { CMSyncConvertTime(pts, clock, &CMClock::host_time_clock()) })
}

fn microphone_host(ticks: Option<u64>) -> io::Result<SampleTime> {
    let ticks = ticks.ok_or_else(|| {
        io::Error::new(
            io::ErrorKind::InvalidData,
            "Core Audio did not supply a valid microphone host time.",
        )
    })?;
    // SAFETY: mHostTime uses mach_absolute_time units, not nanoseconds.
    stamp(unsafe { CMClock::make_host_time_from_system_units(ticks) })
}

struct Driver<'a> {
    action: &'a dyn Fn() -> CaptureAction,
    microphone: Option<&'a MicrophonePin>,
}

const PROBE: Driver<'static> = Driver {
    action: &|| CaptureAction::Continue,
    microphone: None,
};

fn run<T>(
    seconds: u32,
    cursor: bool,
    tracks: Tracks,
    consume: Option<&mut Consumer<'_>>,
    converter: Option<&mut Converter<'_>>,
    driver: Driver<'_>,
    finish: impl FnOnce(Source, Option<&CMClock>, Observation) -> io::Result<T>,
) -> io::Result<Option<T>> {
    if !(1..=28_800).contains(&seconds) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "Expected 1 to 28800 seconds.",
        ));
    }
    let initial = (driver.action)();
    if initial == CaptureAction::Cancel {
        return Ok(None);
    }
    if tracks == Tracks::Dual {
        super::check_microphone_access(false)?;
    }
    let Some(selection) = picker::choose(Request::Describe, initial == CaptureAction::Preview)?
    else {
        return Ok(None);
    };
    if (driver.action)() == CaptureAction::Cancel {
        return Ok(None);
    }
    let source = selection.source;
    source.check_image_size()?;
    let duration = Duration::from_secs(u64::from(seconds));
    autoreleasepool(|_| {
        capture(
            &selection,
            source,
            Options {
                duration,
                cursor,
                tracks,
                driver,
            },
            consume,
            converter,
            finish,
        )
    })
}

struct Options<'a> {
    driver: Driver<'a>,
    duration: Duration,
    cursor: bool,
    tracks: Tracks,
}

// Only the thread-safe Core Media clock and owned sample data reach the
// worker. The stream, callback object and queue live together on AppKit.
struct RegisteredStream {
    stream: Retained<SCStream>,
    output: Retained<RustStudioScreenOutput>,
    _queue: DispatchRetained<DispatchQueue>,
}

fn capture<T>(
    selection: &picker::Selection,
    source: Source,
    Options {
        duration,
        cursor,
        tracks,
        driver: Driver { action, microphone },
    }: Options<'_>,
    mut consume: Option<&mut Consumer<'_>>,
    mut converter: Option<&mut Converter<'_>>,
    finish: impl FnOnce(Source, Option<&CMClock>, Observation) -> io::Result<T>,
) -> io::Result<Option<T>> {
    let system_audio = tracks != Tracks::Screen;
    let mix = consume.is_some();
    let pixels = converter.as_ref().map(|_| Frame::new(source)).transpose()?;
    let mut state = Session::new(Instant::now(), duration, tracks)
        .with_preview(action() == CaptureAction::Preview);
    state.pixels = pixels;
    state.pending = mix.then(Batch::new);
    let mut ready = mix.then(Batch::new);
    let session = Arc::new(Mutex::new(state));
    let state = session.clone();
    let registered = run_on_main(move |main| -> io::Result<_> {
        let filter = selection.filter(main)?;
        let output = RustStudioScreenOutput::new(source, system_audio, mix, state);
        let queue = DispatchQueue::new("RustStudio.screen", None);
        let sink = ProtocolObject::from_ref(&*output);
        let kind = SCStreamOutputType::Screen;
        // SAFETY: Main thread on macOS 14+, with the original approved filter.
        // Keep the serial queue and both protocol references alive until detached.
        let stream = unsafe {
            let config = SCStreamConfiguration::new();
            config.setWidth(source.width as usize);
            config.setHeight(source.height as usize);
            config.setPixelFormat(kCVPixelFormatType_32BGRA);
            config.setMinimumFrameInterval(CMTime {
                value: 1,
                timescale: 30,
                flags: CMTimeFlags::Valid,
                epoch: 0,
            });
            config.setQueueDepth(3);
            config.setShowsCursor(cursor);
            config.setCapturesAudio(system_audio);
            if system_audio {
                config.setSampleRate(studio_media::SAMPLE_RATE as _);
                config.setChannelCount(2);
                config.setExcludesCurrentProcessAudio(true);
            }
            let stream = SCStream::initWithFilter_configuration_delegate(
                SCStream::alloc(),
                filter,
                &config,
                Some(ProtocolObject::from_ref(&*output)),
            );
            if tracks == Tracks::Dual
                && !stream.respondsToSelector(objc2::sel!(synchronizationClock))
            {
                return Err(io::Error::new(
                    io::ErrorKind::Unsupported,
                    "Stream clock conversion is unavailable on this Mac.",
                ));
            }
            stream
                .addStreamOutput_type_sampleHandlerQueue_error(sink, kind, Some(&queue))
                .map_err(|error| failure("could not register screen output", &error))?;
            if system_audio
                && let Err(error) = stream.addStreamOutput_type_sampleHandlerQueue_error(
                    sink,
                    SCStreamOutputType::Audio,
                    Some(&queue),
                )
            {
                let _ = stream.removeStreamOutput_type_error(sink, kind);
                return Err(failure("could not register system audio output", &error));
            }
            stream
        };

        Ok(MainThreadBound::new(
            RegisteredStream {
                stream,
                output,
                _queue: queue,
            },
            main,
        ))
    })?;
    let mut clock = None;
    let mut submitted = false;
    let observe = || {
        let started = session.clone();
        registered.get_on_main(move |native| {
            let start = RcBlock::new(move |error: *mut NSError| {
                // SAFETY: The system lends the nullable error to this completion only.
                let result = unsafe { error.as_ref() }
                    .map_or(Ok(()), |e| Err(failure("could not start", e)));
                if let Ok(mut state) = started.lock() {
                    state.start(Instant::now(), result);
                }
            });
            // SAFETY: The registered stream copies the block for asynchronous delivery.
            unsafe {
                native
                    .stream
                    .startCaptureWithCompletionHandler(Some(&start))
            };
        });
        submitted = true;
        loop {
            let request = action();
            let (report, frame) = {
                let mut state = session
                    .lock()
                    .map_err(|_| io::Error::other("Screen callback state failed."))?;
                let report = match state.poll(Instant::now(), request)? {
                    std::ops::ControlFlow::Continue(()) => None,
                    std::ops::ControlFlow::Break(None) => return Ok(None),
                    std::ops::ControlFlow::Break(Some(report)) => Some(report),
                };
                std::mem::swap(&mut ready, &mut state.pending);
                (report, Frame::take(&mut state.pixels))
            };
            // Fetch the thread-safe clock once it is available. Never
            // synchronously dispatch while holding a callback-state lock.
            if tracks == Tracks::Dual
                && clock.is_none()
                && (frame.is_some()
                    || report.is_some()
                    || ready.as_ref().is_some_and(|b| !b.is_empty()))
            {
                clock = registered.get_on_main(|native| {
                    // SAFETY: Dual streams checked the selector at setup.
                    unsafe { native.stream.synchronizationClock() }
                });
            }
            // A missing slot tells the callback to skip copying until the
            // consumer returns. Deliver the last pending image before finish.
            if let (Some(mut frame), Some(driver)) = (frame, converter.as_deref_mut()) {
                if tracks == Tracks::Dual {
                    let clock = clock
                        .as_deref()
                        .ok_or_else(|| io::Error::other("No screen synchronization clock."))?;
                    frame.map_time(|time| stream_to_host(clock, time))?;
                }
                driver.deliver(&mut frame)?;
                if report.is_none() {
                    session
                        .lock()
                        .map_err(|_| io::Error::other("Screen callback state failed."))?
                        .pixels = Some(frame);
                }
            }
            // Release the callback state before clock conversion and mixing.
            // Always flush the last accepted batch before publishing a report.
            if let (Some(batch), Some(sink)) = (&mut ready, consume.as_deref_mut())
                && !batch.is_empty()
            {
                batch.drain(
                    |time| {
                        let source = clock
                            .as_deref()
                            .ok_or_else(|| io::Error::other("No playback clock for mixing."))?;
                        stream_to_host(source, time)
                    },
                    sink,
                )?;
            }
            if let Some(report) = report {
                return finish(source, clock.as_deref(), report).map(Some);
            }
            picker::wait();
        }
    };
    let result = if tracks == Tracks::Dual {
        let input = session.clone();
        input_queue::with_input(
            microphone,
            move |reading, ticks, pcm| {
                let sample = reading.and_then(|value| Ok((value, microphone_host(ticks)?)));
                if let Ok(mut state) = input.lock() {
                    state.microphone(Instant::now(), sample, pcm);
                }
            },
            observe,
        )
    } else {
        observe()
    };

    // If microphone setup failed before start, only the outputs need detaching.
    let stopped = if submitted { stop(&registered) } else { Ok(()) };
    let (detached_audio, detached) = registered.get_on_main(|native| {
        let stream = &native.stream;
        let sink = ProtocolObject::from_ref(&*native.output);
        let kind = SCStreamOutputType::Screen;
        let detached_audio = if system_audio {
            // SAFETY: Audio registration succeeded above on this stream and sink.
            unsafe { stream.removeStreamOutput_type_error(sink, SCStreamOutputType::Audio) }
                .map_err(|error| failure("could not detach system audio output", &error))
        } else {
            Ok(())
        };
        // SAFETY: Remove the original protocol object and the same track type.
        let detached = unsafe { stream.removeStreamOutput_type_error(sink, kind) }
            .map_err(|error| failure("could not detach screen output", &error));
        (detached_audio, detached)
    });
    crate::after_capture_cleanup(result, [stopped, detached_audio, detached])
}

fn stop(stream: &MainThreadBound<RegisteredStream>) -> io::Result<()> {
    let (tx, rx) = sync_channel(1);
    stream.get_on_main(move |native| {
        let complete = RcBlock::new(move |error: *mut NSError| {
            // SAFETY: Only borrow the error during this completion.
            let result =
                unsafe { error.as_ref() }.map_or(Ok(()), |e| Err(failure("could not stop", e)));
            let _ = tx.try_send((Instant::now(), result));
        });
        // SAFETY: The block owns its sender even if shutdown outlasts the timeout.
        unsafe {
            native
                .stream
                .stopCaptureWithCompletionHandler(Some(&complete))
        };
    });
    let deadline = Instant::now() + Duration::from_secs(5);
    loop {
        if let Ok((received, result)) = rx.try_recv()
            && received < deadline
        {
            return result;
        }
        if Instant::now() >= deadline {
            return Err(io::Error::new(
                io::ErrorKind::TimedOut,
                "Screen capture did not confirm shutdown within five seconds.",
            ));
        }
        picker::wait();
    }
}

#[test]
fn screen_output_registers_both_native_callbacks_without_a_live_stream() {
    use super::SourceKind;
    use objc2::sel;
    let source = Source::from_points(SourceKind::Window, 400.0, 300.0, 2.0).unwrap();
    let session = Session::new(Instant::now(), Duration::from_secs(1), Tracks::Playback);
    let output = RustStudioScreenOutput::new(source, true, false, Arc::new(Mutex::new(session)));
    assert!(output.respondsToSelector(sel!(stream:didOutputSampleBuffer:ofType:)));
    assert!(output.respondsToSelector(sel!(stream:didStopWithError:)));
}

#[test]
fn host_conversion_requires_valid_ticks_and_round_trips_the_host_clock() {
    assert!(microphone_host(None).is_err());
    // SAFETY: This is the immutable system time source. No device is opened.
    let clock = unsafe { CMClock::host_time_clock() };
    let time = microphone_host(Some(24_000_000)).unwrap();
    let mapped = stream_to_host(&clock, time).unwrap();
    assert_eq!(time.difference(mapped).unwrap().0, 0);
}
