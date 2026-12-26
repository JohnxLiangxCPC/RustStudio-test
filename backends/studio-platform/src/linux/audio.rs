//! Explicit default playback monitor and microphone on the desktop audio graph.
//! Audio permissions are independent of the ScreenCast portal's video socket.
mod dispatch;
mod empty;
mod failure;
mod pcm;
mod pin;
mod reasons;
pub use dispatch::{
    DispatchHistory, DispatchOverflowTiming, DispatchSample, DispatchTiming, DispatchWatch,
    DualInput, EmptyPolls, FirstBatch, NativePollTiming, PollTiming, WaitOutcome,
};
pub use empty::EmptySpan;
pub use failure::AudioFailure;
pub use pcm::{DispatchOverflow, GraphTime};
pub use pin::MicrophonePin;
pub use reasons::GapReasons;

use pcm::Batch;
use pipewire as pw;
use pw::{
    core::CoreRc,
    properties::properties,
    spa::{
        self,
        buffer::{
            ChunkFlags, DataType,
            meta::{MetaHeader, MetaHeaderFlags},
        },
        param::{
            ParamType,
            audio::{AudioFormat, AudioInfoRaw},
        },
        pod::{Object, Pod, Value, serialize::PodSerializer},
        utils::{Direction, SpaTypes},
    },
    stream::{Stream, StreamFlags, StreamListener, StreamRc, StreamState},
};
use std::{
    cell::{Cell, RefCell},
    io::{self, Cursor},
    rc::Rc,
    sync::Arc,
};
use studio_media::{SAMPLE_RATE, Stereo};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Endpoint {
    System,
    Microphone,
}

pub struct Packet<'a> {
    pub endpoint: Endpoint,
    /// Monotonic process time just after the PipeWire dequeue.
    pub dequeued: std::time::Instant,
    /// Measured immediately after the PipeWire buffer's queue call returned.
    pub requeued: std::time::Instant,
    /// Queue lock acquired, immediately before transferring this batch.
    pub dispatch: std::time::Instant,
    /// Optional scheduling sample for this batch, taken before locking the queue.
    pub scheduler: Option<DispatchSample>,
    /// Additional buffers reported available when sampling the stream clock.
    pub available: u32,
    /// Graph clock from the same snapshot as the adjusted timestamp.
    pub graph: GraphTime,
    pub first_sample: u64,
    pub samples: &'a [Stereo],
    pub discontinuity: bool,
    /// Events since the previous accepted buffer, including this packet.
    pub reasons: GapReasons,
    /// Skipped neutral declarations since the preceding valid packet.
    pub empty_span: EmptySpan,
}

fn stereo() -> AudioInfoRaw {
    let mut info = AudioInfoRaw::new();
    info.set_rate(SAMPLE_RATE);
    info.set_format(AudioFormat::F32LE);
    info.set_channels(2);
    let mut positions = [0; spa::sys::SPA_AUDIO_MAX_CHANNELS as usize];
    positions[0] = spa::sys::SPA_AUDIO_CHANNEL_FL;
    positions[1] = spa::sys::SPA_AUDIO_CHANNEL_FR;
    info.set_position(positions);
    info
}

fn offer() -> io::Result<Vec<u8>> {
    let format = Object {
        type_: SpaTypes::ObjectParamFormat.as_raw(),
        id: ParamType::EnumFormat.as_raw(),
        properties: stereo().into(),
    };
    PodSerializer::serialize(Cursor::new(Vec::new()), &Value::Object(format))
        .map(|(cursor, _)| cursor.into_inner())
        .map_err(|_| io::Error::other("cannot serialize PipeWire audio offer"))
}

fn stamp(stream: &Stream) -> Result<Option<(GraphTime, u64, u32)>, &'static str> {
    let clock = stream.time().map_err(|_| "missing PipeWire audio clock")?;
    if clock.now() == 0 {
        return Ok(None);
    }
    let graph = GraphTime::new(clock.now(), clock.rate(), clock.ticks())
        .ok_or("invalid PipeWire audio clock")?;
    let first = graph
        .first_sample(clock.delay(), clock.queued(), clock.buffered())
        .ok_or("invalid PipeWire audio timestamp")?;
    Ok(Some((graph, first, clock.avail_buffers())))
}

