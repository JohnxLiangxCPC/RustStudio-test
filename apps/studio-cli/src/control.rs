//! Per-session controls and telemetry shared with the recording worker.
#[cfg(all(
    target_os = "linux",
    feature = "linux-codecs",
    feature = "linux-pipewire"
))]
mod aac_restart;
mod backlog;
mod file_sync;
mod overlay;
pub use backlog::EncoderBacklog;
mod interrupted_mix;
mod interval_loss;
pub(crate) use interval_loss::IntervalLoss;
pub(crate) mod mix_returns;
pub use interrupted_mix::{InputGapPublication, incomplete_frames};
mod pictures;
#[cfg(any(windows, test))]
mod windows_recovery;
#[cfg(any(
    test,
    windows,
    all(target_os = "linux", feature = "linux-pipewire"),
    all(target_os = "macos", feature = "macos-capture")
))]
pub(crate) use pictures::PictureTracker;
pub use pictures::PictureUse;
use std::sync::{
    Arc, Mutex, OnceLock,
    atomic::{AtomicBool, AtomicU8, AtomicU32, AtomicU64, Ordering},
};
use std::time::{Duration, Instant};
use studio_core::{audio::RecentLoss, recording::RecordingProgress};
#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
use studio_platform::linux::audio::{AudioLatency, DispatchTiming, DispatchWatch, MicrophonePin};
#[cfg(all(target_os = "macos", feature = "macos-capture"))]
use studio_platform::macos::MicrophonePin;
#[cfg(windows)]
use studio_platform::windows::audio::MicrophonePin;

/// The H.264 encoder opened for a single recording attempt. Hardware status
/// comes from the prepared session, never a device capability list.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum RecordingEncoder {
    OpenH264 {
        preflight: Duration,
    },
    LinuxHardware {
        factory: &'static str,
        preflight: Duration,
    },
    MediaFoundationSoftware {
        preflight: Duration,
    },
    VideoToolbox {
        hardware: bool,
    },
}

/// Why the last eligible live thumbnail was deferred. A fresh delivery clears it.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
#[repr(u8)]
pub enum PreviewPause {
    Encoder = 1,
    Deadline = 2,
}

/// A mix-relative interval containing multiple distinct input gaps.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct DropoutWindow {
    pub range: std::ops::Range<u64>,
    pub loss: RecentLoss,
}

/// Sizes measured at the input before clock correction. Raw totals include
/// rejected packets and can span more time than the published media.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct InputPacketSizes {
    pub packets: u64,
    pub raw_frames: u64,
    pub rejected_frames: u64,
    pub minimum: u64,
    pub maximum: u64,
    /// Adjacent packets with different lengths.
    pub changes: u64,
}

/// Forward gaps between adjacent raw packet timestamps before clock
/// correction. These can include pre-roll and need not equal mixed losses.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct InputTiming {
    pub gaps: u64,
    pub widest_frames: u64,
    pub packet_sizes: Option<InputPacketSizes>,
    /// Only present for inputs with PipeWire graph clock measurements.
    pub graph: Option<GraphGaps>,
    /// Available only when the input reports native packet dequeue times.
    pub dequeue: Option<DequeueTiming>,
}

/// Stereo positions at the first rejected repeat after a one-packet gap.
/// The comparison uses unread, clock-corrected audio at rejection time.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct RepeatComparison {
    pub equal: u64,
    pub different: u64,
    pub unavailable: u64,
}

impl std::fmt::Display for RepeatComparison {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(
            f,
            "{} identical, {} different, {} unavailable stereo frames",
            self.equal, self.different, self.unavailable
        )
    }
}

/// Queue and dispatch observations for the same two deliveries as RepeatTiming.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct RepeatDispatch {
    pub same_dispatch: bool,
    /// Change in queued plus buffered audio, excluding the buffer count.
    pub queue_change: i128,
}

impl std::fmt::Display for RepeatDispatch {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(
            f,
            "same dispatch {}, queue change {} frames",
            self.same_dispatch, self.queue_change
        )
    }
}

/// Elapsed time from the accepted return to the first rejected repeat.
/// Clock offsets use 48 kHz frames. Only relative readings leave the probe.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct RepeatTiming {
    pub dequeue: Duration,
    pub delivery: Duration,
    pub graph_step: Option<i128>,
    pub stream_step: Option<u64>,
    pub dispatch: Option<RepeatDispatch>,
}

impl std::fmt::Display for RepeatTiming {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(
            f,
            "dequeue {} ns, mixer delivery {} ns, graph clock ",
            self.dequeue.as_nanos(),
            self.delivery.as_nanos()
        )?;
        match self.graph_step {
            Some(step) => write!(f, "{step} frames")?,
            None => write!(f, "unavailable")?,
        }
        match self.stream_step {
            Some(step) => write!(f, ", stream ticks {step} frames"),
            None => write!(f, ", stream ticks unavailable"),
        }
    }
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct DequeueTiming {
    pub packets: u64,
    /// An unmarked packet rejected immediately after an accepted one-packet
    /// jump, repeating the return's start and size. No PCM equality implied.
    pub rejected_repeat_after_gap: u64,
    /// Compared against the buffer once per input timeline, independent of tracing.
    pub first_repeat: Option<RepeatComparison>,
    pub first_repeat_timing: Option<RepeatTiming>,
    /// Adjacent dequeue intervals exceeding the previous packet by over 2 ms.
    pub late: u64,
    pub late_with_gap: u64,
    /// Adjacent mixer delivery intervals exceeding the previous packet by over 2 ms.
    pub delivery_late: u64,
    /// Timestamp gaps where the mixer received adjacent packets over 2 ms late.
    pub delivery_late_with_gap: u64,
    pub max_excess: Duration,
    /// Elapsed time from dequeue to consumption on the mixing thread.
    pub max_handoff: Duration,
    pub backlog_packets: u64,
    pub peak_buffers: u32,
}

/// Widths of forward timestamp gaps relative to the last raw packet
/// on the same input. A match does not establish a driver period or xrun.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct GapPackets {
    pub minimum_prior_frames: u64,
    pub maximum_prior_frames: u64,
    pub one: u64,
    /// Exact multiples of at least two prior packet lengths.
    pub multiple: u64,
    pub other: u64,
}

impl GapPackets {
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub(crate) fn observe(&mut self, prior: u64, width: u64) {
        if prior == 0 || width == 0 {
            return;
        }
        if self.minimum_prior_frames == 0 || prior < self.minimum_prior_frames {
            self.minimum_prior_frames = prior;
        }
        self.maximum_prior_frames = self.maximum_prior_frames.max(prior);
        if width == prior {
            self.one += 1;
        } else if width.is_multiple_of(prior) {
            self.multiple += 1;
        } else {
            self.other += 1;
        }
    }

    /// Suppress incomplete observations when the raw gap count is known.
    pub fn covers(&self, gaps: u64) -> bool {
        gaps > 0
            && self.minimum_prior_frames > 0
            && self.minimum_prior_frames <= self.maximum_prior_frames
            && (gaps > 1 || self.minimum_prior_frames == self.maximum_prior_frames)
            && self
                .one
                .checked_add(self.multiple)
                .and_then(|v| v.checked_add(self.other))
                == Some(gaps)
    }
}

/// First pre-gain read at each position of the first all-zero return
/// after a PipeWire EMPTY-marked gap. Clock correction may replace the
/// input at these positions. Late or unread positions stay unchecked.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct ZeroReturnRead {
    pub zero: u64,
    pub signal: u64,
    pub missing: u64,
    pub unchecked: u64,
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct GraphGaps {
    /// Lengths of the first and last raw PipeWire packets, before clock correction.
    pub packet_endpoints: Option<[u64; 2]>,
    /// Runs of forward gaps on consecutive raw packet boundaries. A single
    /// isolated gap is one run. These counts do not measure mixed silence.
    pub gap_runs: u64,
    /// Most consecutive forward gaps in one run, including an open tail.
    pub longest_gap_run: u64,
    pub gap_packets: GapPackets,
    /// Forward timestamp gaps whose next input packet carried no discontinuity marker.
    pub unmarked: u64,
    /// Full widths at raw packet boundaries, before clock correction or mixing.
    /// A timestamp reset can revisit the same frame positions.
    pub unmarked_gap_frames: u128,
    /// Maximum raw width in the unmarked subset only.
    pub widest_unmarked_frames: u64,
    /// Forward gaps with a stream pause marker, possibly overlapping EMPTY.
    pub pause_marked: u64,
    pub empty_marked: u64,
    /// First raw deliveries after EMPTY-marked gaps with both channels
    /// exactly zero. Measured before clock acceptance, gain or mixing.
    pub empty_zero_returns: u64,
    /// Sum of those delivered packet lengths, excluding the gap itself.
    pub empty_zero_return_frames: u128,
    pub first_empty_zero_read: Option<ZeroReturnRead>,
    /// Clock result for that raw delivery only, independent of read coverage.
    pub first_empty_zero_accepted: Option<bool>,
    /// Full widths of those raw gaps, including any overlapping EMPTY markers.
    /// A pause need not account for the entire gap or survive mixing.
    pub pause_gap_frames: u128,
    /// Pause-marked gaps that also carry an EMPTY marker.
    pub pause_empty_marked: u64,
    /// Width of the subset with a positioned EMPTY declaration.
    pub pause_empty_positioned: u128,
    /// Intersection with those declarations, clipped per raw gap.
    pub pause_empty_overlap: u128,
    /// Gaps with a matching driver jump, within the 2 ms timestamp tolerance.
    pub driver_matches: u64,
    /// Gaps where a driver reset or rate change prevented comparison.
    pub unmapped: u64,
}

/// Input coverage before gain and complete-block activity after gain.
/// The mixer can run ahead of the encoder, including on interruption.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct InputActivity {
    /// Disjoint 10 ms block counts by missing stereo frames at 48 kHz.
    /// The four bands are 1–239, 240–359, 360–479 and all 480 frames.
    /// Incomplete reads never count as signal, silence or mute.
    pub missing_blocks: [u64; 4],
    /// Enabled with a non-zero peak after gain.
    pub signal_blocks: u64,
    /// Enabled with a zero peak on both channels after gain.
    pub silent_blocks: u64,
    /// Muted or set to zero volume, regardless of the input samples.
    pub muted_blocks: u64,
}

/// One endpoint at capture completion. No PCM or device identity.
#[derive(Debug, Clone, Copy, Default, PartialEq)]
pub struct InputDiagnostics {
    pub before_gap_zeros: Option<[u16; 2]>,
    pub activity: InputActivity,
    pub timing: Option<InputTiming>,
    pub gaps: studio_core::audio::GapBreakdown,
    pub late: studio_core::audio::LateFrames,
    pub clock: studio_core::audio::RateStats,
}

/// Result of a nonblocking read of the single thumbnail slot.
pub enum PreviewRead {
    Empty,
    /// Another thread owns the slot. A short retry may find a new image.
    Busy,
    Ready(PreviewImage),
}

/// A delivered thumbnail. The same source receipt may span many output
/// slots if a screen is static. Only slot residence controls expiry.
pub struct PreviewImage {
    pub received: Instant,
    pub recording: bool,
    pub rgb: Vec<u8>,
    /// The conversion interval excludes queueing and UI work.
    pub conversion_started: Instant,
    pub converted: Instant,
}

impl PreviewImage {
    const FPS: u32 = 10;
    /// Time between eligible thumbnails at any recording frame rate.
    pub const INTERVAL: Duration = Duration::from_millis(1000 / Self::FPS as u64);

    /// Estimate the next playout slot eligible for a thumbnail.
    /// Held source pixels still follow the worker's publication cadence.
    pub fn next_preview_at(&self) -> Instant {
        self.conversion_started + Self::INTERVAL
    }

    fn expired_at(&self, now: Instant) -> bool {
        now.saturating_duration_since(self.conversion_started) > Control::PREVIEW_MAX_AGE
    }
}

#[derive(Clone, Default)]
pub struct Control(Arc<Shared>);

/// Last positive packet length and whether it held throughout this input timeline.
#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct InputPacketLength {
    pub latest: u64,
    pub fixed: bool,
}

/// Linux input policy shared by all attempts of one recording.
#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
#[derive(Clone, Default)]
pub struct LinuxAudio {
    pub microphone: Option<Arc<MicrophonePin>>,
    pub latency: AudioLatency,
}

#[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
impl From<Option<Arc<MicrophonePin>>> for LinuxAudio {
    fn from(microphone: Option<Arc<MicrophonePin>>) -> Self {
        Self {
            microphone,
            ..Self::default()
        }
    }
}

#[derive(Default)]
struct Commands {
    overlay: Mutex<overlay::Track>,
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    lock_quantum: bool,
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    short_audio_slice: bool,
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    audio_latency: AudioLatency,
    #[cfg(all(
        target_os = "linux",
        feature = "linux-codecs",
        feature = "linux-pipewire"
    ))]
    aac_edits: bool,
    #[cfg(all(target_os = "linux", feature = "linux-codecs"))]
    slices: studio_platform::linux_codecs::VideoSlices,
    #[cfg(any(
        windows,
        all(target_os = "linux", feature = "linux-pipewire"),
        all(target_os = "macos", feature = "macos-capture")
    ))]
    microphone: Option<Arc<MicrophonePin>>,
    stop: OnceLock<Instant>,
    attenuation: [AtomicU8; 2],
}

/// Consecutive complete 10 ms blocks before gain, in 48 kHz stereo frames.
/// Silence and muted input count when every sample was available.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct PreviewRun {
    pub current: u64,
    pub longest: u64,
}

/// Missing 48 kHz stereo frames before gain. Both inputs include the shared count.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct PreviewGapCounts {
    pub missing: [u64; 2],
    pub both: u64,
}

/// First longest run of simultaneous missing frames. Offsets are relative
/// to the start of the preview and the end is exclusive. The two rows
/// classify the same positions at read time, in system and microphone order.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct PreviewSharedGap {
    pub start: u64,
    pub end: u64,
    pub inputs: [studio_core::audio::GapBreakdown; 2],
}

