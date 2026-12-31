//! Explicit default playback monitor and microphone on the desktop audio graph.
//! Audio permissions are independent of the ScreenCast portal's video socket.
// This public snapshot only includes the shipping PipeWire backend.
// Keep external module declarations limited to sources present in this tree.
mod dispatch;
mod event_wait;
pub use event_wait::NativePollPhases;
mod empty;
mod failure;
mod pcm;
mod pin;
mod reasons;
mod slice;
pub use dispatch::{
    BetweenPolls, DispatchHistory, DispatchKey, DispatchOverflowTiming, DispatchSample,
    DispatchTiming, DispatchWatch, DualInput, EarlierPolls, EmptyOutcomes, EmptyPolls, FirstBatch,
    IntermediatePoll, NativePollTiming, PollActivity, PollTiming, PublicationTiming,
    QueueRejection, RefreshResult, RefreshSkip, WaitOutcome,
};
pub use empty::EmptySpan;
pub use failure::AudioFailure;
pub use pcm::{BatchTransfer, DispatchOverflow, GraphTime, PendingPacket, QueueAnchor};
pub use pin::MicrophonePin;
pub use reasons::{CallbackSkips, GapReasons};
#[cfg(feature = "linux-pipewire-verify")]
pub use storage::StorageIds;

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

/// Per-stream request at 48 kHz. The graph may deliver a different period.
/// Keep even the largest requested packet below the mixer's 50 ms lookahead.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum AudioLatency {
    #[default]
    Frames960 = 960,
    Frames1024 = 1024,
    Frames2048 = 2048,
}

#[derive(Clone, Copy, Default)]
struct InputRequest {
    latency: AudioLatency,
    lock_quantum: bool,
    short_slice: bool,
    #[cfg(feature = "linux-pipewire-verify")]
    buffers: Option<u8>,
    #[cfg(feature = "linux-pipewire-verify")]
    planar: bool,
    #[cfg(feature = "linux-pipewire-verify")]
    bracket: bool,
}

impl AudioLatency {
    fn node_latency(self) -> String {
        format!("{}/{SAMPLE_RATE}", self as u32)
    }
}

#[test]
fn latency_is_a_capture_request_in_audio_frames() {
    assert_eq!(AudioLatency::default().node_latency(), "960/48000");
    assert_eq!(AudioLatency::Frames1024.node_latency(), "1024/48000");
    assert_eq!(AudioLatency::Frames2048.node_latency(), "2048/48000");
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Endpoint {
    System,
    Microphone,
}

/// Presence on the dequeued PCM buffer, independent of port capabilities
/// and discontinuity flags. A timestamp of zero is valid in SPA.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum BufferHeader {
    #[default]
    Missing,
    Untimed,
    Timed,
}

impl BufferHeader {
    fn from_pts(pts: Option<i64>) -> Self {
        match pts {
            None => Self::Missing,
            Some(spa::sys::SPA_TIME_INVALID) => Self::Untimed,
            Some(_) => Self::Timed,
        }
    }
}

#[test]
fn header_timestamp_zero_is_distinct_from_missing_or_invalid() {
    assert_eq!(BufferHeader::from_pts(None), BufferHeader::Missing);
    assert_eq!(
        BufferHeader::from_pts(Some(spa::sys::SPA_TIME_INVALID)),
        BufferHeader::Untimed
    );
    for pts in [-1, 0, 1] {
        assert_eq!(BufferHeader::from_pts(Some(pts)), BufferHeader::Timed);
    }
}

/// Values from the same pw_time read used to position the first sample.
/// The queued size is the sum of pw_buffer.size in stream-specific units.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct QueueDepth {
    pub queued_buffers: u32,
    pub queued_size: u64,
    pub buffered_frames: u64,
}

#[derive(Clone, Copy, Default)]
struct Stamp {
    graph: GraphTime,
    first: u64,
    available: u32,
    queue: QueueDepth,
}

/// One-based per-input counters in verification builds. A dequeued buffer
/// may be skipped before validation. Resetting a preview can discard valid
/// input before publication without resetting the native stream.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct PacketOrder {
    pub dequeued: u64,
    pub accepted: u64,
    pub published: u64,
    #[cfg(feature = "linux-pipewire-verify")]
    pub storage: Option<StorageIds>,
    /// Optional independent observation just before taking this native lease.
    #[cfg(feature = "linux-pipewire-verify")]
    pub before_dequeue: Option<GraphTime>,
    /// Captured only for private verification with worker tracing enabled.
    #[cfg(feature = "linux-pipewire-verify")]
    pub hold_cpu: Option<HoldCpu>,
}