fn capture(stream: &Stream, batch: &mut Batch, tracing: bool) -> Result<(), &'static str> {
    let Some(mut buffer) = stream.dequeue_buffer() else {
        return Ok(());
    };
    let dequeued = std::time::Instant::now();
    let mut discont = false;
    if let Some(header) = buffer.find_meta::<MetaHeader>() {
        let flags = header.flags();
        discont = flags.contains(MetaHeaderFlags::DISCONT);
        if batch.gap.skip_header(flags) {
            batch.gap.skipped(discont);
            return Ok(());
        }
    }
    let [plane] = buffer.datas_mut() else {
        return Err("expected interleaved stereo PCM");
    };
    if plane.as_raw().chunk.is_null() {
        return Err("missing PipeWire audio chunk");
    }
    let chunk = plane.chunk();
    if batch.gap.skip_chunk(chunk.size(), chunk.flags()) {
        // Failure to sample a skipped buffer must never stop real capture.
        batch.empty_span.observe(plane, tracing, || {
            stamp(stream).ok().flatten().map(|(_, first, _)| first)
        });
        batch.gap.skipped(discont);
        return Ok(());
    }
    if !matches!(plane.type_(), DataType::MemFd | DataType::MemPtr)
        || !matches!(chunk.stride(), 0 | 8)
        || plane.as_raw().maxsize as usize > isize::MAX as usize
    {
        return Err("invalid PipeWire stereo mapping");
    }
    let start = chunk.offset() as usize;
    let end = start
        .checked_add(chunk.size() as usize)
        .ok_or("audio chunk overflow")?;
    let bytes = plane
        .data()
        .and_then(|data| data.get(start..end))
        .ok_or("truncated PipeWire audio")?;
    let Some((graph, first, available)) = stamp(stream)? else {
        batch.gap.untimed(discont);
        return Ok(());
    };
    if discont {
        batch.gap.insert(GapReasons::HEADER);
    }
    let copied = batch.copy_samples(bytes)?;
    // Release the native buffer before validating owned samples.
    drop(buffer);
    copied.commit(first, dequeued, std::time::Instant::now(), available, graph)
}