/// One completed preview mix block. Per-source totals include shared loss.
/// The recent windows and totals end on the same 48 kHz timeline position.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct PreviewLoss {
    pub through: u64,
    pub missing: [u64; 2],
    pub both: u64,
    pub recent: [RecentLoss; 2],
    pub complete: [PreviewRun; 2],
    /// Blocks with both inputs available simultaneously, before gain.
    pub joint: PreviewRun,
    /// First longest pre-gain gap per input, as (start, exclusive end)
    /// relative to the preview mix. Frozen with the corresponding totals.
    pub longest_input: [Option<(u64, u64)>; 2],
    pub longest_shared: Option<PreviewSharedGap>,
    /// Frozen at the end of the first 300 blocks, independent of UI polling.
    pub first_three_seconds: Option<PreviewGapCounts>,
}

impl PreviewLoss {
    const FIRST_THREE_SECONDS: u64 = 300 * studio_core::audio::FRAMES as u64;

    /// Split the live mix at three seconds, independent of when the signal
    /// checks finish. Return no breakdown until both periods have samples.
    pub fn split_at_three_seconds(&self) -> Option<[PreviewGapCounts; 2]> {
        let initial = self.first_three_seconds?;
        let remaining = self.through.checked_sub(Self::FIRST_THREE_SECONDS)?;
        let later = PreviewGapCounts {
            missing: [
                self.missing[0].checked_sub(initial.missing[0])?,
                self.missing[1].checked_sub(initial.missing[1])?,
            ],
            both: self.both.checked_sub(initial.both)?,
        };
        (remaining > 0
            && incomplete_frames(initial.missing, initial.both)? <= Self::FIRST_THREE_SECONDS
            && incomplete_frames(later.missing, later.both)? <= remaining)
            .then_some([initial, later])
    }
}

#[derive(Default)]
struct Shared {
    preview_loss: Mutex<PreviewLoss>,
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    trace_preview: bool,
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    audio_cpus_at_open: OnceLock<u32>,
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    audio_cpus_at_stop: OnceLock<u32>,
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    audio_worker_timing: OnceLock<DispatchTiming>,
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    last_delivery_to_stop_ns: OnceLock<[i128; 2]>,
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    recording_worker_timing: OnceLock<DispatchTiming>,
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    playout_report: OnceLock<String>,
    mode: crate::RecordingMode,
    #[cfg(all(
        target_os = "linux",
        feature = "linux-codecs",
        feature = "linux-pipewire"
    ))]
    required: Option<studio_platform::linux_codecs::hardware::Backend>,
    #[cfg(all(
        target_os = "linux",
        feature = "linux-codecs",
        feature = "linux-pipewire"
    ))]
    encoder_nice: Option<studio_platform::linux_codecs::EncoderNice>,
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    trace_recording_gaps: bool,
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    dispatch_watch: OnceLock<DispatchWatch>,
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    packet_frames: [AtomicU64; 2],
    commands: Arc<Commands>,
    waiting: AtomicBool,
    #[cfg(windows)]
    system_audio_seen: AtomicBool,
    preview: Option<Mutex<Option<PreviewImage>>>,
    preview_hidden: AtomicBool,
    preview_delivered: AtomicBool,
    preview_pause: AtomicU8,
    preview_skips: AtomicU32,
    early_encoder_skips: AtomicU32,
    preview_deadline_skips: AtomicU32,
    preview_reader_skips: AtomicU32,
    expired_previews: AtomicU32,
    frames: AtomicU32,
    pictures: OnceLock<PictureUse>,
    queue: OnceLock<Arc<backlog::ReceiverProgress>>,
    encoder: OnceLock<RecordingEncoder>,
    publication: OnceLock<RecordingProgress>,
    peaks: [AtomicU32; 2],
    rms: [AtomicU32; 2],
    silent: [AtomicBool; 2],
    clip_hold: AtomicU8,
    first_clip: AtomicU64,
    clipped_frames: AtomicU64,
    current_gap: [AtomicU64; 2],
    recent_loss: [AtomicU32; 2],
    peak_dropouts: [AtomicU64; 2],
    longest_gap: [AtomicU64; 2],
    both_missing: AtomicU64,
    longest_shared_gap: AtomicU64,
    current_incomplete: AtomicU64,
    longest_incomplete: AtomicU64,
    mixed_frames: AtomicU64,
    mix_preroll: AtomicU64,
    missing: [AtomicU64; 2],
    diagnostics: Mutex<Option<FinishedAudio>>,
}

/// Missing 48 kHz stereo frames before gain during the first captured
/// video interval. Both counts include the simultaneous losses.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub struct OpeningLoss {
    pub frames: u32,
    pub missing: [u32; 2],
    pub both: u32,
}

struct FinishedAudio {
    shared_reads: studio_core::audio::SharedLoss,
    intervals: IntervalLoss,
    inputs: [InputDiagnostics; 2],
    interruptions: studio_core::audio::InterruptionStats,
    longest_wait: Option<studio_core::audio::RecoveredWait>,
}

impl Shared {
    fn preview(mode: impl Into<crate::RecordingMode>) -> Self {
        Self {
            mode: mode.into(),
            waiting: AtomicBool::new(true),
            preview: Some(Mutex::default()),
            ..Self::default()
        }
    }
}

#[cfg(all(test, target_os = "linux", feature = "linux-pipewire"))]
#[test]
fn short_audio_slice_is_scoped_to_one_session_including_retries() {
    let fresh = || Control::with_profile(crate::RecordingProfile::FullHd30);
    let shared = fresh();
    assert!(shared.clone().with_short_audio_slice().is_none());
    assert!(!shared.short_audio_slice());
    let first = fresh().with_short_audio_slice().unwrap();
    let retry = first.next_attempt();
    assert!(first.short_audio_slice() && retry.short_audio_slice());
    assert_eq!(retry.audio_latency(), shared.audio_latency());
    assert!(!fresh().short_audio_slice());
}

#[cfg(all(test, target_os = "linux", feature = "linux-pipewire"))]
#[test]
fn quantum_lock_is_scoped_to_one_session_including_retries() {
    let fresh = || Control::with_profile(crate::RecordingProfile::FullHd30);
    let shared = fresh();
    assert!(shared.clone().with_linux_quantum_lock().is_none());
    assert!(!shared.linux_quantum_lock());
    let first = fresh().with_linux_quantum_lock().unwrap();
    let retry = first.next_attempt();
    assert!(first.linux_quantum_lock() && retry.linux_quantum_lock());
    assert_eq!(retry.audio_latency(), shared.audio_latency());
    assert!(!fresh().linux_quantum_lock());
}

impl Control {
    /// Oldest thumbnail the UI may take, including its RGB conversion time.
    pub const PREVIEW_MAX_AGE: Duration = Duration::from_millis(200);

    /// Start immediately at the selected resolution.
    pub fn with_profile(profile: crate::RecordingProfile) -> Self {
        Self(Arc::new(Shared {
            mode: profile.mode(),
            ..Shared::default()
        }))
    }