pub struct Packet<'a> {
    pub header: BufferHeader,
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
    pub queue: QueueDepth,
    /// Graph clock from the same snapshot as the adjusted timestamp.
    pub graph: GraphTime,
    pub first_sample: u64,
    pub samples: &'a [Stereo],
    /// Independent byte-for-byte comparison with the mapped chunk before release.
    /// None in ordinary builds without linux-pipewire-verify.
    pub matches_native: Option<bool>,
    /// Present only in linux-pipewire-verify builds. Independent of all clocks.
    pub order: Option<&'a PacketOrder>,
    pub discontinuity: bool,
    /// Events since the previous accepted buffer, including this packet.
    pub reasons: GapReasons,
    /// Skipped neutral declarations since the preceding valid packet.
    pub empty_span: EmptySpan,
}

impl InputRequest {
    fn stereo(self) -> AudioInfoRaw {
        let mut info = AudioInfoRaw::new();
        info.set_rate(SAMPLE_RATE);
        info.set_format(AudioFormat::F32LE);
        #[cfg(feature = "linux-pipewire-verify")]
        if self.planar {
            info.set_format(AudioFormat::F32P);
        }
        info.set_channels(2);
        let mut positions = [0; spa::sys::SPA_AUDIO_MAX_CHANNELS as usize];
        positions[0] = spa::sys::SPA_AUDIO_CHANNEL_FL;
        positions[1] = spa::sys::SPA_AUDIO_CHANNEL_FR;
        info.set_position(positions);
        info
    }
}

fn offer(request: InputRequest) -> io::Result<Vec<u8>> {
    let format = Object {
        type_: SpaTypes::ObjectParamFormat.as_raw(),
        id: ParamType::EnumFormat.as_raw(),
        properties: request.stereo().into(),
    };
    PodSerializer::serialize(Cursor::new(Vec::new()), &Value::Object(format))
        .map(|(cursor, _)| cursor.into_inner())
        .map_err(|_| io::Error::other("cannot serialize PipeWire audio offer"))
}

fn stamp(stream: &Stream) -> Result<Option<Stamp>, &'static str> {
    let clock = stream.time().map_err(|_| "missing PipeWire audio clock")?;
    if clock.now() == 0 {
        return Ok(None);
    }
    let graph = GraphTime::new(clock.now(), clock.rate(), clock.ticks())
        .ok_or("invalid PipeWire audio clock")?;
    let queue = QueueDepth {
        queued_buffers: clock.queued_buffers(),
        queued_size: clock.queued(),
        buffered_frames: clock.buffered(),
    };
    let first = graph
        .first_sample(clock.delay(), queue.queued_size, queue.buffered_frames)
        .ok_or("invalid PipeWire audio timestamp")?;
    Ok(Some(Stamp {
        graph,
        first,
        available: clock.avail_buffers(),
        queue,
    }))
}