#[derive(Clone, Copy)]
enum StreamIssue {
    Disconnected,
    Invalid(&'static str),
}

struct State {
    batch: RefCell<Batch>,
    error: Cell<Option<StreamIssue>>,
    negotiated: Cell<bool>,
    tracing: Cell<bool>,
    first_process: Cell<Option<std::time::Instant>>,
}

struct Input {
    // Listener must drop before its stream.
    _listener: StreamListener<Rc<State>>,
    stream: StreamRc,
    endpoint: Endpoint,
    state: Rc<State>,
}

impl Input {
    fn open(
        core: &CoreRc,
        endpoint: Endpoint,
        format: &Pod,
        watch: Option<&pin::Watch>,
    ) -> io::Result<Self> {
        let name = match endpoint {
            Endpoint::System => "ruststudio-system",
            Endpoint::Microphone => "ruststudio-mic",
        };
        let mut props = properties! {
            *pw::keys::MEDIA_TYPE => "Audio",
            *pw::keys::MEDIA_CATEGORY => "Capture",
            *pw::keys::MEDIA_ROLE => "Production",
            *pw::keys::NODE_NAME => name,
            *pw::keys::NODE_LATENCY => "960/48000",
            "node.dont-fallback" => "true",
        };
        if endpoint == Endpoint::System {
            props.insert(*pw::keys::STREAM_CAPTURE_SINK, "true");
        } else if let Some(watch) = watch {
            props.insert("node.dont-move", "true");
            if let Some(serial) = watch.target {
                props.insert("target.object", serial.to_string());
            }
        }
        let stream = StreamRc::new(core.clone(), name, props).map_err(io::Error::other)?;
        let state = Rc::new(State {
            batch: RefCell::new(Batch::new()),
            error: Cell::new(None),
            negotiated: Cell::new(false),
            tracing: Cell::new(false),
            first_process: Cell::new(None),
        });
        let listener = stream
            .add_local_listener_with_user_data(state.clone())
            .state_changed(|_, state, old, new| {
                if matches!((old, &new), (StreamState::Streaming, StreamState::Paused)) {
                    // A new segment may resume on the same stream. Never
                    // interpolate the first packet against pre-pause samples.
                    state.batch.borrow_mut().gap.insert(GapReasons::PAUSE);
                }
                if matches!(new, StreamState::Error(_) | StreamState::Unconnected) {
                    state.error.set(Some(StreamIssue::Disconnected));
                }
            })
            .param_changed(|_, state, id, param| {
                if id != ParamType::Format.as_raw() {
                    return;
                }
                let Some(param) = param else {
                    state.negotiated.set(false);
                    return;
                };
                let mut actual = AudioInfoRaw::new();
                if actual.parse(param).is_err() || actual != stereo() {
                    state.error.set(Some(StreamIssue::Invalid(
                        "expected 48 kHz float32 stereo FL/FR",
                    )));
                    return;
                }
                state.negotiated.set(true);
            })
            .process(|stream, state| {
                // Include empty callbacks. Do not infer a dequeue from entry.
                if state.tracing.get() && state.first_process.get().is_none() {
                    state.first_process.set(Some(std::time::Instant::now()));
                }
                if state.error.get().is_some() || !state.negotiated.get() {
                    return;
                }
                if let Err(message) =
                    capture(stream, &mut state.batch.borrow_mut(), state.tracing.get())
                {
                    state.error.set(Some(StreamIssue::Invalid(message)));
                }
            })
            .register()
            .map_err(io::Error::other)?;
        // All callbacks run on this worker's loop, never the RT data thread.
        stream
            .connect(
                Direction::Input,
                None,
                StreamFlags::AUTOCONNECT | StreamFlags::MAP_BUFFERS | StreamFlags::DONT_RECONNECT,
                &mut [format],
            )
            .map_err(io::Error::other)?;
        Ok(Self {
            _listener: listener,
            stream,
            endpoint,
            state,
        })
    }
}

/// Own on one worker thread. Dropping the pair releases both streams.
struct Streams {
    inputs: [Input; 2],
    watch: Option<pin::Watch>,
    _listener: pw::core::Listener,
    _core: CoreRc,
    main: pw::main_loop::MainLoopRc,
    failed: Rc<failure::CoreFailure>,
}

impl Streams {
    /// Call only after the user requests both endpoints.
    fn open(pin: Option<Arc<MicrophonePin>>) -> io::Result<Self> {
        let main = pw::main_loop::MainLoopRc::new(None).map_err(io::Error::other)?;
        let context = pw::context::ContextRc::new(&main, None).map_err(io::Error::other)?;
        let core = context
            .connect_rc(None)
            .map_err(failure::connection_error)?;
        let failed = Rc::new(failure::CoreFailure::default());
        let on_error = failed.clone();
        let listener = core
            .add_listener_local()
            .error(move |_, _, result, _| on_error.observe(result))
            .register();
        let watch = pin
            .map(|pin| pin::Watch::new(&core, &main, &failed, pin))
            .transpose()?;
        let bytes = offer()?;
        let format =
            Pod::from_bytes(&bytes).ok_or_else(|| io::Error::other("invalid audio offer"))?;
        let inputs = [
            Input::open(&core, Endpoint::System, format, None)?,
            Input::open(&core, Endpoint::Microphone, format, watch.as_ref())?,
        ];
        Ok(Self {
            inputs,
            watch,
            _listener: listener,
            _core: core,
            main,
            failed,
        })
    }

    fn poll(&mut self, tracing: bool) -> io::Result<bool> {
        if tracing {
            for input in &self.inputs {
                input.state.first_process.set(None);
                input.state.tracing.set(true);
            }
        }
        iterate(&self.main, &self.failed)?;
        for input in &self.inputs {
            if let Some(issue) = input.state.error.get() {
                return Err(match issue {
                    StreamIssue::Disconnected => {
                        io::Error::other(AudioFailure::Stream(input.endpoint))
                    }
                    StreamIssue::Invalid(message) => {
                        io::Error::other(format!("{:?}: {message}", input.endpoint))
                    }
                });
            }
        }
        if let Some(watch) = &self.watch {
            let mic = &self.inputs[1];
            let mut batch = mic.state.batch.borrow_mut();
            if !batch.is_empty() && !watch.verify(mic.stream.node_id())? {
                batch.clear();
                batch.gap.insert(GapReasons::ROUTE);
            }
        }
        Ok(self
            .inputs
            .iter()
            .any(|i| !i.state.batch.borrow().is_empty()))
    }
}

fn iterate(main: &pw::main_loop::MainLoopRc, failed: &failure::CoreFailure) -> io::Result<()> {
    let code = main.loop_().iterate(pw::loop_::Timeout::Finite(
        std::time::Duration::from_millis(10),
    ));
    failed.check(code)
}