    /// Keep the first microphone source across attempts. Creating
    /// this control does not query or open any device.
    #[cfg(any(
        windows,
        all(target_os = "linux", feature = "linux-pipewire"),
        all(target_os = "macos", feature = "macos-capture")
    ))]
    pub fn with_fixed_microphone(profile: crate::RecordingProfile) -> Self {
        Self(Arc::new(Shared {
            mode: profile.mode(),
            commands: Arc::new(Commands {
                microphone: Some(Default::default()),
                ..Default::default()
            }),
            ..Default::default()
        }))
    }

    #[cfg(any(
        windows,
        all(target_os = "linux", feature = "linux-pipewire"),
        all(target_os = "macos", feature = "macos-capture")
    ))]
    pub(crate) fn microphone_pin(&self) -> Option<&Arc<MicrophonePin>> {
        self.0.commands.microphone.as_ref()
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub(crate) fn linux_audio_probe(audio_latency: AudioLatency) -> Self {
        Self(Arc::new(Shared {
            commands: Arc::new(Commands {
                audio_latency,
                ..Default::default()
            }),
            ..Shared::default()
        }))
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub fn audio_latency(&self) -> AudioLatency {
        self.0.commands.audio_latency
    }

    /// Opt in before sharing the recording session. Retries keep this request.
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub fn with_linux_quantum_lock(mut self) -> Option<Self> {
        let shared = Arc::get_mut(&mut self.0)?;
        Arc::get_mut(&mut shared.commands)?.lock_quantum = true;
        Some(self)
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub fn linux_quantum_lock(&self) -> bool {
        self.0.commands.lock_quantum
    }

    /// Request the experimental 500 µs normal scheduling slice before sharing.
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub fn with_short_audio_slice(mut self) -> Option<Self> {
        let shared = Arc::get_mut(&mut self.0)?;
        Arc::get_mut(&mut shared.commands)?.short_audio_slice = true;
        Some(self)
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub fn short_audio_slice(&self) -> bool {
        self.0.commands.short_audio_slice
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub(crate) fn opened_audio_cpus(&self, count: Option<u32>) {
        if let Some(n) = count.filter(|&n| n > 0) {
            let _ = self.0.audio_cpus_at_open.set(n);
        }
    }

    /// Logical CPUs available to this attempt's audio thread when it opened.
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub fn audio_cpus_at_open(&self) -> Option<u32> {
        self.0.audio_cpus_at_open.get().copied()
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub(crate) fn finish_audio_cpus(&self, count: Option<u32>) {
        if let Some(n) = count.filter(|&n| n > 0) {
            let _ = self.0.audio_cpus_at_stop.set(n);
        }
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub(crate) fn finish_audio_worker_timing(
        &self,
        lifetime: Option<DispatchTiming>,
        recording: Option<DispatchTiming>,
    ) {
        if let Some(timing) = lifetime {
            let _ = self.0.audio_worker_timing.set(timing);
        }
        if let Some(timing) = recording {
            let _ = self.0.recording_worker_timing.set(timing);
        }
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub(crate) fn finish_last_deliveries(&self, offsets: [Option<i128>; 2]) {
        if let [Some(system), Some(mic)] = offsets {
            let _ = self.0.last_delivery_to_stop_ns.set([system, mic]);
        }
    }

    /// System and microphone, measured from the last raw packet delivery
    /// to dispatch stop. Negative when a queued packet arrived after stop.
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub fn last_delivery_to_stop_ns(&self) -> Option<[i128; 2]> {
        self.0.last_delivery_to_stop_ns.get().copied()
    }

    /// Audio worker counters from the preview handoff through shutdown.
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub fn recording_worker_timing(&self) -> Option<DispatchTiming> {
        self.0.recording_worker_timing.get().copied()
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub(crate) fn finish_playout(&self, report: String) {
        let _ = self.0.playout_report.set(report);
    }

    /// Timing at the end of each due poll, including a possible rejected
    /// final slot. Read after the worker exits. Excludes preview.
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub fn playout_report(&self) -> Option<&str> {
        self.0.playout_report.get().map(String::as_str)
    }

    /// Scheduling counters across this worker's dispatch lifetime, including preview.
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub fn audio_worker_timing(&self) -> Option<DispatchTiming> {
        self.0.audio_worker_timing.get().copied()
    }

    /// Number of logical CPUs in the audio worker's mask when it stopped.
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub fn audio_cpus_at_stop(&self) -> Option<u32> {
        self.0.audio_cpus_at_stop.get().copied()
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub(crate) fn fixed_microphone_probe(audio_latency: AudioLatency) -> Self {
        Self(Arc::new(Shared {
            commands: Arc::new(Commands {
                audio_latency,
                microphone: Some(Arc::new(MicrophonePin::require_continuous_presence())),
                ..Default::default()
            }),
            ..Shared::default()
        }))
    }

    /// A fresh preview may reuse the microphone selection without inheriting
    /// a prior stop request, gains, frames or telemetry.
    #[cfg(any(
        windows,
        all(target_os = "linux", feature = "linux-pipewire"),
        all(target_os = "macos", feature = "macos-capture")
    ))]
    pub fn preview_with_fixed_microphone(
        profile: crate::RecordingProfile,
        microphone: Arc<MicrophonePin>,
    ) -> Self {
        Self(Arc::new(Shared {
            commands: Arc::new(Commands {
                microphone: Some(microphone),
                ..Default::default()
            }),
            ..Shared::preview(profile)
        }))
    }

    /// Require the same backend on every attempt, including after a new grant.
    #[cfg(all(
        target_os = "linux",
        feature = "linux-codecs",
        feature = "linux-pipewire"
    ))]
    pub fn require_linux_hardware(
        profile: crate::RecordingProfile,
        backend: studio_platform::linux_codecs::hardware::Backend,
    ) -> Self {
        Self::linux_recording(profile, Some(backend), None)
    }

    /// Select encoder and microphone policies independently.
    #[cfg(all(
        target_os = "linux",
        feature = "linux-codecs",
        feature = "linux-pipewire"
    ))]
    pub fn linux_recording(
        mode: impl Into<crate::RecordingMode>,
        required: Option<studio_platform::linux_codecs::hardware::Backend>,
        microphone: Option<Arc<MicrophonePin>>,
    ) -> Self {
        Self::linux_recording_with_trace(mode, required, microphone, false)
    }

    /// Opt in to the bounded input, shared mix and encoder timing traces
    /// for this attempt only. A successful recording prints monotonic times.
    #[cfg(all(
        target_os = "linux",
        feature = "linux-codecs",
        feature = "linux-pipewire"
    ))]
    pub fn linux_recording_with_trace(
        mode: impl Into<crate::RecordingMode>,
        required: Option<studio_platform::linux_codecs::hardware::Backend>,
        microphone: Option<Arc<MicrophonePin>>,
        trace_recording_gaps: bool,
    ) -> Self {
        if required.is_none() {
            return Self::linux_software(
                mode,
                microphone,
                trace_recording_gaps,
                Default::default(),
            );
        }
        Self(Arc::new(Shared {
            required,
            trace_recording_gaps,
            commands: Arc::new(Commands {
                microphone,
                ..Default::default()
            }),
            mode: mode.into(),
            ..Shared::default()
        }))
    }

    /// Only for an isolated CLI process. This option is local to this take.
    #[cfg(all(
        target_os = "linux",
        feature = "linux-codecs",
        feature = "linux-pipewire"
    ))]
    pub fn linux_priority_trial(
        mode: crate::RecordingMode,
        nice: studio_platform::linux_codecs::EncoderNice,
    ) -> Self {
        Self(Arc::new(Shared {
            mode,
            trace_recording_gaps: true,
            encoder_nice: Some(nice),
            ..Shared::default()
        }))
    }

    #[cfg(all(
        target_os = "linux",
        feature = "linux-codecs",
        feature = "linux-pipewire"
    ))]
    pub fn encoder_nice(&self) -> Option<studio_platform::linux_codecs::EncoderNice> {
        self.0.encoder_nice
    }

    /// Keep prior AAC packets for decoding across Linux MP4 cuts. Configure
    /// only a fresh control, before sharing it with a stop listener or worker.
    #[cfg(all(
        target_os = "linux",
        feature = "linux-codecs",
        feature = "linux-pipewire"
    ))]
    pub fn with_linux_aac_edits(mut self) -> Option<Self> {
        let shared = Arc::get_mut(&mut self.0)?;
        Arc::get_mut(&mut shared.commands)?.aac_edits = true;
        Some(self)
    }

    #[cfg(all(
        target_os = "linux",
        feature = "linux-codecs",
        feature = "linux-pipewire"
    ))]
    pub fn linux_aac_edits(&self) -> bool {
        self.0.commands.aac_edits
    }

    /// Inspect only confirmed files after the writer has joined. An edited
    /// track plays for exactly the video duration, including the black lead.
    #[cfg(all(
        target_os = "linux",
        feature = "linux-codecs",
        feature = "linux-pipewire"
    ))]
    pub fn linux_aac_edit_report(&self) -> Option<String> {
        if !self.linux_aac_edits() {
            return None;
        }
        let progress = self.0.publication.get()?;
        let segments = progress.completed_segments();
        let frames = progress.published_video_ticks();
        let span = progress.published_audio_span(0..frames)?;
        let edit = progress.last_audio_edit(segments)?;
        if span.last.get() != segments || span.frames != frames || edit.end - edit.start != span.end
        {
            return None;
        }
        Some(format!(
            "Linux AAC edits: {frames} stereo frames at 48000 Hz including lead-in. Last file {segments:05}.mp4 presents {} frames. For a full AAC decode without edits, keep frames {}..{} (zero-based, end excluded). Use a player that supports MP4 edit lists.",
            span.end, edit.start, edit.end
        ))
    }

    /// Keep an explicit software slice request across retries, including a
    /// user-requested change to 30 fps. Tracing remains per attempt.
    #[cfg(all(
        target_os = "linux",
        feature = "linux-codecs",
        feature = "linux-pipewire"
    ))]
    pub fn linux_software(
        mode: impl Into<crate::RecordingMode>,
        microphone: Option<Arc<MicrophonePin>>,
        trace_recording_gaps: bool,
        slices: studio_platform::linux_codecs::VideoSlices,
    ) -> Self {
        Self(Arc::new(Shared {
            trace_recording_gaps,
            commands: Arc::new(Commands {
                microphone,
                slices,
                ..Default::default()
            }),
            mode: mode.into(),
            ..Shared::default()
        }))
    }

    #[cfg(all(target_os = "linux", feature = "linux-codecs"))]
    pub fn software_slices(&self) -> studio_platform::linux_codecs::VideoSlices {
        self.0.commands.slices
    }

    /// Wait for an explicit Start while requiring the selected encoder.
    /// Constructing a preview never loads plugins or opens a device.
    #[cfg(all(
        target_os = "linux",
        feature = "linux-codecs",
        feature = "linux-pipewire"
    ))]
    pub fn preview_with_linux_hardware(
        profile: crate::RecordingProfile,
        backend: studio_platform::linux_codecs::hardware::Backend,
    ) -> Self {
        Self::linux_preview(profile, Some(backend), None)
    }

    /// Select encoder and microphone policies independently.
    #[cfg(all(
        target_os = "linux",
        feature = "linux-codecs",
        feature = "linux-pipewire"
    ))]
    pub fn linux_preview(
        mode: impl Into<crate::RecordingMode>,
        required: Option<studio_platform::linux_codecs::hardware::Backend>,
        audio: impl Into<LinuxAudio>,
    ) -> Self {
        let audio = audio.into();
        Self(Arc::new(Shared {
            required,
            commands: Arc::new(Commands {
                microphone: audio.microphone,
                audio_latency: audio.latency,
                ..Default::default()
            }),
            ..Shared::preview(mode)
        }))
    }

    /// Requested Linux backend. Use encoder() for the prepared session.
    #[cfg(all(
        target_os = "linux",
        feature = "linux-codecs",
        feature = "linux-pipewire"
    ))]
    pub fn required_backend(&self) -> Option<studio_platform::linux_codecs::hardware::Backend> {
        self.0.required
    }

    /// A new capture timeline shares user commands and input selection. An
    /// Enter key received while reopening the picker must not be lost.
    pub(crate) fn next_attempt(&self) -> Self {
        self.restart(self.mode())
    }

    pub(crate) fn retry_at_30fps(&self) -> Option<Self> {
        if self.mode().fps() != 60 || self.0.preview.is_some() {
            return None;
        }
        #[cfg(all(
            target_os = "linux",
            feature = "linux-codecs",
            feature = "linux-pipewire"
        ))]
        if self.required_backend().is_some() {
            return None;
        }
        Some(self.restart(self.profile().mode()))
    }

    fn restart(&self, mode: crate::RecordingMode) -> Self {
        let fresh = if self.0.preview.is_some() {
            Shared::preview(mode)
        } else {
            Shared {
                mode,
                ..Shared::default()
            }
        };
        Self(Arc::new(Shared {
            #[cfg(all(
                target_os = "linux",
                feature = "linux-codecs",
                feature = "linux-pipewire"
            ))]
            required: self.0.required,
            commands: self.0.commands.clone(),
            ..fresh
        }))
    }

    /// Selected recording clock for the current session.
    pub fn mode(&self) -> crate::RecordingMode {
        self.0.mode
    }

    /// Fixed-rate profile for the preview dimensions. Use mode() for timing,
    /// bitrate and storage calculations.
    pub fn profile(&self) -> crate::RecordingProfile {
        use crate::{RecordingMode, RecordingProfile};
        match self.mode() {
            RecordingMode::Hd30 | RecordingMode::Hd60 => RecordingProfile::Hd30,
            RecordingMode::FullHd30 | RecordingMode::FullHd60 => RecordingProfile::FullHd30,
        }
    }

    /// Select once and monitor the source without submitting media for
    /// encoding until start() is called. Default sessions start immediately.
    pub fn with_preview() -> Self {
        Self::preview_for(crate::RecordingProfile::default())
    }

    pub fn preview_for(profile: crate::RecordingProfile) -> Self {
        Self(Arc::new(Shared::preview(profile)))
    }

    /// Diagnostic preview for an isolated PipeWire graph. After Start,
    /// successful completion prints up to 64 monotonic cycle pairs per
    /// input and up to 64 over-budget encoder work intervals. Never trace
    /// the selection, preview or a subsequent retry.
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub fn preview_with_gap_trace(mode: impl Into<crate::RecordingMode>) -> Self {
        Self::timed_preview(mode, true)
    }

    /// Measure thumbnail CPU and runnable wait independently of the audio
    /// trace. A replacement preview must never trace the first take's gaps.
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub fn timed_preview(
        mode: impl Into<crate::RecordingMode>,
        trace_recording_gaps: bool,
    ) -> Self {
        Self::timed_preview_with_pin(mode, trace_recording_gaps, None)
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub fn timed_preview_with_pin(
        mode: impl Into<crate::RecordingMode>,
        trace_recording_gaps: bool,
        microphone: Option<Arc<MicrophonePin>>,
    ) -> Self {
        Self(Arc::new(Shared {
            trace_preview: true,
            trace_recording_gaps,
            commands: Arc::new(Commands {
                microphone,
                ..Default::default()
            }),
            ..Shared::preview(mode)
        }))
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub(crate) fn trace_recording_gaps(&self) -> bool {
        self.0.trace_recording_gaps
    }

    #[cfg(all(
        target_os = "linux",
        feature = "linux-pipewire",
        feature = "linux-codecs"
    ))]
    pub(crate) fn watch_encoder_intervals(&self) -> DispatchWatch {
        self.0
            .dispatch_watch
            .get_or_init(DispatchWatch::default)
            .clone()
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub(crate) fn dispatch_watch(&self) -> Option<DispatchWatch> {
        self.0.dispatch_watch.get().cloned()
    }

    /// Number of MP4 files published by this attempt, excluding partial
    /// files. The count can still increase during stop until the worker joins.
    pub fn completed_segments(&self) -> u32 {
        self.0
            .publication
            .get()
            .map_or(0, RecordingProgress::completed_segments)
    }

    /// Video duration of confirmed MP4s, including any encoder lead-in.
    /// This can advance during stop, independently of submitted frames.
    pub fn published_video_duration(&self) -> Duration {
        self.0
            .publication
            .get()
            .map_or(Duration::ZERO, RecordingProgress::published_video_duration)
    }

    /// Number of submitted 48 kHz stereo frames within the confirmed
    /// video timeline. Read after join. Exclude codec lead-in, open files
    /// and AAC padding. Mixer preroll never reaches the submission clock.
    pub fn published_submission_frames(&self) -> Option<u64> {
        let progress = self.0.publication.get()?;
        let submitted = self.frames();
        if submitted == 0 || self.waiting() {
            return None;
        }
        let ticks = progress.published_video_ticks();
        if progress.completed_segments() == 0 {
            return (ticks == 0).then_some(0);
        }
        let step = u64::from(self.mode().ticks_per_frame());
        let lead = u64::from(crate::recording_lead_frames(self.mode())) * step;
        let frames = ticks.checked_sub(lead)?;
        (frames.is_multiple_of(step) && frames <= u64::from(submitted) * step).then_some(frames)
    }

    /// Read after the recorder exits, before replacing this attempt on retry.
    /// Pending files and submitted frames do not establish a saved duration.
    pub fn published_mix_range(&self) -> Option<std::ops::Range<u64>> {
        let frames = self.published_submission_frames()?;
        let start = self.0.mix_preroll.load(Ordering::Relaxed);
        Some(start..start.checked_add(frames)?)
    }

    pub fn published_mix_report(&self) -> Option<String> {
        let saved = self.published_mix_range()?;
        let mixed = self.0.mixed_frames.load(Ordering::Relaxed);
        if mixed <= saved.start {
            return None;
        }
        let tail = mixed.checked_sub(saved.end)?;
        Some(format!(
            "Published mix (48000 Hz, end excluded): {}..{} of {mixed} stereo frames, {tail} after the published range",
            saved.start, saved.end
        ))
    }

    pub fn published_video_report(&self) -> Option<String> {
        let segments = self.completed_segments();
        (segments > 0).then(|| {
            format!(
                "Published video {} segments={segments} duration_ms={}",
                self.mode().name(),
                self.published_video_duration().as_millis(),
            )
        })
    }

    /// From the first explicit stop request through final MP4 cleanup.
    /// Read on a successful recording result. A retry shares stop commands
    /// but has its own publication history. No polling or join time is added.
    pub fn stop_to_finalization(&self) -> Option<Duration> {
        self.0
            .publication
            .get()?
            .time_to_finish(*self.0.commands.stop.get()?)
    }

    /// Slowest fully finalized MP4 for this attempt, available after worker exit.
    pub fn slowest_finalization(&self) -> Option<studio_core::recording::SegmentTiming> {
        self.0.publication.get()?.slowest_finalization()
    }

    /// None while opening the encoders, or if setup failed before they were ready.
    pub fn encoder(&self) -> Option<RecordingEncoder> {
        self.0.encoder.get().copied()
    }

    /// Wall time for the generated software codec check in this session.
    /// None before it passes and on platforms without this check.
    pub fn software_preflight(&self) -> Option<Duration> {
        match self.encoder()? {
            RecordingEncoder::OpenH264 { preflight }
            | RecordingEncoder::MediaFoundationSoftware { preflight } => Some(preflight),
            _ => None,
        }
    }

    pub fn start(&self) {
        self.0.waiting.store(false, Ordering::Release);
    }

    pub fn waiting(&self) -> bool {
        self.0.waiting.load(Ordering::Acquire)
    }

    /// Call on each window update. Never wait for a conversion that was
    /// already running when the window was hidden. On restore, discard any
    /// pre-hide pixels before allowing another thumbnail to be generated.
    pub fn set_preview_visible(&self, visible: bool) {
        let Some(preview) = &self.0.preview else {
            return;
        };
        if !visible {
            self.0.preview_hidden.store(true, Ordering::Release);
        } else if self.0.preview_hidden.load(Ordering::Acquire)
            && let Ok(mut pending) = preview.try_lock()
        {
            *pending = None;
            self.0.preview_delivered.store(false, Ordering::Relaxed);
            self.0.preview_hidden.store(false, Ordering::Release);
        }
    }

    /// Whether the UI requests previews, independently of encoder load.
    pub fn preview_enabled(&self) -> bool {
        self.0.preview.is_some() && !self.0.preview_hidden.load(Ordering::Acquire)
    }

    /// The last cause stays visible until the reader takes a fresh image.
    pub fn preview_pause(&self) -> Option<PreviewPause> {
        match self.0.preview_pause.load(Ordering::Acquire) {
            n if n == PreviewPause::Encoder as u8 => Some(PreviewPause::Encoder),
            n if n == PreviewPause::Deadline as u8 => Some(PreviewPause::Deadline),
            _ => None,
        }
    }

    /// Recording and audio meters continue while the preview is paused.
    pub fn preview_paused(&self) -> bool {
        self.preview_pause().is_some()
    }

    /// Eligible thumbnails skipped specifically for encoder backlog.
    pub fn preview_skips(&self) -> u32 {
        self.0.preview_skips.load(Ordering::Relaxed)
    }

    /// Subset of encoder skips while the queue was below half capacity
    /// but a single active interval already took a full preview period.
    pub fn early_encoder_skips(&self) -> u32 {
        self.0.early_encoder_skips.load(Ordering::Relaxed)
    }

    /// Recording thumbnails skipped or abandoned when the next frame came due.
    pub fn preview_deadline_skips(&self) -> u32 {
        self.0.preview_deadline_skips.load(Ordering::Relaxed)
    }

    /// Eligible updates skipped while the slot was busy or held a readable picture.
    pub fn preview_reader_skips(&self) -> u32 {
        self.0.preview_reader_skips.load(Ordering::Relaxed)
    }

    /// Completed pictures discarded for age, counted once by either producer or reader.
    pub fn expired_previews(&self) -> u32 {
        self.0.expired_previews.load(Ordering::Relaxed)
    }

    /// Inspect a single-threaded replay's published slot before the UI
    /// applies wall-clock expiry. Live reader behavior is tested separately.
    #[cfg(test)]
    pub(crate) fn take_pending_preview(&self) -> Option<PreviewImage> {
        self.0.preview.as_ref()?.lock().unwrap().take()
    }

    /// Packed RGB at PREVIEW_SIZE. A slow reader skips updates.
    pub fn take_preview(&self) -> Option<Vec<u8>> {
        self.take_preview_timed().map(|image| image.rgb)
    }

    /// The worker determines the phase before publishing, independently
    /// of any Start action that arrives while this image is pending.
    pub fn take_preview_timed(&self) -> Option<PreviewImage> {
        match self.poll_preview() {
            PreviewRead::Ready(image) => Some(image),
            PreviewRead::Empty | PreviewRead::Busy => None,
        }
    }

    /// Never wait for the producer. Hidden, stale and unusable slots do not
    /// justify a faster polling interval.
    pub fn poll_preview(&self) -> PreviewRead {
        self.poll_preview_with_clock(Instant::now)
    }

    fn poll_preview_with_clock(&self, now: impl FnOnce() -> Instant) -> PreviewRead {
        use std::sync::TryLockError;
        if !self.preview_enabled() {
            return PreviewRead::Empty;
        }
        let Some(slot) = &self.0.preview else {
            return PreviewRead::Empty;
        };
        let mut pending = match slot.try_lock() {
            Ok(pending) => pending,
            Err(TryLockError::WouldBlock) => return PreviewRead::Busy,
            Err(TryLockError::Poisoned(_)) => return PreviewRead::Empty,
        };
        let Some(image) = pending.take() else {
            return PreviewRead::Empty;
        };
        // A restored window should wait for current media rather than
        // uploading a stale picture from before it was minimized.
        if image.expired_at(now()) {
            self.0.expired_previews.fetch_add(1, Ordering::Relaxed);
            return PreviewRead::Empty;
        }
        // An expired or unread image cannot enable Start. Only a fresh read
        // lets the producer abandon subsequent pre-recording thumbnails.
        self.0.preview_delivered.store(true, Ordering::Relaxed);
        self.0.preview_pause.store(0, Ordering::Release);
        PreviewRead::Ready(image)
    }

    /// Submit the live interval before spending time on optional UI work.
    /// Use the worker's timeline state for this slot. A concurrent Start
    /// must never cause a preview interval to enter the recording. The next
    /// slot may be closer than one nominal frame during clock recovery.
    #[cfg(any(windows, test, all(target_os = "linux", feature = "linux-pipewire")))]
    pub(crate) fn present(
        &self,
        slot: u32,
        frame: (studio_platform::Yuv420Layout, &[u8]),
        received: Instant,
        next_due: Instant,
        waiting: bool,
        submit: impl FnOnce() -> std::io::Result<()>,
    ) -> std::io::Result<Option<crate::preview::Conversion>> {
        if !waiting {
            submit()?;
            self.submitted(slot + 1);
        }
        Ok(self.show_until(slot, frame, received, || Instant::now() >= next_due))
    }

    #[cfg(any(
        windows,
        test,
        all(target_os = "macos", feature = "macos-capture"),
        all(target_os = "linux", feature = "linux-pipewire")
    ))]
    fn pause_preview(&self, reason: PreviewPause) {
        let counter = match reason {
            PreviewPause::Encoder => &self.0.preview_skips,
            PreviewPause::Deadline => &self.0.preview_deadline_skips,
        };
        counter.fetch_add(1, Ordering::Relaxed);
        self.0.preview_pause.store(reason as u8, Ordering::Release);
    }

    #[cfg(any(test, all(target_os = "macos", feature = "macos-capture")))]
    pub(crate) fn show(
        &self,
        slot: u32,
        frame: (studio_platform::Yuv420Layout, &[u8]),
        received: Instant,
        mut elapsed: impl FnMut() -> Duration,
    ) -> Option<crate::preview::Conversion> {
        self.show_until(slot, frame, received, || {
            elapsed().as_nanos() * u128::from(self.mode().fps()) >= 1_000_000_000
        })
    }

    #[cfg(any(
        windows,
        test,
        all(target_os = "macos", feature = "macos-capture"),
        all(target_os = "linux", feature = "linux-pipewire")
    ))]
    fn show_until(
        &self,
        slot: u32,
        frame: (studio_platform::Yuv420Layout, &[u8]),
        received: Instant,
        mut due: impl FnMut() -> bool,
    ) -> Option<crate::preview::Conversion> {
        let fps = self.mode().fps();
        if !self.preview_enabled() || !slot.is_multiple_of(fps / PreviewImage::FPS) {
            return None;
        }
        let Ok(mut image) = self.0.preview.as_ref()?.try_lock() else {
            self.0.preview_reader_skips.fetch_add(1, Ordering::Relaxed);
            return None;
        };
        // A delayed UI may have missed multiple intervals. Never let a
        // picture the reader must reject prevent a fresh conversion.
        if let Some(pending) = image.as_ref() {
            if !pending.expired_at(Instant::now()) {
                self.0.preview_reader_skips.fetch_add(1, Ordering::Relaxed);
                return None;
            }
            *image = None;
            self.0.expired_previews.fetch_add(1, Ordering::Relaxed);
        }
        // Check the worker's submitted count instead of the UI Start
        // flag. Initial preview must still work on a slow machine.
        let recording = self.frames() != 0;
        if due() {
            if recording {
                self.pause_preview(PreviewPause::Deadline);
            }
            return None;
        }
        // Reserve the remaining half of a bounded encoder queue for
        // catching up. The current A/V interval is already submitted.
        if let Some(queue) = self.encoder_backlog().filter(|q| q.waiting > 0) {
            if queue.waiting >= queue.capacity.div_ceil(2) {
                self.pause_preview(PreviewPause::Encoder);
                return None;
            }
            // One long encode or file write can stall a shallow queue.
            // Yield this thumbnail only while the worker is still busy.
            if self
                .active_encoder_time()
                .is_some_and(|elapsed| elapsed >= PreviewImage::INTERVAL)
            {
                self.pause_preview(PreviewPause::Encoder);
                self.0.early_encoder_skips.fetch_add(1, Ordering::Relaxed);
                return None;
            }
        }
        let conversion_started = Instant::now();
        // Both phases service the same audio loop. Keep the first preview
        // usable on slower machines, then give the next slot priority.
        let interruptible = recording || self.0.preview_delivered.load(Ordering::Relaxed);
        let mut convert =
            || crate::preview::thumbnail(self.profile(), frame, || interruptible && due());
        #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
        let (pixels, thread) = if self.0.trace_preview {
            let (pixels, cost) = studio_platform::linux::measure_thread(convert);
            (pixels, Some(cost))
        } else {
            (convert(), None)
        };
        #[cfg(not(all(target_os = "linux", feature = "linux-pipewire")))]
        let pixels = convert();
        let converted = Instant::now();
        let conversion = crate::preview::Conversion {
            #[cfg(any(test, all(target_os = "linux", feature = "linux-pipewire")))]
            elapsed: converted - conversion_started,
            #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
            thread,
        };
        if let Some(rgb) = pixels {
            *image = Some(PreviewImage {
                received,
                recording,
                conversion_started,
                converted,
                rgb,
            });
        } else if recording {
            self.pause_preview(PreviewPause::Deadline);
        }
        Some(conversion)
    }

    /// Linear percentages in system, microphone order. Zero mutes the
    /// source but continues to track its clock and sample coverage.
    pub fn set_volume(&self, percent: [u8; 2]) {
        for (value, attenuation) in percent.into_iter().zip(&self.0.commands.attenuation) {
            attenuation.store(100_u8.saturating_sub(value), Ordering::Relaxed);
        }
    }

    /// Mixed positions with no input from either device before gain or mute.
    pub fn both_missing_frames(&self) -> u64 {
        self.0.both_missing.load(Ordering::Relaxed)
    }

    #[cfg(any(
        windows,
        test,
        all(target_os = "macos", feature = "macos-capture"),
        all(target_os = "linux", feature = "linux-pipewire")
    ))]
    pub(crate) fn add_both_missing(&self, frames: usize, origin: u64, gap: std::ops::Range<u64>) {
        Self::publish_gap(
            &self.0.longest_shared_gap,
            Some(gap.start),
            origin,
            gap.end - gap.start,
        );
        self.0
            .both_missing
            .fetch_add(frames as u64, Ordering::Relaxed);
    }

    /// Trailing 48 kHz frames with at least one input missing, before gain.
    /// This can span a switch between devices even if one is muted.
    pub fn current_incomplete_frames(&self) -> u64 {
        self.0.current_incomplete.load(Ordering::Relaxed)
    }

    /// First longest stretch of missing data on one or both inputs, relative
    /// to mix start. Read after the recording worker exits for the final range.
    pub fn longest_incomplete_gap(&self) -> Option<std::ops::Range<u64>> {
        Self::gap_range(&self.0.longest_incomplete)
    }

    #[cfg(any(
        windows,
        test,
        all(target_os = "macos", feature = "macos-capture"),
        all(target_os = "linux", feature = "linux-pipewire")
    ))]
    pub(crate) fn record_incomplete(
        &self,
        origin: u64,
        end: u64,
        gaps: &studio_core::audio::SharedGaps,
    ) {
        self.0.mixed_frames.store(end, Ordering::Relaxed);
        self.0
            .current_incomplete
            .store(gaps.current_incomplete_frames(), Ordering::Relaxed);
        if let Some(gap) = gaps.longest_incomplete() {
            Self::publish_gap(
                &self.0.longest_incomplete,
                Some(gap.start),
                origin,
                gap.end - gap.start,
            );
        }
    }

    /// Nonblocking. The UI may keep its previous complete snapshot on contention.
    pub fn preview_loss(&self) -> Option<PreviewLoss> {
        if !self.waiting() {
            return None;
        }
        self.0.preview_loss.try_lock().ok().map(|value| *value)
    }

    #[cfg(any(
        windows,
        test,
        all(target_os = "macos", feature = "macos-capture"),
        all(target_os = "linux", feature = "linux-pipewire")
    ))]
    pub(crate) fn publish_preview_loss(
        &self,
        through: u64,
        complete: [PreviewRun; 2],
        joint: PreviewRun,
        breakdown: [studio_core::audio::GapBreakdown; 2],
        initial: &mut Option<PreviewGapCounts>,
    ) {
        // Freeze in mixer-owned storage even when the UI holds the slot
        // during this exact block. A later publication carries it forward.
        if through == PreviewLoss::FIRST_THREE_SECONDS && self.waiting() && initial.is_none() {
            *initial = Some(PreviewGapCounts {
                missing: self.missing_audio_frames(),
                both: self.both_missing_frames(),
            });
        }
        // Only the mixer updates these counters. Publish after both inputs
        // and their intersection, never waiting for a reader or allocating.
        if self.waiting()
            && let Ok(mut value) = self.0.preview_loss.try_lock()
        {
            *value = PreviewLoss {
                through,
                missing: self.missing_audio_frames(),
                both: self.both_missing_frames(),
                recent: self.recent_audio_loss(),
                complete,
                joint,
                longest_input: self
                    .longest_audio_gaps()
                    .map(|gap| gap.map(|range| (range.start, range.end))),
                longest_shared: self.longest_shared_gap().map(|gap| PreviewSharedGap {
                    start: gap.start,
                    end: gap.end,
                    inputs: breakdown,
                }),
                first_three_seconds: *initial,
            };
        }
    }

    /// Pre-gain system and microphone losses in the last second of mixed
    /// audio. Read each endpoint's frame and interval counts atomically.
    pub fn recent_audio_loss(&self) -> [RecentLoss; 2] {
        self.0.recent_loss.each_ref().map(|slot| {
            let packed = slot.load(Ordering::Relaxed);
            RecentLoss {
                frames: packed as u16,
                runs: (packed >> 16) as u16,
            }
        })
    }

    /// First trailing second with the highest missing frame count among
    /// windows touching at least two gaps. Startup windows can be shorter.
    /// Each snapshot spans at most 48,000 frames and survives recovery.
    pub fn peak_audio_dropouts(&self) -> [Option<DropoutWindow>; 2] {
        self.0.peak_dropouts.each_ref().map(|slot| {
            let packed = slot.load(Ordering::Relaxed);
            let end = packed >> 32;
            (end != 0).then(|| DropoutWindow {
                range: end.saturating_sub(u64::from(RecentLoss::WINDOW_FRAMES))..end,
                loss: RecentLoss {
                    frames: packed as u16,
                    runs: (packed >> 16) as u16,
                },
            })
        })
    }

    #[cfg(any(
        windows,
        test,
        all(target_os = "macos", feature = "macos-capture"),
        all(target_os = "linux", feature = "linux-pipewire")
    ))]
    pub(crate) fn record_recent_loss(&self, index: usize, recent: RecentLoss, end: u64) {
        let packed = (u32::from(recent.runs) << 16) | u32::from(recent.frames);
        self.0.recent_loss[index].store(packed, Ordering::Relaxed);
        // One mixer writes each endpoint. Keep the first tie and publish the
        // exclusive end and both counts together, even for long recordings.
        let peak = &self.0.peak_dropouts[index];
        if recent.runs >= 2
            && recent.frames > peak.load(Ordering::Relaxed) as u16
            && let Ok(end) = u32::try_from(end)
        {
            peak.store(
                (u64::from(end) << 32) | u64::from(packed),
                Ordering::Relaxed,
            );
        }
    }

    /// Whether this timeline has mixed any system samples, even silent or muted ones.
    #[cfg(windows)]
    pub fn system_audio_seen(&self) -> bool {
        self.0.system_audio_seen.load(Ordering::Relaxed)
    }

    /// Read after joining a saved Windows take. A silent or muted packet
    /// still counts as received. Never infer a device failure from silence.
    #[cfg(windows)]
    pub fn playback_notice(&self) -> Option<&'static str> {
        let saved = self.published_mix_range()?;
        if saved.is_empty() || self.system_audio_seen() || self.missing_audio_frames()[0] < saved.end
        {
            return None;
        }
        Some(
            "No system audio reached the mix. This can happen when nothing is playing. If you expected sound, check the default Windows playback device.",
        )
    }

    /// Current uninterrupted loss at the last mixed sample, in 48 kHz
    /// frames before gain. Zero means the gap has ended or never started.
    pub fn current_audio_gaps(&self) -> [u64; 2] {
        self.0
            .current_gap
            .each_ref()
            .map(|v| v.load(Ordering::Relaxed))
    }

    /// First longest missing interval per input, in 48 kHz stereo frames
    /// relative to the first mixed block. A range ends just after the loss.
    /// Return None for no loss or a range beyond our compact representation.
    pub fn longest_audio_gaps(&self) -> [Option<std::ops::Range<u64>>; 2] {
        self.0.longest_gap.each_ref().map(Self::gap_range)
    }

    /// First longest interval missing from both inputs at the same time,
    /// relative to the first mixed block, regardless of mute or signal level.
    pub fn longest_shared_gap(&self) -> Option<std::ops::Range<u64>> {
        Self::gap_range(&self.0.longest_shared_gap)
    }

    fn gap_range(slot: &AtomicU64) -> Option<std::ops::Range<u64>> {
        let packed = slot.load(Ordering::Relaxed);
        let start = packed >> 32;
        let len = packed & u64::from(u32::MAX);
        (len != 0).then_some(start..start + len)
    }

    #[cfg(any(
        windows,
        test,
        all(target_os = "macos", feature = "macos-capture"),
        all(target_os = "linux", feature = "linux-pipewire")
    ))]
    fn publish_gap(slot: &AtomicU64, start: Option<u64>, origin: u64, length: u64) {
        // One atomic snapshot. Both numbers fit for eight hours at 48 kHz.
        let start = start
            .and_then(|s| s.checked_sub(origin))
            .and_then(|s| u32::try_from(s).ok());
        let packed = start
            .zip(u32::try_from(length).ok())
            .map_or(0, |(start, length)| {
                (u64::from(start) << 32) | u64::from(length)
            });
        slot.store(packed, Ordering::Relaxed);
    }

    /// Missing stereo frames at 48 kHz in system, microphone order. These
    /// totals cover mixed blocks, including at most one block of lookahead.
    /// The worker clears preview totals when it starts a new timeline.
    pub fn missing_audio_frames(&self) -> [u64; 2] {
        self.0
            .missing
            .each_ref()
            .map(|value| value.load(Ordering::Relaxed))
    }

    #[cfg(any(
        windows,
        test,
        all(target_os = "macos", feature = "macos-capture"),
        all(target_os = "linux", feature = "linux-pipewire")
    ))]
    pub(crate) fn audio_coverage(
        &self,
        index: usize,
        received: usize,
        origin: u64,
        gaps: &studio_core::audio::GapStats,
    ) {
        #[cfg(windows)]
        if index == 0 && received > 0 && !self.system_audio_seen() {
            self.0.system_audio_seen.store(true, Ordering::Relaxed);
        }
        self.0.current_gap[index].store(gaps.current_frames, Ordering::Relaxed);
        let missing = studio_core::audio::FRAMES - received;
        if missing > 0 {
            Self::publish_gap(
                &self.0.longest_gap[index],
                gaps.longest_start,
                origin,
                gaps.longest_frames,
            );
            self.0.missing[index].fetch_add(missing as u64, Ordering::Relaxed);
        }
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub fn probe_mix_length(&self) -> u64 {
        self.0.mixed_frames.load(Ordering::Relaxed)
    }

    // A Rust slice cannot contain 2^63 stereo frames. Publish the size
    // and a sticky change flag together, only when the worker sees a new size.
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    const VARIABLE_PACKET: u64 = 1 << 63;

    /// Read size and change flag together for each input. The inputs
    /// themselves are sampled independently. A zero size is unavailable.
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub fn input_packet_lengths(&self) -> [Option<InputPacketLength>; 2] {
        self.0.packet_frames.each_ref().map(|slot| {
            let value = slot.load(Ordering::Relaxed);
            let latest = value & !Self::VARIABLE_PACKET;
            (latest != 0).then_some(InputPacketLength {
                latest,
                fixed: value & Self::VARIABLE_PACKET == 0,
            })
        })
    }

    /// Most recent raw PipeWire packet size in 48 kHz stereo frames per
    /// input (system, microphone). Independent observations, not latency
    /// estimates or proof that the mixer used these samples.
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub fn latest_input_packet_frames(&self) -> [Option<u64>; 2] {
        self.input_packet_lengths().map(|item| item.map(|v| v.latest))
    }

    /// Raw packet size if every observed delivery on this input has had
    /// that size since the last timeline reset. Each input is independent.
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub fn fixed_input_packet_frames(&self) -> [Option<u64>; 2] {
        self.input_packet_lengths()
            .map(|item| item.filter(|v| v.fixed).map(|v| v.latest))
    }

    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub(crate) fn input_packet_frames(&self, index: usize, frames: u64) {
        // Only the capture worker writes this value and resets its timeline.
        let slot = &self.0.packet_frames[index];
        let old = slot.load(Ordering::Relaxed);
        let value = if frames == 0 || (old != 0 && old != frames) {
            frames | Self::VARIABLE_PACKET
        } else {
            frames
        };
        slot.store(value, Ordering::Relaxed);
    }

    /// Read after the worker has joined. A finalized mix alone does not
    /// establish that the encoder and file publication succeeded.
    pub fn input_diagnostics(&self) -> Option<[InputDiagnostics; 2]> {
        Some(self.0.diagnostics.lock().ok()?.as_ref()?.inputs)
    }

    /// Read after join. Both inputs had a hole at the same mix position.
    /// The mix may extend beyond the published video.
    pub fn shared_buffer_holes(&self) -> Option<u64> {
        Some(
            self.0
                .diagnostics
                .lock()
                .ok()?
                .as_ref()?
                .shared_reads
                .holes
                .holes,
        )
    }

    /// Describe positions missing on both inputs before gain. This is the
    /// entire joined mix, including any samples beyond the published cut.
    pub fn shared_read_summary(&self) -> Option<String> {
        use std::fmt::Write;
        let total = self.both_missing_frames();
        let missing = self.missing_audio_frames();
        if total == 0 || total > missing[0].min(missing[1]) {
            return None;
        }
        let (matrix, limits) = {
            let lock = self.0.diagnostics.lock().ok()?;
            let data = lock.as_ref()?;
            (
                data.shared_reads,
                data.inputs.each_ref().map(|input| input.gaps),
            )
        };
        if matrix.holes.holes == total {
            return None;
        }
        let counts = |row: studio_core::audio::GapBreakdown| [row.expired, row.holes, row.underrun];
        let rows = [matrix.expired, matrix.holes, matrix.underrun].map(counts);
        let mut available = limits.map(counts);
        for (input, expected) in available.iter().zip(missing) {
            if input.iter().copied().try_fold(0u64, u64::checked_add)? != expected {
                return None;
            }
        }
        let labels = ["expired", "buffer gap", "waiting for input"];
        let mut text =
            format!("Both inputs missing at mix time  ·  {total} stereo frames before volume");
        let mut remaining = total;
        for (i, row) in rows.into_iter().enumerate() {
            for (j, n) in row.into_iter().enumerate() {
                remaining = remaining.checked_sub(n)?;
                available[0][i] = available[0][i].checked_sub(n)?;
                available[1][j] = available[1][j].checked_sub(n)?;
                if n == 0 {
                    continue;
                }
                let unit = if n == 1 { "frame" } else { "frames" };
                let (left, right) = (labels[i], labels[j]);
                if i == j {
                    let state = [
                        "Both expired",
                        "Both had buffer gaps",
                        "Both waiting for input",
                    ][i];
                    write!(text, "\n{state}  ·  {n} {unit}").unwrap();
                } else {
                    write!(
                        text,
                        "\nSystem audio {left}, microphone {right}  ·  {n} {unit}"
                    )
                    .unwrap();
                }
            }
        }
        (remaining == 0).then_some(text)
    }

    #[cfg(any(
        windows,
        test,
        all(target_os = "macos", feature = "macos-capture"),
        all(target_os = "linux", feature = "linux-pipewire")
    ))]
    pub(crate) fn finish_audio(
        &self,
        inputs: &[studio_core::audio::ClockedInput; 2],
        timing: Option<[InputTiming; 2]>,
        activity: [InputActivity; 2],
        intervals: IntervalLoss,
        gaps: &studio_core::audio::SharedGaps,
    ) {
        let snapshot = std::array::from_fn(|i| {
            let input = &inputs[i];
            let gaps = input.gaps();
            InputDiagnostics {
                activity: activity[i],
                before_gap_zeros: input.before_gap_zeros(),
                timing: timing.map(|pair| pair[i]),
                gaps: studio_core::audio::GapBreakdown {
                    expired: gaps.expired,
                    holes: gaps.holes,
                    underrun: gaps.underrun,
                },
                late: input.late_frames(),
                clock: input.rate_stats(),
            }
        });
        if let Ok(mut diagnostics) = self.0.diagnostics.lock() {
            *diagnostics = Some(FinishedAudio {
                shared_reads: gaps.totals(),
                intervals,
                inputs: snapshot,
                interruptions: gaps.interruptions(),
                longest_wait: gaps.longest_confirmed_wait_detail(),
            });
        }
    }

    #[cfg(any(
        windows,
        test,
        all(target_os = "macos", feature = "macos-capture"),
        all(target_os = "linux", feature = "linux-pipewire")
    ))]
    pub(crate) fn reset_audio(&self) {
        #[cfg(windows)]
        self.0.system_audio_seen.store(false, Ordering::Relaxed);
        #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
        for value in &self.0.packet_frames {
            value.store(0, Ordering::Relaxed);
        }
        if let Ok(mut diagnostics) = self.0.diagnostics.lock() {
            *diagnostics = None;
        }
        if let Ok(mut snapshot) = self.0.preview_loss.lock() {
            *snapshot = PreviewLoss::default();
        }
        self.0.both_missing.store(0, Ordering::Relaxed);
        self.0.longest_shared_gap.store(0, Ordering::Relaxed);
        self.0.current_incomplete.store(0, Ordering::Relaxed);
        self.0.longest_incomplete.store(0, Ordering::Relaxed);
        self.0.mixed_frames.store(0, Ordering::Relaxed);
        self.0.mix_preroll.store(0, Ordering::Relaxed);
        for value in &self.0.longest_gap {
            value.store(0, Ordering::Relaxed);
        }
        for value in &self.0.peak_dropouts {
            value.store(0, Ordering::Relaxed);
        }
        for value in &self.0.recent_loss {
            value.store(0, Ordering::Relaxed);
        }
        for value in &self.0.current_gap {
            value.store(0, Ordering::Relaxed);
        }
        for value in &self.0.missing {
            value.store(0, Ordering::Relaxed);
        }
        for value in &self.0.silent {
            value.store(false, Ordering::Relaxed);
        }
        self.0.clip_hold.store(0, Ordering::Relaxed);
        self.0.first_clip.store(0, Ordering::Relaxed);
        self.0.clipped_frames.store(0, Ordering::Relaxed);
        self.take_peaks();
        for rms in &self.0.rms {
            rms.store(0, Ordering::Relaxed);
        }
    }

    /// An enabled input has supplied three seconds of complete silent PCM.
    pub fn silent_inputs(&self) -> [bool; 2] {
        self.0
            .silent
            .each_ref()
            .map(|value| value.load(Ordering::Relaxed))
    }

    #[cfg(any(
        windows,
        test,
        all(target_os = "macos", feature = "macos-capture"),
        all(target_os = "linux", feature = "linux-pipewire")
    ))]
    pub(crate) fn set_silent(&self, index: usize, silent: bool) {
        self.0.silent[index].store(silent, Ordering::Relaxed);
    }

    /// Did the master limiter clip a sample in the last second of mixed audio?
    pub fn mix_clipped(&self) -> bool {
        self.0.clip_hold.load(Ordering::Relaxed) != 0
    }

    /// Stereo frames clipped in accepted intervals, relative to the first
    /// submitted PCM frame. Only a successfully saved take confirms publication.
    pub fn submitted_clipping(&self) -> Option<studio_core::audio::Clipping> {
        let frames = self.0.clipped_frames.load(Ordering::Acquire);
        (frames != 0).then(|| studio_core::audio::Clipping {
            first: self.0.first_clip.load(Ordering::Relaxed),
            frames,
        })
    }

    #[cfg(any(
        windows,
        test,
        all(target_os = "macos", feature = "macos-capture"),
        all(target_os = "linux", feature = "linux-pipewire")
    ))]
    pub(crate) fn accept_audio(&self, slot: u32, clipping: Option<studio_core::audio::Clipping>) {
        let Some(clipping) = clipping else { return };
        // The playout thread is the sole writer. Publish the offset before the count.
        let previous = self.0.clipped_frames.load(Ordering::Relaxed);
        if previous == 0 {
            let start = u64::from(slot) * u64::from(self.mode().ticks_per_frame());
            self.0
                .first_clip
                .store(start + clipping.first, Ordering::Relaxed);
        }
        self.0
            .clipped_frames
            .store(previous + clipping.frames, Ordering::Release);
    }

    #[cfg(any(
        windows,
        test,
        all(target_os = "macos", feature = "macos-capture"),
        all(target_os = "linux", feature = "linux-pipewire")
    ))]
    pub(crate) fn meter_master(&self, peak: f32) {
        // Only the mixer writes this counter. UI polling never consumes a transient.
        let remaining = self.0.clip_hold.load(Ordering::Relaxed);
        if peak > 1.0 {
            self.0.clip_hold.store(100, Ordering::Relaxed);
        } else if remaining != 0 {
            self.0.clip_hold.store(remaining - 1, Ordering::Relaxed);
        }
    }

    /// Post-gain stereo RMS for each source's most recent 10 ms mixer block.
    pub fn rms(&self) -> [f32; 2] {
        self.0
            .rms
            .each_ref()
            .map(|r| f32::from_bits(r.load(Ordering::Relaxed)))
    }

    /// Read and reset the peak reached on each input since the last call.
    pub fn take_peaks(&self) -> [f32; 2] {
        self.0
            .peaks
            .each_ref()
            .map(|p| f32::from_bits(p.swap(0, Ordering::Relaxed)))
    }

    #[cfg(any(
        windows,
        test,
        all(target_os = "macos", feature = "macos-capture"),
        all(target_os = "linux", feature = "linux-pipewire")
    ))]
    pub(crate) fn gain(&self, index: usize) -> f32 {
        f32::from(100 - self.0.commands.attenuation[index].load(Ordering::Relaxed)) / 100.0
    }

    #[cfg(any(
        windows,
        test,
        all(target_os = "macos", feature = "macos-capture"),
        all(target_os = "linux", feature = "linux-pipewire")
    ))]
    pub(crate) fn meter(&self, index: usize, levels: studio_core::audio::Levels) {
        let studio_core::audio::Levels { peak, rms } = levels;
        self.0.rms[index].store(rms.to_bits(), Ordering::Relaxed);
        // Finite nonnegative IEEE floats retain their order as unsigned bits.
        if peak.is_finite() && peak > 0.0 {
            self.0.peaks[index].fetch_max(peak.to_bits(), Ordering::Relaxed);
        }
    }

    /// Number of complete picture intervals handed to the encoder.
    pub fn frames(&self) -> u32 {
        self.0.frames.load(Ordering::Acquire)
    }

    #[cfg(any(
        windows,
        test,
        all(target_os = "macos", feature = "macos-capture"),
        all(target_os = "linux", feature = "linux-pipewire")
    ))]
    pub(crate) fn submitted(&self, frames: u32) {
        self.0.frames.store(frames, Ordering::Release);
    }

    pub fn stop_requested(&self) -> bool {
        self.0.commands.stop.get().is_some()
    }

    #[cfg(any(
        windows,
        test,
        all(target_os = "macos", feature = "macos-capture"),
        all(target_os = "linux", feature = "linux-pipewire")
    ))]
    pub(crate) fn stopping(&self, frames: u32) -> bool {
        self.stopping_at(frames, self.mode())
    }

    #[cfg(any(
        windows,
        test,
        all(target_os = "macos", feature = "macos-capture"),
        all(target_os = "linux", feature = "linux-pipewire")
    ))]
    pub(crate) fn stopping_at(
        &self,
        frames: u32,
        mode: studio_core::recording::RecordingMode,
    ) -> bool {
        (u64::from(frames) * u64::from(mode.ticks_per_frame()))
            .is_multiple_of(studio_core::audio::FRAMES as u64)
            && self.stop_requested()
    }

    pub fn stop(&self) {
        self.0.commands.stop.get_or_init(Instant::now);
    }
}