fn capture(
    stream: &Stream,
    state: &State,
    #[cfg(feature = "linux-pipewire-verify")] trace: Option<&mut callback::Trace>,
) -> Result<(), &'static str> {
    let mut batch = state.batch.borrow_mut();
    // Only the explicit private probe pays for a second pw_stream_get_time_n.
    // Never use this reading for admission, even if the regular read fails.
    #[cfg(feature = "linux-pipewire-verify")]
    let before = if state.bracket {
        stream
            .time()
            .ok()
            .and_then(|time| GraphTime::new(time.now(), time.rate(), time.ticks()))
    } else {
        None
    };
    let Some(mut buffer) = stream.dequeue_buffer() else {
        state.trace.skip(CallbackSkips::NO_BUFFER);
        return Ok(());
    };
    let dequeued = std::time::Instant::now();
    #[cfg(feature = "linux-pipewire-verify")]
    let hold = if state.trace.enabled.get() {
        callback::HoldStart::read(dequeued)
    } else {
        None
    };
    #[cfg(feature = "linux-pipewire-verify")]
    let number = batch.note_dequeue(before);
    let mut discont = false;
    let meta = buffer.find_meta::<MetaHeader>();
    let header_state = BufferHeader::from_pts(meta.map(MetaHeader::pts));
    if let Some(header) = meta {
        let flags = header.flags();
        discont = flags.contains(MetaHeaderFlags::DISCONT);
        if batch.gap.skip_header(flags) {
            state.trace.skip(CallbackSkips::HEADER);
            batch.gap.skipped(discont);
            return Ok(());
        }
    }
    #[cfg(feature = "linux-pipewire-verify")]
    if state.planar {
        let [left, right] = buffer.datas_mut() else {
            return Err("expected two planar audio channels");
        };
        if left.as_raw().chunk.is_null() || right.as_raw().chunk.is_null() {
            return Err("missing PipeWire planar chunk");
        }
        // Accumulate flags from both planes even if the first is unusable.
        let skip = batch
            .gap
            .skip_chunk(left.chunk().size(), left.chunk().flags())
            | batch
                .gap
                .skip_chunk(right.chunk().size(), right.chunk().flags());
        if skip {
            state.trace.skip(
                CallbackSkips::chunk(left.chunk().size(), left.chunk().flags()).planes(
                    CallbackSkips::chunk(right.chunk().size(), right.chunk().flags()),
                ),
            );
            batch.gap.skipped(discont);
            // Never interpret a one-channel declaration as missing stereo.
            batch.empty_span = EmptySpan::Layout;
            return Ok(());
        }
        let (left, right) = planar::channels(left, right)?;
        let Some(stamp) = stamp(stream)? else {
            state.trace.skip(CallbackSkips::NO_CLOCK);
            batch.gap.untimed(discont);
            return Ok(());
        };
        if discont {
            batch.gap.insert(GapReasons::HEADER);
        }
        // The interleaved storage index identifies only a single payload.
        batch.note_storage(None);
        let start = trace.as_ref().map(|_| std::time::Instant::now());
        let copied = batch.copy_planar(left, right)?;
        let end = start.map(|_| std::time::Instant::now());
        // Return the lease before validation or recording diagnostics.
        drop(buffer);
        let returned = std::time::Instant::now();
        let copied = copied.with_hold_cpu(hold.and_then(|start| start.finish(returned)));
        if let (Some(trace), Some(start), Some(end)) = (trace, start, end) {
            trace.record(number, [dequeued, start, end, returned]);
        }
        copied.commit(stamp, dequeued, returned, header_state)?;
        if state.trace.enabled.get() && batch.is_empty() {
            state.trace.skip(CallbackSkips::BEFORE_RESET);
        }
        return Ok(());
    }
    let [plane] = buffer.datas_mut() else {
        return Err("expected interleaved stereo PCM");
    };
    if plane.as_raw().chunk.is_null() {
        return Err("missing PipeWire audio chunk");
    }
    let chunk = plane.chunk();
    if batch.gap.skip_chunk(chunk.size(), chunk.flags()) {
        state
            .trace
            .skip(CallbackSkips::chunk(chunk.size(), chunk.flags()));
        // Failure to sample a skipped buffer must never stop real capture.
        batch
            .empty_span
            .observe(plane, state.trace.enabled.get(), || {
                stamp(stream).ok().flatten().map(|stamp| stamp.first)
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
    #[cfg(feature = "linux-pipewire-verify")]
    let descriptor = std::ptr::from_ref(plane.as_raw()).addr();
    let bytes = plane
        .data()
        .and_then(|data| data.get(start..end))
        .ok_or("truncated PipeWire audio")?;
    let Some(stamp) = stamp(stream)? else {
        state.trace.skip(CallbackSkips::NO_CLOCK);
        batch.gap.untimed(discont);
        return Ok(());
    };
    if discont {
        batch.gap.insert(GapReasons::HEADER);
    }
    #[cfg(feature = "linux-pipewire-verify")]
    batch.note_storage(
        state
            .storage
            .borrow_mut()
            .observe(descriptor, bytes.as_ptr().addr()),
    );
    #[cfg(feature = "linux-pipewire-verify")]
    let start = trace.as_ref().map(|_| std::time::Instant::now());
    let copied = batch.copy_samples(bytes)?;
    #[cfg(feature = "linux-pipewire-verify")]
    let end = start.map(|_| std::time::Instant::now());
    // Return the lease before validation or recording diagnostics.
    drop(buffer);
    let returned = std::time::Instant::now();
    #[cfg(feature = "linux-pipewire-verify")]
    let copied = copied.with_hold_cpu(hold.and_then(|start| start.finish(returned)));
    #[cfg(feature = "linux-pipewire-verify")]
    if let (Some(trace), Some(start), Some(end)) = (trace, start, end) {
        trace.record(number, [dequeued, start, end, returned]);
    }
    copied.commit(stamp, dequeued, returned, header_state)?;
    // A finite packet can still predate the reset. Once this batch has
    // PCM the entire poll is an endpoint and its skips are never reported.
    if state.trace.enabled.get() && batch.is_empty() {
        state.trace.skip(CallbackSkips::BEFORE_RESET);
    }
    Ok(())
}

#[derive(Clone, Copy)]
enum StreamIssue {
    Disconnected,
    Invalid(&'static str),
}

#[derive(Clone, Copy)]
struct CallbackEntry {
    #[cfg(feature = "linux-pipewire-verify")]
    work: Option<FirstCallback>,
    #[cfg(feature = "linux-pipewire-verify")]
    before_cpu: std::time::Instant,
    at: std::time::Instant,
    cpu: Option<std::time::Duration>,
}

#[derive(Default)]
struct PollTrace {
    enabled: Cell<bool>,
    first: Cell<Option<CallbackEntry>>,
    skips: Cell<CallbackSkips>,
}

impl PollTrace {
    fn begin(&self, enabled: bool) {
        // A traced preview can hand its streams to an ordinary recording.
        // Apply both transitions before iterate() can invoke either callback.
        if self.enabled.replace(enabled) || enabled {
            self.first.set(None);
            self.skips.set(CallbackSkips::default());
        }
    }

    fn skip(&self, reason: CallbackSkips) {
        if self.enabled.get() {
            self.skips.set(self.skips.get().another(reason));
        }
    }

    fn enter(&self) -> bool {
        if !self.enabled.get() || self.first.get().is_some() {
            return false;
        }
        // Sample inside the wall-clock bracket, before taking a buffer lease.
        #[cfg(feature = "linux-pipewire-verify")]
        let before_cpu = std::time::Instant::now();
        let cpu = crate::schedstat::thread_cpu();
        self.first.set(Some(CallbackEntry {
            #[cfg(feature = "linux-pipewire-verify")]
            work: None,
            #[cfg(feature = "linux-pipewire-verify")]
            before_cpu,
            at: std::time::Instant::now(),
            cpu,
        }));
        true
    }
}

#[test]
fn callback_skips_distinguish_peer_only_polls_and_clear_on_trace_changes() {
    let trace = PollTrace::default();
    trace.skip(CallbackSkips::INACTIVE);
    assert_eq!(trace.skips.get().to_string(), "peer_empty");
    trace.begin(true);
    trace.skip(CallbackSkips::NO_BUFFER);
    assert_eq!(trace.skips.get().to_string(), "no_buffer");
    trace.skip(CallbackSkips::chunk(
        512,
        empty::EMPTY | ChunkFlags::CORRUPTED,
    ));
    assert_eq!(
        trace.skips.get().to_string(),
        "no_buffer+empty_sized+chunk_corrupt+multiple"
    );
    trace.begin(true);
    trace.skip(CallbackSkips::chunk(0, empty::EMPTY));
    assert_eq!(trace.skips.get().to_string(), "empty_zero");
    trace.begin(true);
    trace.skip(CallbackSkips::chunk(0, ChunkFlags::empty()));
    assert_eq!(trace.skips.get().to_string(), "zero_size");
    trace.begin(false);
    assert_eq!(trace.skips.get().to_string(), "peer_empty");
    #[cfg(feature = "linux-pipewire-verify")]
    {
        trace.begin(true);
        trace.skip(
            CallbackSkips::chunk(512, empty::EMPTY)
                .planes(CallbackSkips::chunk(0, ChunkFlags::empty())),
        );
        assert_eq!(trace.skips.get().to_string(), "zero_size+empty_sized");
    }
}

#[test]
fn callback_trace_follows_each_poll_even_after_an_empty_preview_poll() {
    let trace = PollTrace::default();
    for enabled in [false, true, true, false, false, true] {
        trace.begin(enabled);
        assert_eq!(trace.enabled.get(), enabled);
        assert!(trace.first.get().is_none());
        assert_eq!(trace.enter(), enabled);
        assert!(!trace.enter());
        assert_eq!(trace.first.get().is_some(), enabled);
    }
    trace.begin(true);
    trace.begin(false);
    assert!(!trace.enter());
    assert!(trace.first.get().is_none());
}

struct State {
    #[cfg(feature = "linux-pipewire-verify")]
    planar: bool,
    #[cfg(feature = "linux-pipewire-verify")]
    bracket: bool,
    #[cfg(feature = "linux-pipewire-verify")]
    storage: RefCell<storage::Storage>,
    batch: RefCell<Batch>,
    error: Cell<Option<StreamIssue>>,
    negotiated: Cell<bool>,
    trace: PollTrace,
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
        request: InputRequest,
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
            *pw::keys::NODE_LATENCY => request.latency.node_latency(),
            "node.dont-fallback" => "true",
        };
        if request.lock_quantum {
            props.insert("node.lock-quantum", "true");
        }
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
            #[cfg(feature = "linux-pipewire-verify")]
            planar: request.planar,
            #[cfg(feature = "linux-pipewire-verify")]
            bracket: request.bracket,
            #[cfg(feature = "linux-pipewire-verify")]
            storage: RefCell::new(storage::Storage::new()),
            batch: RefCell::new(Batch::new()),
            error: Cell::new(None),
            negotiated: Cell::new(false),
            trace: PollTrace::default(),
        });
        #[cfg(feature = "linux-pipewire-verify")]
        let buffers = request.buffers.map(storage::buffer_request).transpose()?;
        let listener = stream.add_local_listener_with_user_data(state.clone());
        #[cfg(feature = "linux-pipewire-verify")]
        let listener = listener
            .add_buffer(|_, state, _| state.storage.borrow_mut().added())
            .remove_buffer(|_, state, _| state.storage.borrow_mut().removed());
        let listener = listener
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
            .param_changed(move |_stream, state, id, param| {
                if id != ParamType::Format.as_raw() {
                    return;
                }
                let Some(param) = param else {
                    state.negotiated.set(false);
                    return;
                };
                let mut actual = AudioInfoRaw::new();
                if actual.parse(param).is_err() || actual != request.stereo() {
                    state.error.set(Some(StreamIssue::Invalid(
                        "expected 48 kHz float32 stereo FL/FR",
                    )));
                    return;
                }
                #[cfg(feature = "linux-pipewire-verify")]
                if let Some(bytes) = &buffers {
                    let Some(pod) = Pod::from_bytes(bytes) else {
                        state
                            .error
                            .set(Some(StreamIssue::Invalid("invalid audio buffer request")));
                        return;
                    };
                    if _stream.update_params(&mut [pod]).is_err() {
                        state
                            .error
                            .set(Some(StreamIssue::Invalid("audio buffer request failed")));
                        return;
                    }
                }
                state.negotiated.set(true);
            })
            .process(|stream, state| {
                // Include empty callbacks. Do not infer a dequeue from entry.
                #[cfg(feature = "linux-pipewire-verify")]
                let first = state.trace.enter();
                #[cfg(not(feature = "linux-pipewire-verify"))]
                state.trace.enter();
                #[cfg(feature = "linux-pipewire-verify")]
                let mut trace = first.then(callback::Trace::default);
                if state.error.get().is_some() || !state.negotiated.get() {
                    state.trace.skip(CallbackSkips::INACTIVE);
                } else if let Err(message) = capture(
                    stream,
                    state,
                    #[cfg(feature = "linux-pipewire-verify")]
                    trace.as_mut(),
                ) {
                    state.error.set(Some(StreamIssue::Invalid(message)));
                }
                #[cfg(feature = "linux-pipewire-verify")]
                if let (Some(trace), Some(mut entry)) = (trace, state.trace.first.get()) {
                    entry.work = trace.finish(entry.at, std::time::Instant::now());
                    state.trace.first.set(Some(entry));
                }
            })
            .register()
            .map_err(io::Error::other)?;
        let bytes = offer(request)?;
        let format =
            Pod::from_bytes(&bytes).ok_or_else(|| io::Error::other("invalid audio offer"))?;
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

struct PollResult {
    has_data: bool,
    dispatched: i32,
    iteration_end: Option<std::time::Instant>,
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
    fn open(pin: Option<Arc<MicrophonePin>>, [system, mic]: [InputRequest; 2]) -> io::Result<Self> {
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
        let inputs = [
            Input::open(&core, Endpoint::System, system, None)?,
            Input::open(&core, Endpoint::Microphone, mic, watch.as_ref())?,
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

    fn poll(&mut self, tracing: bool, timeout: std::time::Duration) -> io::Result<PollResult> {
        for input in &self.inputs {
            input.state.trace.begin(tracing);
        }
        let dispatched = iterate(&self.main, &self.failed, timeout)?;
        let iteration_end = tracing.then(std::time::Instant::now);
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
            let has_audio = !batch.is_empty();
            if !watch.verify(mic.stream.node_id(), has_audio)? && has_audio {
                batch.clear();
                batch.gap.insert(GapReasons::ROUTE);
            }
        }
        let data = self
            .inputs
            .iter()
            .any(|i| !i.state.batch.borrow().is_empty());
        Ok(PollResult {
            has_data: data,
            dispatched,
            iteration_end,
        })
    }
}

const POLL_TIMEOUT: std::time::Duration = std::time::Duration::from_millis(10);

fn iterate(
    main: &pw::main_loop::MainLoopRc,
    failed: &failure::CoreFailure,
    timeout: std::time::Duration,
) -> io::Result<i32> {
    let code = main.loop_().iterate(pw::loop_::Timeout::Finite(timeout));
    failed.check(code)?;
    Ok(code)
}