#[cfg(any(
    test,
    windows,
    all(
        target_os = "linux",
        feature = "linux-codecs",
        feature = "linux-pipewire"
    ),
    all(
        target_os = "macos",
        feature = "macos-codecs",
        feature = "macos-capture"
    )
))]
impl Control {
    pub(crate) fn track_publication(&self, progress: RecordingProgress) -> std::io::Result<()> {
        self.0.publication.set(progress).map_err(|_| {
            std::io::Error::new(
                std::io::ErrorKind::InvalidInput,
                "Expected a fresh recording control.",
            )
        })
    }

    pub(crate) fn encoder_ready(&self, encoder: RecordingEncoder) -> std::io::Result<()> {
        #[cfg(all(
            target_os = "linux",
            feature = "linux-codecs",
            feature = "linux-pipewire"
        ))]
        {
            let actual = match encoder {
                RecordingEncoder::LinuxHardware { factory, .. } => Some(factory),
                _ => None,
            };
            if actual != self.required_backend().map(|backend| backend.factory()) {
                return Err(std::io::Error::new(
                    std::io::ErrorKind::InvalidData,
                    "Prepared encoder does not match the requested Linux backend.",
                ));
            }
        }
        self.0.encoder.set(encoder).map_err(|_| {
            std::io::Error::new(
                std::io::ErrorKind::InvalidInput,
                "Encoder already registered for this recording.",
            )
        })
    }
}

#[cfg(test)]
use studio_platform::Yuv420Layout::Nv12;

#[cfg(all(
    target_os = "linux",
    feature = "linux-codecs",
    feature = "linux-pipewire"
))]
#[test]
fn stopping_an_edited_retry_waits_for_the_last_publication() {
    use std::{fs, num::NonZeroU32};
    use studio_media::codec::Track;

    for mode in crate::RecordingMode::ALL {
        let step = mode.ticks_per_frame();
        let submitted = mode.fps() + 6;
        let frames = submitted + mode.fps() / 30;
        let cut = mode.fps() + 3;
        for (rotate, collision) in [(false, false), (true, false), (true, true)] {
            let root = tempfile::tempdir().unwrap();
            let path = root.path().join(mode.name());
            let last = path.join("00002.mp4");
            let first = Control(Arc::new(Shared {
                mode,
                ..Default::default()
            }))
            .with_linux_aac_edits()
            .unwrap();
            let retry = first.next_attempt();
            let result =
                crate::record_with_progress(&path, NonZeroU32::MIN, &retry, |mut session| {
                    session.header(&[0, 0, 1, 0x67, 66, 0, 31, 0, 0, 1, 0x68, 0x80])?;
                    let mut audio = 0;
                    // Hold audio at one second. Even a queued late IDR cannot
                    // publish a cut until the encoder drains the missing AAC.
                    for i in 0..frames {
                        let idr = i == 0 || (rotate && i == cut);
                        let data = vec![0, 0, 1, if idr { 0x65 } else { 0x41 }, 1];
                        session.push(Track::Video, i64::from(i * step), data)?;
                        while audio < ((i + 1) * step).min(48_000) {
                            session.push(Track::Audio, i64::from(audio), vec![1])?;
                            audio += 1024;
                        }
                    }
                    retry.submitted(submitted);
                    first.stop();
                    assert!(retry.stopping_at(submitted, mode));
                    assert_eq!(retry.completed_segments(), 0);
                    assert_eq!(retry.linux_aac_edit_report(), None);
                    assert_eq!(retry.stop_to_finalization(), None);
                    while audio < frames * step {
                        session.push(Track::Audio, i64::from(audio), vec![1])?;
                        audio += 1024;
                    }
                    assert_eq!(retry.completed_segments(), u32::from(rotate));
                    assert_eq!(retry.stop_to_finalization(), None);
                    if collision {
                        fs::write(&last, b"existing")?;
                    }
                    session.finish(frames)
                });
            let count = if rotate && !collision { 2 } else { 1 };
            if collision {
                let kind = result.unwrap_err().kind();
                assert_eq!(kind, std::io::ErrorKind::AlreadyExists);
                assert_eq!(fs::read(&last).unwrap(), b"existing");
                assert!(path.join("00002.partial.mp4").is_file());
                assert_eq!(retry.stop_to_finalization(), None);
            } else {
                assert_eq!(result.unwrap(), count);
                assert!(retry.stop_to_finalization().is_some());
                assert_eq!(last.exists(), rotate);
                assert!(!path.join("00002.partial.mp4").exists());
            }
            assert!(path.join("00001.mp4").is_file());
            assert_eq!(first.stop_to_finalization(), None);
            assert_eq!(first.completed_segments(), 0);
            assert_eq!(retry.completed_segments(), count);
            let total = if collision { cut } else { frames } * step;
            let tail = total - if count == 2 { cut * step } else { 0 };
            let saved = retry.published_submission_frames();
            assert_eq!(saved, Some(u64::from(total - 1600)));
            let report = retry.linux_aac_edit_report().unwrap();
            assert!(report.starts_with(&format!("Linux AAC edits: {total} stereo frames ")));
            assert!(report.contains(&format!("Last file {count:05}.mp4 presents {tail} frames.")));
            let start = if count == 2 {
                3072 - ((cut * step).next_multiple_of(1024) - cut * step)
            } else {
                0
            };
            let end = start + tail;
            let window = format!("keep frames {start}..{end} (zero-based, end excluded)");
            assert!(report.contains(&window));
        }
    }
}

#[cfg(all(
    target_os = "linux",
    feature = "linux-codecs",
    feature = "linux-pipewire"
))]
#[test]
fn edited_retry_reports_only_its_own_presented_audio() {
    use std::num::NonZeroU32;
    use studio_media::codec::Track;

    let root = tempfile::tempdir().unwrap();
    for mode in crate::RecordingMode::ALL {
        let first = Control(Arc::new(Shared {
            mode,
            ..Default::default()
        }))
        .with_linux_aac_edits()
        .unwrap();
        let retry = first.next_attempt();
        assert_eq!(retry.linux_aac_edit_report(), None);
        let step = i64::from(mode.ticks_per_frame());
        let frames = mode.fps() + mode.fps() / 30;
        let segments = crate::record_with_progress(
            &root.path().join(mode.name()),
            NonZeroU32::MIN,
            &retry,
            |mut session| {
                session.header(&[0, 0, 1, 0x67, 66, 0, 31, 0, 0, 1, 0x68, 0x80])?;
                let mut audio = 0;
                for i in 0..frames {
                    let pts = i64::from(i) * step;
                    session.push(Track::Video, pts, vec![0, 0, 1, 0x65, 1])?;
                    while audio < pts + step {
                        session.push(Track::Audio, audio, vec![1])?;
                        audio += 1024;
                    }
                }
                session.finish(frames)
            },
        )
        .unwrap();
        assert_eq!(segments, 2);
        assert_eq!(first.linux_aac_edit_report(), None);
        assert_eq!(
            retry.linux_aac_edit_report().as_deref(),
            Some(
                "Linux AAC edits: 49600 stereo frames at 48000 Hz including lead-in. Last file 00002.mp4 presents 1600 frames. For a full AAC decode without edits, keep frames 2944..4544 (zero-based, end excluded). Use a player that supports MP4 edit lists."
            )
        );
    }
}

#[test]
fn published_gap_follows_the_aac_cut_and_ignores_unsaved_samples() {
    use std::num::NonZeroU32;
    use studio_core::recording::{RecordingMode, RecordingSession};
    use studio_media::codec::Track;

    let root = tempfile::tempdir().unwrap();
    for mode in [RecordingMode::Hd30, RecordingMode::Hd60] {
        let control = Control(Arc::new(Shared {
            mode,
            ..Default::default()
        }));
        let mut session =
            RecordingSession::with_profile(&root.path().join(mode.name()), NonZeroU32::MIN, mode)
                .unwrap();
        assert_eq!(control.published_submission_frames(), None);
        control.track_publication(session.progress()).unwrap();
        assert_eq!(control.published_submission_frames(), None);
        let submitted = mode.fps() + 3 - crate::recording_lead_frames(mode);
        control.submitted(submitted);
        assert_eq!(control.published_submission_frames(), Some(0));
        session
            .header(&[0, 0, 1, 0x67, 66, 0, 31, 0, 0, 1, 0x68, 0x80])
            .unwrap();
        let lead = if cfg!(target_os = "linux") { 1600 } else { 0 };
        let gap = |start, len| {
            Control::publish_gap(&control.0.longest_incomplete, Some(start), 0, len);
            control.published_input_gap()
        };
        assert_eq!(gap(0, 1), None);
        let step = i64::from(mode.ticks_per_frame());
        let mut audio = 0;
        for i in 0..mode.fps() + 3 {
            let pts = i64::from(i) * step;
            session
                .push(Track::Video, pts, vec![0, 0, 1, 0x65, 1])
                .unwrap();
            while audio < pts + step {
                session.push(Track::Audio, audio, vec![1]).unwrap();
                audio += 1024;
            }
        }
        assert_eq!(control.completed_segments(), 1);
        assert_eq!(control.published_submission_frames(), Some(48000 - lead));
        let stable = |start| {
            let mut text = String::new();
            control.append_stable_return(&mut text, start, 60_000);
            text
        };
        let partial = stable(47999 - lead);
        assert!(partial.contains("1 in published MP4s, 479 outside"));
        assert!(partial.ends_with("00001.mp4 frame 47999 to 00001.mp4 frame 48000 (end excluded)"));
        assert!(stable(48000 - lead).ends_with("0 in published MP4s, 480 outside"));
        assert!(stable(59_521).is_empty());
        assert_eq!(gap(48000 - lead, 128), None);
        assert_eq!(gap(47999 - lead, 200).unwrap().frames, 1);
        assert_eq!(session.finish(mode.fps() + 3).unwrap(), 2);
        let span = gap(48127 - lead, 2).unwrap();
        assert_eq!(
            (span.first.get(), span.start, span.last.get(), span.end),
            (1, 48127, 2, 1)
        );
        control.set_mix_preroll(120);
        assert!(stable(0).contains("360 in published MP4s, 120 outside"));
        let crossing = stable(120 + 48127 - lead);
        assert!(crossing.contains("480 in published MP4s, 0 outside"));
        assert!(crossing.contains("00001.mp4 frame 48127 to 00002.mp4 frame 479 (end excluded)"));
        #[cfg(all(
            target_os = "linux",
            feature = "linux-codecs",
            feature = "linux-pipewire"
        ))]
        {
            let second = 120 + 48128 - lead;
            let label = "Standalone AAC playback";
            assert!(!partial.contains(label));
            assert!(!stable(second - 480).contains(label));
            assert!(crossing.contains("covers 479/480 stable return frames"));
            assert!(stable(second).contains("covers 480/480 stable return frames"));
            assert!(stable(second + 1023).contains("covers 1/480 stable return frames"));
            assert!(!stable(second + 1024).contains(label));
        }
        assert_eq!(gap(0, 120), None);
        assert_eq!(
            control.published_submission_frames(),
            Some(u64::from(submitted * mode.ticks_per_frame()))
        );
        assert_eq!(control.next_attempt().published_submission_frames(), None);
        control.submitted(submitted - 1);
        assert_eq!(control.published_submission_frames(), None);
        let trimmed = gap(119, 2).unwrap();
        assert_eq!((trimmed.start, trimmed.frames), (lead, 1));
        assert_eq!(control.next_attempt().published_input_gap(), None);
        control.reset_audio();
        assert_eq!(control.published_input_gap(), None);
    }
}

#[test]
fn only_the_stopped_attempt_measures_a_completed_mp4() {
    use studio_core::recording::RecordingSession;
    use studio_media::codec::Track;

    let root = tempfile::tempdir().unwrap();
    let original = Control::default();
    let retry = original.next_attempt();
    let finish = |control: &Control, name: &str, stop: bool| {
        let mut session = RecordingSession::new(&root.path().join(name)).unwrap();
        control.track_publication(session.progress()).unwrap();
        session
            .header(&[0, 0, 1, 0x67, 66, 0, 31, 0, 0, 1, 0x68, 0x80])
            .unwrap();
        session
            .push(Track::Video, 0, vec![0, 0, 1, 0x65, 1])
            .unwrap();
        for tick in [0, 1024] {
            session.push(Track::Audio, tick, vec![1, 2]).unwrap();
        }
        if stop {
            original.stop();
            assert!(control.stop_requested());
            assert_eq!(control.stop_to_finalization(), None);
        }
        assert_eq!(control.published_video_report(), None);
        assert_eq!(session.finish(1).unwrap(), 1);
        assert_eq!(
            control.published_video_report().as_deref(),
            Some("Published video 720p30 segments=1 duration_ms=33")
        );
    };
    let automatic = Control::default();
    finish(&automatic, "limit", false);
    assert_eq!(automatic.stop_to_finalization(), None);
    finish(&retry, "retry", true);
    let first = *retry.0.commands.stop.get().unwrap();
    let elapsed = retry.stop_to_finalization().unwrap();
    retry.stop();
    assert_eq!(retry.0.commands.stop.get(), Some(&first));
    assert_eq!(retry.stop_to_finalization(), Some(elapsed));
    assert_eq!(original.stop_to_finalization(), None);
    assert_eq!(original.published_video_report(), None);
    assert_eq!(retry.next_attempt().published_video_report(), None);
}

#[test]
fn stop_is_latched_until_the_next_full_audio_block() {
    let control = Control::default();
    assert!(!control.stopping(0));
    assert!(!control.stopping(30));
    control.clone().stop();
    control.stop();
    assert!(control.stopping(0));
    for i in 1..=30 {
        assert_eq!(control.stopping(i), i % 3 == 0);
    }
}

#[test]
fn only_the_current_controller_observes_delivered_frames() {
    let session = Control::default();
    session.clone().submitted(29);
    session.stop();
    let next = Control::default();
    assert_eq!(session.frames(), 29);
    assert_eq!(next.frames(), 0);
    assert!(!next.stop_requested());
}

#[test]
fn preview_keeps_only_one_picture_and_never_waits_for_the_ui() {
    let session = Control::with_preview();
    assert!(session.waiting());
    let mut nv12 = vec![128; 1280 * 720 * 3 / 2];
    nv12[..1280 * 720].fill(16);
    session.show(0, (Nv12, &nv12), Instant::now(), || Duration::ZERO);
    nv12[..1280 * 720].fill(235);
    session.show(1, (Nv12, &nv12), Instant::now(), || Duration::ZERO);
    assert_eq!(session.take_preview().unwrap()[0], 0);
    let guard = session.0.preview.as_ref().unwrap().lock().unwrap();
    session.show(3, (Nv12, &nv12), Instant::now(), || Duration::ZERO);
    drop(guard);
    assert_eq!(session.preview_reader_skips(), 1);
    assert!(session.take_preview().is_none());
    session.show(6, (Nv12, &nv12), Instant::now(), || Duration::ZERO);
    // Empty input would panic if a skipped slot requested conversion.
    session.show(9, (Nv12, &[]), Instant::now(), || Duration::ZERO);
    assert_eq!(session.preview_reader_skips(), 2);
    assert_eq!(session.next_attempt().preview_reader_skips(), 0);
    assert_eq!(session.expired_previews(), 0);
    assert_eq!(session.take_preview().unwrap()[0], 255);
    assert!(session.take_preview().is_none());
    session.clone().start();
    assert!(!session.waiting());
    Control::default().show(0, (Nv12, &[]), Instant::now(), || Duration::ZERO);
}

#[test]
fn thumbnail_clock_matches_the_worker_and_excludes_source_age() {
    let session = Control::with_preview();
    let nv12 = vec![128; session.profile().nv12_bytes()];
    let received = Instant::now() - Duration::from_secs(2);
    let before = Instant::now();
    let conversion = session
        .show(0, (Nv12, &nv12), received, || Duration::ZERO)
        .unwrap();
    let after = Instant::now();
    let image = session.take_preview_timed().unwrap();
    assert!(received < before && before <= image.conversion_started);
    assert!(image.converted <= after);
    assert_eq!(
        image.converted - image.conversion_started,
        conversion.elapsed
    );
    assert_eq!(
        (image.conversion_started - received) + conversion.elapsed + (after - image.converted),
        after - received
    );
}

#[test]
fn pending_preview_retains_the_worker_phase_across_start() {
    let session = Control::with_preview();
    let nv12 = vec![128; session.profile().nv12_bytes()];
    let received = Instant::now() - Duration::from_secs(1);
    session.show(0, (Nv12, &nv12), received, || Duration::ZERO);
    session.start();
    session.submitted(1);
    let image = session.take_preview_timed().unwrap();
    assert!(!image.recording);
    assert_eq!(
        image.next_preview_at() - image.conversion_started,
        Duration::from_millis(100)
    );
    assert_eq!(image.received, received);
    assert!(session.take_preview().is_none());
    session.show(3, (Nv12, &nv12), received, || Duration::ZERO);
    let repeated = session.take_preview_timed().unwrap();
    assert!(repeated.recording);
    assert_eq!(repeated.received, received);
}

#[test]
fn present_respects_the_slot_phase_and_prioritizes_submission() {
    use std::io::{Error, ErrorKind};
    let session = Control::with_preview();
    let nv12 = vec![128; session.profile().nv12_bytes()];
    let due = Instant::now() + Duration::from_secs(2);
    // The UI already requested recording, but this picture belongs to preview.
    session.start();
    session
        .present(0, (Nv12, &nv12), Instant::now(), due, true, || {
            panic!("preview submitted")
        })
        .unwrap();
    assert_eq!(session.frames(), 0);
    assert!(session.take_preview().is_some());
    let error = session
        .present(0, (Nv12, &[]), Instant::now(), due, false, || {
            Err(Error::from(ErrorKind::BrokenPipe))
        })
        .unwrap_err();
    assert_eq!(error.kind(), ErrorKind::BrokenPipe);
    assert_eq!(session.frames(), 0);
    session
        .present(0, (Nv12, &nv12), Instant::now(), due, false, || {
            assert!(session.take_preview().is_none());
            assert_eq!(session.frames(), 0);
            Ok(())
        })
        .unwrap();
    assert_eq!(session.frames(), 1);
    assert!(session.take_preview().is_some());
    session
        .present(
            3,
            (Nv12, &[]),
            Instant::now(),
            Instant::now() - Duration::from_millis(34),
            false,
            || Ok(()),
        )
        .unwrap();
    assert_eq!(session.frames(), 4);
    assert!(session.take_preview().is_none());
}

#[cfg(test)]
fn read_preview_at_age(ui: &Control, age: Duration) -> PreviewRead {
    let start =
        ui.0.preview
            .as_ref()
            .unwrap()
            .lock()
            .unwrap()
            .as_ref()
            .unwrap()
            .conversion_started;
    ui.poll_preview_with_clock(|| start + age)
}

#[test]
fn an_unread_expired_thumbnail_is_replaced_before_the_ui_polls_again() {
    let control = Control::with_preview();
    let ui = control.clone();
    let mut nv12 = vec![128; control.profile().nv12_bytes()];
    nv12[..1280 * 720].fill(235);
    // Exercise the reader at a known age regardless of how long the host
    // took to convert the test frame or schedule this thread.
    let expire = || {
        *control.0.preview.as_ref().unwrap().lock().unwrap() = Some(PreviewImage {
            received: Instant::now(),
            recording: false,
            conversion_started: Instant::now() - Duration::from_secs(1),
            converted: Instant::now() - Duration::from_secs(1),
            rgb: vec![0; 3],
        });
    };

    expire();
    assert!(
        control
            .show(1, (Nv12, &[]), Instant::now(), || Duration::ZERO)
            .is_none()
    );
    assert_eq!(ui.expired_previews(), 0);
    assert!(
        control
            .show(3, (Nv12, &nv12), Instant::now(), || Duration::ZERO)
            .is_some()
    );
    let PreviewRead::Ready(replacement) = read_preview_at_age(&ui, Control::PREVIEW_MAX_AGE) else {
        panic!("replacement must remain readable through the age limit");
    };
    assert_eq!(replacement.rgb[0], 255);
    assert_eq!(ui.expired_previews(), 1);
    assert_eq!(ui.preview_reader_skips(), 0);

    // Discard before checking recording deadlines. Expiry describes an
    // earlier picture, not why the current conversion was skipped.
    control.start();
    control.submitted(1);
    expire();
    control.show(6, (Nv12, &[]), Instant::now(), || Duration::from_millis(34));
    assert_eq!(ui.preview_pause(), Some(PreviewPause::Deadline));
    assert_eq!(ui.preview_deadline_skips(), 1);
    assert_eq!(ui.expired_previews(), 2);
    assert!(ui.take_preview().is_none());
    assert_eq!(ui.expired_previews(), 2);

    expire();
    assert!(matches!(
        read_preview_at_age(&ui, Control::PREVIEW_MAX_AGE + Duration::from_nanos(1)),
        PreviewRead::Empty
    ));
    assert_eq!(ui.expired_previews(), 3);
    assert!(ui.preview_paused());
    control.show(9, (Nv12, &nv12), Instant::now(), || Duration::ZERO);
    assert!(matches!(
        read_preview_at_age(&ui, Duration::ZERO),
        PreviewRead::Ready(_)
    ));
    assert!(!ui.preview_paused());
    assert_eq!(control.next_attempt().expired_previews(), 0);
}

#[test]
fn preview_polling_only_reports_contention_for_a_visible_live_slot() {
    let control = Control::with_preview();
    assert!(matches!(
        Control::default().poll_preview(),
        PreviewRead::Empty
    ));
    assert!(matches!(control.poll_preview(), PreviewRead::Empty));
    let guard = control.0.preview.as_ref().unwrap().lock().unwrap();
    assert!(matches!(control.poll_preview(), PreviewRead::Busy));
    assert!(control.take_preview_timed().is_none());
    control.set_preview_visible(false);
    assert!(matches!(control.poll_preview(), PreviewRead::Empty));
    drop(guard);
    control.set_preview_visible(true);
    let pixels = vec![128; 1280 * 720 * 3 / 2];
    control.show(0, (Nv12, &pixels), Instant::now(), || Duration::ZERO);
    assert!(matches!(control.poll_preview(), PreviewRead::Ready(_)));
    assert!(matches!(control.poll_preview(), PreviewRead::Empty));
    assert_eq!(control.preview_reader_skips(), 0);
}

#[test]
fn late_or_stale_previews_are_skipped_and_the_next_frame_can_resume() {
    let session = Control::with_preview();
    session.start();
    session.show(3, (Nv12, &[]), Instant::now(), || {
        Duration::from_nanos(33_333_334)
    });
    assert!(session.take_preview().is_none());
    *session.0.preview.as_ref().unwrap().lock().unwrap() = Some(PreviewImage {
        received: Instant::now(),
        recording: false,
        conversion_started: Instant::now() - Duration::from_secs(1),
        converted: Instant::now() - Duration::from_secs(1),
        rgb: vec![0; 3],
    });
    assert!(session.take_preview().is_none());
    let nv12 = vec![128; 1280 * 720 * 3 / 2];
    session.show(6, (Nv12, &nv12), Instant::now(), || {
        Duration::from_nanos(33_333_333)
    });
    assert!(session.take_preview().is_some());
}

#[test]
fn codec_check_is_shared_with_the_window_for_one_session_only() {
    let control = Control::with_preview();
    let worker = control.clone();
    assert_eq!(control.software_preflight(), None);
    let elapsed = Duration::from_millis(250);
    assert_eq!(control.encoder(), None);
    let encoder = RecordingEncoder::OpenH264 { preflight: elapsed };
    worker.encoder_ready(encoder).unwrap();
    assert_eq!(control.encoder(), Some(encoder));
    assert!(
        worker
            .encoder_ready(RecordingEncoder::MediaFoundationSoftware {
                preflight: Duration::from_millis(100)
            })
            .is_err()
    );
    control.start();
    assert_eq!(control.encoder(), Some(encoder));
    let retry = control.next_attempt();
    assert_eq!(retry.encoder(), None);
    retry
        .encoder_ready(RecordingEncoder::MediaFoundationSoftware {
            preflight: Duration::from_millis(100),
        })
        .unwrap();
    assert_eq!(retry.software_preflight(), Some(Duration::from_millis(100)));
    assert_eq!(control.software_preflight(), Some(elapsed));
    assert_eq!(Control::with_preview().software_preflight(), None);
}

#[test]
fn hiding_the_window_suspends_only_thumbnails_and_restores_fresh_pixels() {
    let session = Control::with_preview();
    let mut picture = vec![128; 1280 * 720 * 3 / 2];
    picture[..1280 * 720].fill(16);
    session.show(0, (Nv12, &picture), Instant::now(), || Duration::ZERO);
    let converting = session.0.preview.as_ref().unwrap().lock().unwrap();
    session.set_preview_visible(false);
    session.set_preview_visible(true); // never wait on the producer
    assert!(!session.preview_enabled());
    drop(converting);
    assert!(session.take_preview().is_none());
    session.start();
    session
        .present(
            0,
            (Nv12, &[]),
            Instant::now(),
            Instant::now(),
            false,
            || Ok(()),
        )
        .unwrap();
    assert_eq!(session.frames(), 1);
    assert_eq!(session.preview_skips(), 0);
    assert_eq!(session.preview_reader_skips(), 0);
    assert_eq!(session.expired_previews(), 0);
    session.set_preview_visible(true);
    assert!(session.preview_enabled());
    assert!(session.take_preview().is_none());
    picture[..1280 * 720].fill(235);
    session.show(3, (Nv12, &picture), Instant::now(), || Duration::ZERO);
    session.set_preview_visible(true);
    assert_eq!(session.take_preview().unwrap()[0], 255);
    let cli = Control::default();
    cli.set_preview_visible(true);
    assert!(!cli.preview_enabled());
}

#[test]
fn preview_yields_only_after_a_fresh_read_and_keeps_recording_counters_clean() {
    use studio_platform::Yuv420Layout::I420;
    for mode in crate::RecordingMode::ALL {
        let session = Control(Arc::new(Shared::preview(mode)));
        let frame = vec![128; mode.nv12_bytes()];
        let step = mode.fps() / PreviewImage::FPS;
        let budget = Duration::from_nanos(1_000_000_000 / u64::from(mode.fps()));
        let attempt = |control: &Control, slot, expected_checks| {
            let mut checks = 0;
            let result = control.show(slot, (I420, &frame), Instant::now(), || {
                checks += 1;
                if checks < 4 {
                    budget
                } else {
                    budget + Duration::from_nanos(1)
                }
            });
            assert!(result.is_some());
            assert_eq!(checks, expected_checks);
        };
        // Expiry alone must not make the next preview interruptible.
        attempt(&session, 0, 1);
        assert!(matches!(
            read_preview_at_age(&session, Duration::from_secs(1)),
            PreviewRead::Empty
        ));
        attempt(&session, step, 1);
        assert!(matches!(
            read_preview_at_age(&session, Duration::ZERO),
            PreviewRead::Ready(_)
        ));
        attempt(&session, step * 2, 4);
        assert!(session.take_pending_preview().is_none());
        assert!(session.waiting());
        assert_eq!(session.frames(), 0);
        assert_eq!(session.preview_pause(), None);
        assert_eq!(session.preview_deadline_skips(), 0);
        session.show(step * 3, (I420, &frame), Instant::now(), || budget);
        assert!(
            matches!(read_preview_at_age(&session, Duration::ZERO), PreviewRead::Ready(image) if !image.recording)
        );
        attempt(&session.next_attempt(), 0, 1);
        session.set_preview_visible(false);
        session.set_preview_visible(true);
        attempt(&session, step * 4, 1);
        assert!(matches!(
            read_preview_at_age(&session, Duration::ZERO),
            PreviewRead::Ready(_)
        ));
        // Start during a preview slot must not expose partial RGB or count
        // the abandoned work against the first submitted recording frame.
        session.start();
        attempt(&session, step * 5, 4);
        assert!(session.take_pending_preview().is_none());
        assert_eq!(session.preview_deadline_skips(), 0);
        assert_eq!(session.frames(), 0);
    }
}

#[test]
fn a_thumbnail_can_yield_mid_frame_and_resume_without_publishing_partial_pixels() {
    for profile in [
        crate::RecordingProfile::Hd30,
        crate::RecordingProfile::FullHd30,
    ] {
        let session = Control::preview_for(profile);
        let picture = vec![128; profile.nv12_bytes()];
        let in_time = Duration::from_nanos(33_333_333);
        let expired = Duration::from_nanos(33_333_334);
        session.start(); // start arrived during a preview-only slot
        let mut clocks = [in_time].into_iter();
        session.show(0, (Nv12, &picture), Instant::now(), || {
            clocks.next().unwrap()
        });
        assert!(session.take_preview().is_some());
        session.submitted(1);
        let mut clocks = [in_time, in_time, in_time, expired].into_iter();
        assert!(
            session
                .show(0, (Nv12, &picture), Instant::now(), || clocks
                    .next()
                    .unwrap())
                .is_some()
        );
        assert_eq!(clocks.len(), 0);
        assert!(session.take_preview().is_none());
        assert_eq!(session.frames(), 1);
        assert_eq!(session.preview_deadline_skips(), 1);
        assert_eq!(session.preview_pause(), Some(PreviewPause::Deadline));
        assert_eq!(session.preview_skips(), 0);
        assert!(
            session
                .show(3, (Nv12, &[]), Instant::now(), || expired)
                .is_none()
        );
        assert_eq!(session.preview_deadline_skips(), 2);
        session.show(6, (Nv12, &picture), Instant::now(), || in_time);
        session.show(9, (Nv12, &[]), Instant::now(), || {
            panic!("pending image must skip the clock")
        });
        assert_eq!(session.take_preview().unwrap().len(), 320 * 180 * 3);
        assert_eq!(session.preview_deadline_skips(), 2);
        assert_eq!(session.preview_pause(), None);
        assert_eq!(session.next_attempt().preview_deadline_skips(), 0);
    }
}

#[test]
fn dropout_peak_preserves_the_first_tie_and_supports_eight_hours() {
    let control = Control::default();
    let end = 8 * 3600 * 48_000;
    let loss = RecentLoss {
        frames: 3840,
        runs: 2,
    };
    control.record_recent_loss(
        1,
        RecentLoss {
            frames: 48_000,
            runs: 1,
        },
        48_000,
    );
    assert_eq!(control.peak_audio_dropouts(), [None, None]);
    control.record_recent_loss(
        1,
        RecentLoss {
            frames: 2400,
            runs: 5,
        },
        96_000,
    );
    control.record_recent_loss(1, loss, end);
    control.record_recent_loss(1, RecentLoss { runs: 3, ..loss }, end + 480);
    control.record_recent_loss(
        1,
        RecentLoss {
            frames: 4320,
            runs: 4,
        },
        1 << 32,
    );
    assert_eq!(
        control.peak_audio_dropouts(),
        [
            None,
            Some(DropoutWindow {
                range: end - 48_000..end,
                loss
            })
        ]
    );
}

#[cfg(all(test, target_os = "linux", feature = "linux-pipewire"))]
#[test]
fn gap_trace_requires_opt_in_and_is_local_to_the_attempt() {
    let profile = crate::RecordingProfile::FullHd30;
    assert!(!Control::with_profile(profile).trace_recording_gaps());
    assert!(!Control::preview_for(profile).trace_recording_gaps());
    let control = Control::preview_with_gap_trace(profile);
    assert!(control.waiting());
    assert_eq!(control.profile(), profile);
    let worker = control.clone();
    control.start();
    assert!(!worker.waiting() && worker.trace_recording_gaps());
    let retry = control.next_attempt();
    assert!(retry.waiting() && !retry.trace_recording_gaps());

    #[cfg(feature = "linux-codecs")]
    {
        let mode = crate::RecordingMode::Hd60;
        assert!(!Control::linux_recording(mode, None, None).trace_recording_gaps());
        let traced =
            Control::linux_recording_with_trace(mode, None, Some(Default::default()), true);
        assert!(!traced.waiting() && traced.trace_recording_gaps());
        assert!(traced.microphone_pin().is_some());
        assert!(traced.dispatch_watch().is_none());
        traced.watch_encoder_intervals();
        assert!(traced.clone().dispatch_watch().is_some());
        assert!(traced.next_attempt().dispatch_watch().is_none());
        assert!(traced.retry_at_30fps().unwrap().dispatch_watch().is_none());
        assert!(!traced.next_attempt().trace_recording_gaps());
        assert!(!traced.retry_at_30fps().unwrap().trace_recording_gaps());
    }
}

#[cfg(any(
    windows,
    all(target_os = "linux", feature = "linux-pipewire"),
    all(target_os = "macos", feature = "macos-capture")
))]
#[test]
fn retry_retains_microphone_selection_only_in_the_same_session() {
    let profile = crate::RecordingProfile::FullHd30;
    let control = Control::with_fixed_microphone(profile);
    let retry = control.next_attempt();
    let other = Control::with_fixed_microphone(profile);
    assert_eq!(retry.profile(), profile);
    let pin = control.microphone_pin().unwrap();
    assert!(Arc::ptr_eq(pin, retry.microphone_pin().unwrap()));
    assert!(!Arc::ptr_eq(pin, other.microphone_pin().unwrap()));
    assert!(
        Control::with_profile(profile)
            .next_attempt()
            .microphone_pin()
            .is_none()
    );
}

#[cfg(any(
    windows,
    all(target_os = "linux", feature = "linux-pipewire"),
    all(target_os = "macos", feature = "macos-capture")
))]
#[test]
fn retry_retains_only_the_requested_microphone_between_previews() {
    let pin = Arc::new(MicrophonePin::default());
    let first =
        Control::preview_with_fixed_microphone(crate::RecordingProfile::FullHd30, pin.clone());
    assert!(first.waiting());
    first.set_volume([0, 20]);
    first.start();
    first.submitted(30);
    first.stop();
    let second = Control::preview_with_fixed_microphone(crate::RecordingProfile::Hd30, pin.clone());
    assert!(Arc::ptr_eq(
        first.microphone_pin().unwrap(),
        second.microphone_pin().unwrap()
    ));
    assert!(second.waiting() && !second.stop_requested());
    assert_eq!(second.frames(), 0);
    assert_eq!(second.profile(), crate::RecordingProfile::Hd30);
    assert_eq!([second.gain(0), second.gain(1)], [1.0, 1.0]);
    assert!(!pin.is_bound());
    assert!(Control::with_preview().microphone_pin().is_none());
}

#[test]
fn thumbnail_work_follows_the_selected_frame_budget_at_ten_updates_per_second() {
    use studio_platform::Yuv420Layout::I420;
    for (mode, layout) in crate::RecordingMode::ALL
        .into_iter()
        .flat_map(|mode| [I420, Nv12].map(|layout| (mode, layout)))
    {
        let control = Control(Arc::new(Shared::preview(mode)));
        let pixels = vec![128; mode.nv12_bytes()];
        let now = Instant::now();
        let stride = mode.fps() / 10;
        for slot in 0..mode.fps() {
            control.show(slot, (layout, &pixels), now, || Duration::ZERO);
            assert_eq!(control.take_preview().is_some(), slot % stride == 0);
        }
        control.start();
        control.submitted(1);
        let ns = 1_000_000_000 / u64::from(mode.fps());
        control.show(0, (layout, &pixels), now, || Duration::from_nanos(ns));
        assert!(control.take_preview().is_some());
        control.show(stride, (layout, &[]), now, || Duration::from_nanos(ns + 1));
        assert!(control.take_preview().is_none());
        assert_eq!(control.preview_deadline_skips(), 1);
        let retry = control.next_attempt();
        assert!(retry.waiting());
        assert_eq!(retry.frames(), 0);
        assert_eq!(retry.mode(), mode);
    }
}

#[cfg(all(
    target_os = "linux",
    feature = "linux-codecs",
    feature = "linux-pipewire"
))]
#[test]
fn linux_preview_preserves_sixty_fps_across_start_and_reselection() {
    use studio_platform::linux_codecs::hardware::Backend;
    for mode in [crate::RecordingMode::Hd60, crate::RecordingMode::FullHd60] {
        for backend in [None, Some(Backend::ALL[0])] {
            let control = Control::linux_preview(mode, backend, Some(Default::default()));
            assert!(control.waiting());
            control.start();
            assert_eq!(control.mode(), mode);
            assert!(control.retry_at_30fps().is_none());
            let retry = control.next_attempt();
            assert_eq!(retry.mode(), mode);
            assert_eq!(retry.required_backend(), backend);
            assert!(Arc::ptr_eq(
                control.microphone_pin().unwrap(),
                retry.microphone_pin().unwrap()
            ));
            assert!(retry.waiting());
        }
    }
}

#[cfg(all(test, target_os = "linux", feature = "linux-pipewire"))]
#[test]
fn fixed_packet_lengths_exclude_changes_back_to_the_original_size() {
    let worker = Control::with_preview();
    let view = worker.clone();
    worker.input_packet_frames(0, 128);
    worker.input_packet_frames(0, 128);
    worker.input_packet_frames(1, 256);
    assert_eq!(view.fixed_input_packet_frames(), [Some(128), Some(256)]);
    worker.input_packet_frames(0, 960);
    worker.input_packet_frames(0, 128);
    assert_eq!(view.latest_input_packet_frames(), [Some(128), Some(256)]);
    assert_eq!(view.fixed_input_packet_frames(), [None, Some(256)]);
    let length = |latest, fixed| Some(InputPacketLength { latest, fixed });
    assert_eq!(
        view.input_packet_lengths(),
        [length(128, false), length(256, true)]
    );
    worker.input_packet_frames(1, 0);
    assert_eq!(view.input_packet_lengths(), [length(128, false), None]);
    worker.input_packet_frames(1, 256);
    assert_eq!(view.fixed_input_packet_frames(), [None, None]);
    worker.reset_audio();
    worker.input_packet_frames(0, 128);
    assert_eq!(view.fixed_input_packet_frames(), [Some(128), None]);
    assert_eq!(view.input_packet_lengths(), [length(128, true), None]);
    assert_eq!(view.next_attempt().input_packet_lengths(), [None, None]);
    assert_eq!(view.next_attempt().fixed_input_packet_frames(), [None, None]);
}

#[cfg(all(test, target_os = "linux", feature = "linux-pipewire"))]
#[test]
fn audio_worker_timing_is_optional_and_local_to_the_attempt() {
    let control = Control::with_preview();
    let timing = DispatchTiming {
        elapsed: Duration::from_secs(2),
        runtime_ns: 400,
        runnable_wait_ns: 0,
        timeslices: 7,
    };
    let recording = DispatchTiming {
        elapsed: Duration::from_secs(1),
        ..timing
    };
    control.finish_last_deliveries([Some(10), None]);
    assert_eq!(control.last_delivery_to_stop_ns(), None);
    control.finish_last_deliveries([Some(-4), Some(0)]);
    control.finish_last_deliveries([Some(3), Some(9)]);
    assert_eq!(control.clone().last_delivery_to_stop_ns(), Some([-4, 0]));
    assert_eq!(control.next_attempt().last_delivery_to_stop_ns(), None);
    control.finish_audio_worker_timing(None, None);
    assert_eq!(control.audio_worker_timing(), None);
    assert_eq!(control.recording_worker_timing(), None);
    control.finish_audio_worker_timing(Some(timing), Some(recording));
    control.finish_audio_worker_timing(Some(recording), Some(timing));
    assert_eq!(control.clone().recording_worker_timing(), Some(recording));
    assert_eq!(control.next_attempt().recording_worker_timing(), None);
    assert_eq!(control.clone().audio_worker_timing(), Some(timing));
    assert_eq!(control.next_attempt().audio_worker_timing(), None);
}

#[cfg(all(test, target_os = "linux", feature = "linux-pipewire"))]
#[test]
fn audio_cpu_count_is_optional_and_local_to_the_attempt() {
    let control = Control::with_preview();
    control.opened_audio_cpus(None);
    control.opened_audio_cpus(Some(0));
    assert_eq!(control.audio_cpus_at_open(), None);
    control.opened_audio_cpus(Some(4));
    control.opened_audio_cpus(Some(1));
    assert_eq!(control.clone().audio_cpus_at_open(), Some(4));
    control.finish_audio_cpus(None);
    control.finish_audio_cpus(Some(0));
    assert_eq!(control.audio_cpus_at_stop(), None);
    control.finish_audio_cpus(Some(1));
    control.finish_audio_cpus(Some(8));
    let retry = control.next_attempt();
    assert_eq!(retry.audio_cpus_at_open(), None);
    retry.opened_audio_cpus(Some(2));
    assert_eq!(retry.audio_cpus_at_open(), Some(2));
    assert_eq!(control.audio_cpus_at_open(), Some(4));
    assert_eq!(retry.audio_cpus_at_stop(), None);
    retry.finish_audio_cpus(Some(4));
    assert_eq!(control.audio_cpus_at_stop(), Some(1));
    assert_eq!(retry.audio_cpus_at_stop(), Some(4));
}
