//! One owned worker from source selection through final publication.
use std::{
    io,
    num::NonZeroU32,
    path::PathBuf,
    thread::{self, JoinHandle},
    time::{Duration, Instant, SystemTime, UNIX_EPOCH},
};
use studio_core::output::{Failure, Output, Outputs, Session, State};
#[cfg(all(target_os = "linux", feature = "linux-recording"))]
use studio_platform::linux::audio::MicrophonePin;
#[cfg(all(target_os = "linux", feature = "linux-recording"))]
use studio_platform::linux_codecs::hardware::Backend;
#[cfg(all(target_os = "macos", feature = "macos-recording"))]
use studio_platform::macos::MicrophonePin;
#[cfg(windows)]
use studio_platform::windows::audio::MicrophonePin;
use studio_recorder::{Control, Outcome, RecordingMode, RecordingProfile};

struct Job {
    token: Session,
    worker: JoinHandle<io::Result<Outcome>>,
    control: Control,
    path: PathBuf,
    published: u32,
    stopping: Option<Instant>,
    record_on_preview: bool,
}

fn audio_loss(control: &Control) -> ([u64; 2], u64) {
    // Read overlap first and cap it against both per-device snapshots
    // if preview state was cleared between these atomic loads.
    let shared = control.both_missing_frames();
    let missing = control.missing_audio_frames();
    (missing, shared.min(missing[0]).min(missing[1]))
}

/// Final publication snapshot, independent of selections for the next take.
/// A moved directory invalidates its path, not the publication history.
pub(super) struct Published {
    pub input_gap: Option<studio_recorder::InputGapPublication>,
    pub video_duration: Duration,
    pub count: NonZeroU32,
    pub mode: RecordingMode,
    pub folder: Option<PathBuf>,
}

pub(super) fn video_duration_label(duration: Duration) -> String {
    let seconds = duration.as_secs();
    format!(
        "Saved video  ·  {:02}:{:02}:{:02}.{:03}",
        seconds / 3600,
        seconds / 60 % 60,
        seconds % 60,
        duration.subsec_millis(),
    )
}

pub(super) fn stop_duration_label(elapsed: Duration) -> String {
    let ms = elapsed.as_nanos().div_ceil(1_000_000);
    let note = if elapsed > Duration::from_secs(5) {
        " (over 5 s)"
    } else {
        ""
    };
    format!("Stop to final MP4  ·  {ms} ms{note}")
}

impl Published {
    pub(super) fn folder(&self) -> Option<&str> {
        self.folder.as_ref()?.to_str()
    }
}

pub struct FailedTake {
    pub message: String,
    pub(super) deadline: Option<studio_recorder::PlayoutDeadline>,
    pub(super) queue_sync: Option<studio_core::recording::SyncAtTimeout>,
    pub(super) audio_report: Option<String>,
    pub(super) encoder_report: Option<String>,
    pub(super) published: Option<Published>,
}

#[derive(Default)]
pub struct Recorder {
    pub(super) preview_loss: studio_recorder::PreviewLoss,
    pub(super) last_preview_report: Option<String>,
    #[cfg(any(
        windows,
        all(target_os = "linux", feature = "linux-recording"),
        all(target_os = "macos", feature = "macos-recording")
    ))]
    microphone: Option<std::sync::Arc<MicrophonePin>>,
    mode: RecordingMode,
    // The result clock survives quality edits for the next take.
    take_mode: RecordingMode,
    #[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
    pub(super) trace_recording_gaps: bool,
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    pub(super) aac_preroll: bool,
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    pub(super) hold_period: bool,
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    pub(super) short_audio_slice: bool,
    #[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
    pub(super) trace_preview: bool,
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    hardware: Option<Backend>,
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    failed_hardware: Option<Backend>,
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    pub(super) rate_failure: Option<RecordingMode>,
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    pub(super) slice_failure: bool,
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    pub(super) cursor_failure: Option<studio_platform::linux::CursorFailure>,
    #[cfg(any(
        windows,
        all(target_os = "linux", feature = "linux-recording"),
        all(target_os = "macos", feature = "macos-recording")
    ))]
    pub(super) failed_microphone_pin: bool,
    outputs: Outputs,
    job: Option<Job>,
    published: Option<Published>,
    pub(super) outcome: Option<Outcome>,
    // Only the immediately preceding successful take in this process.
    // Never treat it as a publication by the new worker.
    repeat_folder: Option<String>,
    pub result: Option<Result<String, String>>,
    pub(super) interrupted_audio: Option<String>,
    pub(super) encoder_report: Option<String>,
    // Keep just the last failed take while a new picker or preview is active.
    // A failed preflight or a cancelled preview must not replace this report.
    pub previous_failure: Option<FailedTake>,
    preflight_failed: bool,
    pub(super) deadline: Option<studio_recorder::PlayoutDeadline>,
    pub(super) queue_sync: Option<studio_core::recording::SyncAtTimeout>,
    pub retry_hint: Option<&'static str>,
    pub(super) folder_recovery: Option<super::folder::Recovery>,
    pub suggested_profile: Option<RecordingProfile>,
    last_stamp: u128,
    pub frames: u32,
    pub both_missing: u64,
    pub missing: [u64; 2],
    pub saved_incomplete_gap: Option<std::ops::Range<u64>>,
    pub saved_shared_gap: Option<std::ops::Range<u64>>,
    pub saved_shared_holes: Option<u64>,
    pub(super) saved_shared_reads: Option<String>,
    pub published_shared_holes: Option<u64>,
    pub published_input_holes: Option<[u64; 2]>,
    pub(super) gap_comparison: super::audio_report::comparison::Comparison,
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    pub(super) take_latency: studio_platform::linux::audio::AudioLatency,
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    pub(super) audio_latency: studio_platform::linux::audio::AudioLatency,
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    latency_suggestion: Option<studio_platform::linux::audio::AudioLatency>,
    pub saved_inputs: Option<[studio_recorder::InputDiagnostics; 2]>,
    #[cfg(windows)]
    pub(super) saved_playback_notice: Option<&'static str>,
    pub(super) saved_mix_returns: Option<String>,
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    pub(super) saved_playout: Option<String>,
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    pub(super) saved_aac_preroll: bool,
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    pub(super) saved_period_request: bool,
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    pub(super) saved_short_audio_slice: bool,
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    pub(super) saved_audio_cpus_at_open: Option<u32>,
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    pub(super) saved_audio_cpus: Option<u32>,
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    pub(super) saved_worker_timing: Option<studio_platform::linux::audio::DispatchTiming>,
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    pub(super) recording_worker_timing: Option<studio_platform::linux::audio::DispatchTiming>,
    pub saved_dropouts: [Option<studio_recorder::DropoutWindow>; 2],
    pub saved_gaps: [Option<std::ops::Range<u64>>; 2],
    pub(super) saved_clipping: Option<studio_core::audio::Clipping>,
}

pub(super) fn preview_only(signal: &Control) -> bool {
    signal.waiting() && signal.frames() == 0 && signal.completed_segments() == 0
}

impl Recorder {
    fn clear_audio_report(&mut self) {
        self.last_preview_report = None;
        self.preview_loss = Default::default();
        self.saved_clipping = None;
        self.missing = [0; 2];
        self.both_missing = 0;
        self.saved_inputs = None;
        #[cfg(windows)]
        {
            self.saved_playback_notice = None;
        }
        self.saved_mix_returns = None;
        #[cfg(all(target_os = "linux", feature = "linux-recording"))]
        {
            self.saved_aac_preroll = false;
            self.saved_period_request = false;
            self.saved_short_audio_slice = false;
            self.saved_audio_cpus_at_open = None;
            self.saved_audio_cpus = None;
            self.saved_worker_timing = None;
            self.recording_worker_timing = None;
            self.saved_playout = None;
        }
        self.saved_dropouts = Default::default();
        self.saved_gaps = Default::default();
        self.saved_shared_gap = None;
        self.saved_shared_holes = None;
        self.saved_shared_reads = None;
        self.published_shared_holes = None;
        self.published_input_holes = None;
        self.saved_incomplete_gap = None;
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    pub fn audio_latency(&self) -> studio_platform::linux::audio::AudioLatency {
        self.audio_latency
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    pub fn set_audio_latency(&mut self, latency: studio_platform::linux::audio::AudioLatency) {
        if self.job.is_none() && self.audio_latency != latency {
            self.audio_latency = latency;
            self.latency_suggestion = None;
        }
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    fn longer_latency(&self) -> Option<studio_platform::linux::audio::AudioLatency> {
        use studio_platform::linux::audio::AudioLatency::{Frames960, Frames1024, Frames2048};
        match self.take_latency {
            Frames960 => Some(Frames1024),
            Frames1024 => Some(Frames2048),
            Frames2048 => None,
        }
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    pub(super) fn remember_interrupted_check(&mut self) {
        self.latency_suggestion = self.longer_latency();
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    pub(super) fn suggested_latency(&self) -> Option<studio_platform::linux::audio::AudioLatency> {
        // A cancellation request can still finish with an error.
        if self.job.is_none() && self.outcome.is_some() {
            self.latency_suggestion
        } else {
            None
        }
    }

    pub fn mode(&self) -> RecordingMode {
        self.mode
    }

    pub fn elapsed_seconds(&self) -> u32 {
        self.frames / self.take_mode.fps()
    }

    pub fn profile(&self) -> RecordingProfile {
        match self.mode {
            RecordingMode::Hd30 | RecordingMode::Hd60 => RecordingProfile::Hd30,
            RecordingMode::FullHd30 | RecordingMode::FullHd60 => RecordingProfile::FullHd30,
        }
    }

    pub fn set_profile(&mut self, profile: RecordingProfile) {
        self.set_mode(profile.mode());
    }

    pub fn supports(mode: RecordingMode) -> bool {
        mode.fps() == 30 || cfg!(all(target_os = "linux", feature = "linux-recording"))
    }

    pub fn set_mode(&mut self, mode: RecordingMode) {
        if self.job.is_none() && Self::supports(mode) {
            self.mode = mode;
        }
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    pub fn hardware(&self) -> Option<Backend> {
        self.hardware
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    pub fn offer_software(&self) -> bool {
        self.mode == self.take_mode
            && self.failed_hardware.is_some()
            && self.failed_hardware == self.hardware
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    fn restart_audio_advice(&mut self) {
        self.latency_suggestion = None;
        self.gap_comparison.restart_advice();
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    pub fn set_hardware(&mut self, hardware: Option<Backend>) {
        if self.job.is_none() && self.hardware != hardware {
            self.hardware = hardware;
            self.restart_audio_advice();
            self.failed_hardware = None;
            self.rate_failure = None;
            self.suggested_profile = None;
        }
    }

    #[cfg(any(
        windows,
        all(target_os = "linux", feature = "linux-recording"),
        all(target_os = "macos", feature = "macos-recording")
    ))]
    pub fn fixed_microphone(&self) -> Option<&MicrophonePin> {
        self.microphone.as_deref()
    }

    #[cfg(any(
        windows,
        all(target_os = "linux", feature = "linux-recording"),
        all(target_os = "macos", feature = "macos-recording")
    ))]
    pub fn keep_microphone(&mut self, keep: bool) {
        if self.job.is_none() && keep != self.microphone.is_some() {
            self.microphone = keep.then(Default::default);
            #[cfg(all(target_os = "linux", feature = "linux-recording"))]
            self.restart_audio_advice();
            if self.failed_microphone_pin {
                self.failed_microphone_pin = false;
                self.retry_hint = Some("Check the current default microphone before retrying.");
            }
        }
    }

    fn preview_control(&self) -> Control {
        #[cfg(any(windows, all(target_os = "macos", feature = "macos-recording")))]
        if let Some(pin) = &self.microphone {
            return Control::preview_with_fixed_microphone(self.profile(), pin.clone());
        }
        #[cfg(all(target_os = "linux", feature = "linux-recording"))]
        {
            #[cfg(test)]
            if self.trace_preview && self.hardware.is_none() {
                return Control::timed_preview_with_pin(
                    self.mode,
                    self.trace_recording_gaps,
                    self.microphone.clone(),
                );
            }
            let audio = studio_recorder::LinuxAudio {
                microphone: self.microphone.clone(),
                latency: self.audio_latency,
            };
            Control::linux_preview(self.mode, self.hardware, audio)
        }
        #[cfg(not(all(target_os = "linux", feature = "linux-recording")))]
        Control::preview_for(self.profile())
    }

    pub fn control(&self) -> Option<&Control> {
        self.job.as_ref().map(|job| &job.control)
    }

    pub fn live_segments(&self) -> Option<u32> {
        let job = self.job.as_ref()?;
        (self.frames > 0 && !job.control.waiting()).then_some(job.published)
    }

    /// The path belongs to this take, independent of edits to the next destination.
    pub fn published_folder(&self) -> Option<&str> {
        match &self.job {
            Some(job) if job.published > 0 => job.path.to_str(),
            Some(_) => None,
            None => self.published.as_ref()?.folder(),
        }
    }

    pub(super) fn saved_files(&self) -> Option<&Published> {
        if self.job.is_none() && matches!(self.result, Some(Ok(_))) {
            self.published.as_ref()
        } else {
            None
        }
    }

    pub(super) fn interrupted_files(&self) -> Option<&Published> {
        if matches!(self.result, Some(Err(_))) {
            self.published.as_ref()
        } else {
            None
        }
    }

    /// Count each mixed position once, regardless of which input was missing.
    /// Only use final counters after joining the worker.
    pub fn saved_incomplete_frames(&self) -> Option<u64> {
        let [system, mic] = self.missing;
        if !self.has_saved_take() || self.both_missing > system.min(mic) {
            return None;
        }
        (system - self.both_missing).checked_add(mic)
    }

    pub fn has_saved_take(&self) -> bool {
        self.saved_files().is_some()
    }

    pub fn master_clipping(&self) -> Option<studio_core::audio::Clipping> {
        self.saved_files()?;
        let length = u64::from(self.frames) * u64::from(self.take_mode.ticks_per_frame());
        super::audio_report::valid_clip(self.saved_clipping?, length)
    }

    pub fn state(&self) -> State {
        self.outputs.state(Output::Recording)
    }

    pub fn slow_stop(&self) -> bool {
        self.job
            .as_ref()
            .and_then(|j| j.stopping)
            .is_some_and(|start| start.elapsed() >= Duration::from_secs(5))
    }

    fn reset_attempt(&mut self) {
        self.archive_failure();
        self.preflight_failed = false;
        self.result = None;
        self.encoder_report = None;
        self.interrupted_audio = None;
        self.outcome = None;
        self.published = None;
        self.repeat_folder = None;
        self.deadline = None;
        self.queue_sync = None;
        self.retry_hint = None;
        self.folder_recovery = None;
        self.suggested_profile = None;
        #[cfg(all(target_os = "linux", feature = "linux-recording"))]
        {
            self.failed_hardware = None;
            self.rate_failure = None;
            self.cursor_failure = None;
            self.slice_failure = false;
        }
        #[cfg(any(
            windows,
            all(target_os = "linux", feature = "linux-recording"),
            all(target_os = "macos", feature = "macos-recording")
        ))]
        {
            self.failed_microphone_pin = false;
        }
        self.clear_audio_report();
        self.frames = 0;
    }

    fn archive_failure(&mut self) {
        if (self.published.is_some() || (self.frames > 0 && !self.preflight_failed))
            && matches!(self.result, Some(Err(_)))
        {
            self.previous_failure =
                self.result
                    .take()
                    .and_then(Result::err)
                    .map(|message| FailedTake {
                        message,
                        deadline: self.deadline.take(),
                        queue_sync: self.queue_sync.take(),
                        published: self.published.take(),
                        encoder_report: self.encoder_report.take(),
                        audio_report: self.interrupted_audio.take(),
                    });
        }
    }

    /// Never reuse a name within this Lite instance, even if the system
    /// clock moves backwards. RecordingSession also refuses existing paths.
    fn next_path(&mut self, parent: &str, now: SystemTime) -> PathBuf {
        let stamp = now
            .duration_since(UNIX_EPOCH)
            .unwrap_or_default()
            .as_millis();
        self.last_stamp = stamp.max(self.last_stamp + 1);
        PathBuf::from(parent).join(format!("RustStudio-{}", self.last_stamp))
    }

    pub fn select(
        &mut self,
        parent: &str,
        cursor: bool,
        minutes: u32,
        segment_seconds: u32,
        volume: [u8; 2],
    ) {
        if self.job.is_some() {
            return;
        }
        self.reset_attempt();
        let Some(seconds) = minutes.checked_mul(60).and_then(NonZeroU32::new) else {
            self.result = Some(Err("Enter a positive time limit.".into()));
            return;
        };
        let Some(segment) = NonZeroU32::new(segment_seconds) else {
            self.result = Some(Err("Enter a positive segment length.".into()));
            return;
        };
        if parent.trim().is_empty() {
            self.result = Some(Err("Choose an existing folder for your recording.".into()));
            return;
        }
        let path = self.next_path(parent, SystemTime::now());
        let target = path.clone();
        self.launch(path, volume, move |control| {
            if control.stop_requested() {
                return Ok(Outcome::Cancelled);
            }
            // Validate the exact parent on the worker before any native setup.
            // Never create a missing directory or substitute another drive.
            super::folder::check_destination(target.parent().unwrap())?;
            studio_recorder::record(&target, seconds, segment, cursor, &control)
        });
    }

    pub(super) fn launch(
        &mut self,
        path: PathBuf,
        volume: [u8; 2],
        run: impl FnOnce(Control) -> io::Result<Outcome> + Send + 'static,
    ) {
        let Some(token) = self.outputs.start(Output::Recording) else {
            return;
        };
        self.reset_attempt();
        let control = self.preview_control();
        #[cfg(all(target_os = "linux", feature = "linux-recording"))]
        let control = if self.hold_period {
            control
                .with_linux_quantum_lock()
                .expect("new preview control has not been shared")
        } else {
            control
        };
        #[cfg(all(target_os = "linux", feature = "linux-recording"))]
        let control = if self.short_audio_slice {
            control
                .with_short_audio_slice()
                .expect("new preview control has not been shared")
        } else {
            control
        };
        #[cfg(all(target_os = "linux", feature = "linux-recording"))]
        let control = super::aac_preroll::configure(control, self.aac_preroll);
        self.take_mode = control.mode();
        control.set_volume(volume);
        let signal = control.clone();
        match thread::Builder::new()
            .name("lite-recorder".into())
            .spawn(move || run(signal))
        {
            Ok(worker) => {
                self.job = Some(Job {
                    token,
                    worker,
                    control,
                    path,
                    published: 0,
                    stopping: None,
                    record_on_preview: false,
                })
            }
            Err(error) => {
                self.outputs.stop(Output::Recording);
                self.outputs.finished(token, Err(Failure::Backend));
                self.result = Some(Err(error.to_string()));
            }
        }
    }

    // Store the intent on this job so cancellation, failure and a subsequent
    // manual selection can never inherit a request to start recording.
    pub fn arm_repeat(&mut self, earlier_folder: Option<String>) {
        if let Some(job) = &mut self.job {
            job.record_on_preview = true;
            self.repeat_folder = earlier_folder;
        }
    }

    pub fn cancelled_repeat_folder(&self) -> Option<&str> {
        if self.job.is_some() {
            return None;
        }
        self.repeat_folder.as_deref()
    }

    pub fn repeat_pending(&self) -> bool {
        self.state() == State::Starting
            && self.job.as_ref().is_some_and(|job| {
                job.record_on_preview && job.control.waiting() && !job.control.stop_requested()
            })
    }

    pub fn disarm_repeat(&mut self) {
        if let Some(job) = &mut self.job {
            job.record_on_preview = false;
        }
    }

    pub fn fresh_preview(&mut self) {
        if self.repeat_pending()
            && let Some(job) = &mut self.job
        {
            job.record_on_preview = false;
            job.control.start();
        }
    }

    pub fn stop(&mut self) {
        if let Some(job) = &mut self.job
            && self.outputs.stop(Output::Recording).is_some()
        {
            job.record_on_preview = false;
            job.stopping = Some(Instant::now());
            job.control.stop();
        }
    }

    /// Return a failed capacity check once, when the worker is joined.
    pub fn poll(&mut self) -> Option<studio_core::recording::StorageShortfall> {
        let job = self.job.as_mut()?;
        // Use one publication snapshot for the header and folder button, even
        // if another segment finishes midway through painting this frame.
        job.published = job.control.completed_segments();
        self.frames = job.control.frames();
        (self.missing, self.both_missing) = if job.control.waiting() {
            // Keep the last complete block if publication overlaps this UI frame.
            if let Some(snapshot) = job.control.preview_loss() {
                self.preview_loss = snapshot;
            }
            (self.preview_loss.missing, self.preview_loss.both)
        } else {
            self.preview_loss = Default::default();
            if self.frames > 0 {
                audio_loss(&job.control)
            } else {
                // The worker may still be discarding preview history.
                Default::default()
            }
        };
        if self.frames > 0 {
            self.outputs.ready(job.token);
        }
        if !job.worker.is_finished() {
            return None;
        }
        self.preview_loss = Default::default();
        let job = self.job.take().unwrap();
        self.outputs.stop(Output::Recording);
        let result = job.worker.join().unwrap_or_else(|_| {
            Err(io::Error::other(
                "Recording worker stopped unexpectedly. Check the output folder.",
            ))
        });
        self.frames = job.control.frames();
        if !matches!(result, Ok(Outcome::Cancelled)) {
            self.preflight_failed = result
                .as_ref()
                .is_err_and(studio_core::recording::RecordingProgress::preflight_failed);
            if !self.preflight_failed {
                self.encoder_report = super::encoder::take_report(&job.control, result.is_err());
            }
            self.repeat_folder = None;
        }
        if matches!(result, Ok(Outcome::Saved { .. })) {
            self.saved_clipping = job.control.submitted_clipping();
            #[cfg(all(target_os = "linux", feature = "linux-recording"))]
            {
                self.take_latency = job.control.audio_latency();
            }
            self.saved_inputs = job.control.input_diagnostics();
            #[cfg(windows)]
            {
                self.saved_playback_notice = job.control.playback_notice();
            }
            self.saved_mix_returns = job.control.mix_interruption_report();
            #[cfg(all(target_os = "linux", feature = "linux-recording"))]
            {
                self.saved_aac_preroll = job.control.linux_aac_edits();
                self.saved_period_request = job.control.linux_quantum_lock();
                self.saved_short_audio_slice = job.control.short_audio_slice();
                self.saved_audio_cpus_at_open = job.control.audio_cpus_at_open();
                self.saved_audio_cpus = job.control.audio_cpus_at_stop();
                self.saved_worker_timing = job.control.audio_worker_timing();
                self.recording_worker_timing = job.control.recording_worker_timing();
                self.saved_playout = job.control.playout_report().map(str::to_owned);
            }
            self.saved_dropouts = job.control.peak_audio_dropouts();
            self.saved_gaps = job.control.longest_audio_gaps();
            self.saved_shared_gap = job.control.longest_shared_gap();
            self.saved_shared_holes = job.control.shared_buffer_holes();
            self.saved_shared_reads = job.control.shared_read_summary();
            self.published_shared_holes = job.control.published_shared_buffer_holes();
            self.published_input_holes = job.control.published_input_buffer_holes();
            self.saved_incomplete_gap = job.control.longest_incomplete_gap();
            (self.missing, self.both_missing) = audio_loss(&job.control);
            super::audio_report::comparison::Comparison::save(self, &job.control);
        } else {
            self.clear_audio_report();
            // Read one coherent snapshot after joining, never the last UI poll.
            self.last_preview_report = job.control.preview_loss().and_then(|snapshot| {
                super::Desktop::last_preview_report(snapshot, &job.control, &result)
            });
        }
        self.outputs.finished(
            job.token,
            result.as_ref().map(|_| ()).map_err(|_| Failure::Backend),
        );
        let video_duration = job.control.published_video_duration();
        let mut shortfall = None;
        self.result = Some(match &result {
            Ok(Outcome::Cancelled) if self.repeat_folder.is_some() => {
                Ok("Repeat cancelled. Your previous take is unchanged.".into())
            }
            Ok(Outcome::Cancelled) if self.previous_failure.is_some() => {
                Ok("Preview cancelled. Earlier recording files are unchanged.".into())
            }
            Ok(Outcome::Cancelled) => Ok("Cancelled. No recording saved.".into()),
            Ok(Outcome::Saved { segments }) => {
                let mut summary = format!("Saved {segments} MP4 file(s) in {}", job.path.display());
                if !video_duration.is_zero() {
                    summary.push('\n');
                    summary.push_str(&video_duration_label(video_duration));
                }
                if let Some(elapsed) = job.control.stop_to_finalization() {
                    summary.push_str("     ");
                    summary.push_str(&stop_duration_label(elapsed));
                }
                if let Some(encoder) = job.control.encoder() {
                    summary.push_str(&format!(
                        "\n{}  ·  {}",
                        job.control.mode().name(),
                        super::encoder::description(encoder)
                    ));
                }
                self.published = NonZeroU32::new(*segments).map(|count| Published {
                    input_gap: job.control.input_gap_publication(),
                    video_duration,
                    count,
                    mode: self.take_mode,
                    folder: Some(job.path),
                });
                Ok(summary)
            }
            Err(error) => {
                shortfall = studio_core::recording::StorageShortfall::from_error(error).cloned();
                self.folder_recovery = super::folder::Recovery::for_error(error, &job.path);
                // A segment can finish after the last UI poll, including while stopping.
                self.published =
                    NonZeroU32::new(job.control.completed_segments()).map(|count| Published {
                        input_gap: job.control.input_gap_publication(),
                        video_duration,
                        count,
                        mode: self.take_mode,
                        folder: (!studio_core::recording::RecordingProgress::directory_unverified(
                            error,
                        ))
                        .then_some(job.path),
                    });
                #[cfg(all(target_os = "linux", feature = "linux-recording"))]
                {
                    use studio_platform::linux::audio::AudioFailure;
                    self.slice_failure = job.control.short_audio_slice()
                        && preview_only(&job.control)
                        && matches!(
                            AudioFailure::from_error(error),
                            Some(AudioFailure::ShortSlice(_))
                        );
                    self.cursor_failure = studio_platform::linux::CursorFailure::from_error(error);
                    self.rate_failure = job
                        .control
                        .suggests_30fps(error)
                        .then_some(job.control.mode());
                    self.failed_hardware = job
                        .control
                        .required_backend()
                        .filter(|&backend| Backend::from_recording_error(error) == Some(backend));
                }
                self.deadline = studio_recorder::PlayoutDeadline::from_error(error);
                self.queue_sync = job.control.sync_at_queue_timeout();
                self.suggested_profile = studio_recorder::suggested_profile(error);
                self.retry_hint = studio_recorder::input_retry_hint(error);
                #[cfg(any(windows, all(target_os = "macos", feature = "macos-recording")))]
                {
                    self.failed_microphone_pin = self.microphone.is_some()
                        && studio_platform::FixedMicrophoneError::from_error(error).is_some();
                }
                #[cfg(all(target_os = "linux", feature = "linux-recording"))]
                {
                    use studio_platform::linux::audio::AudioFailure;
                    self.failed_microphone_pin = self.microphone.is_some()
                        && AudioFailure::from_error(error)
                            .is_some_and(AudioFailure::is_microphone_pin_failure);
                }
                #[cfg(any(
                    windows,
                    all(target_os = "linux", feature = "linux-recording"),
                    all(target_os = "macos", feature = "macos-recording")
                ))]
                if self.microphone.is_some()
                    && studio_platform::DeliveryStall::from_error(error)
                        == Some(studio_platform::DeliveryStall::Microphone)
                {
                    #[cfg(any(windows, target_os = "macos"))]
                    {
                        self.retry_hint =
                            Some("Reconnect the original microphone before retrying.");
                    }
                    #[cfg(target_os = "linux")]
                    {
                        self.retry_hint = Some(
                            "Check the original microphone route. If the source changed, uncheck Keep the same microphone before retrying.",
                        );
                    }
                }
                let mut message = error.to_string();
                if !self.preflight_failed
                    && let Some(pictures) = job.control.picture_use()
                {
                    message.push('\n');
                    message.push_str(&pictures.to_string());
                }
                // Keep measurements with this failure even when the next
                // preview resets the mixer and starts a fresh timeline.
                if let Some(video) = job.control.published_video_report() {
                    message.push('\n');
                    message.push_str(&video);
                }
                let mix = job.control.interrupted_mix();
                if !self.preflight_failed {
                    self.interrupted_audio =
                        super::audio_report::interrupted(&job.control, mix.as_deref());
                }
                if let Some(mix) = mix {
                    message.push('\n');
                    message.push_str(&mix);
                }
                Err(message)
            }
        });
        // Only the joined worker knows the final count after draining.
        self.outcome = result.ok();
        shortfall
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn finish(recorder: &mut Recorder) {
        let start = Instant::now();
        while recorder.control().is_some() {
            assert!(start.elapsed() < Duration::from_secs(2));
            recorder.poll();
            thread::yield_now();
        }
    }

    #[test]
    fn silent_mix_warns_without_changing_volume_or_blocking_f9() {
        use crate::{Desktop, Key, MINT, draw, egui};
        use std::time::{Duration, Instant};

        let ctx = egui::Context::default();
        let mut app = Desktop::new(false);
        let (release, wait) = std::sync::mpsc::channel();
        app.recorder.launch("test".into(), [100; 2], move |_| {
            let _ = wait.recv();
            Ok(studio_recorder::Outcome::Cancelled)
        });
        let signal = app.recorder.control().unwrap().clone();
        let warning = |app: &mut Desktop, key| {
            let output = draw(&ctx, app, key, false).0;
            output.shapes.iter().find_map(|item| match &item.shape {
                egui::Shape::Text(t) if t.galley.text().starts_with("Both inputs are off.") => {
                    assert!(item.clip_rect.contains_rect(t.visual_bounding_rect()));
                    Some(t.galley.text().to_owned())
                }
                _ => None,
            })
        };
        app.muted = [true; 2];
        assert!(warning(&mut app, None).is_none());
        app.texture = Some(ctx.load_texture(
            "frame",
            egui::ColorImage::filled([1, 1], MINT),
            Default::default(),
        ));
        app.poll.expect(false, Instant::now() + Duration::from_millis(100));
        let preview = "Both inputs are off. Recording will start without sound.";
        for (volume, muted) in [
            ([85, 95], [true, true]),
            ([0, 0], [false, false]),
            ([0, 95], [false, true]),
            ([85, 0], [true, false]),
        ] {
            app.volume = volume;
            app.muted = muted;
            assert_eq!(warning(&mut app, None).as_deref(), Some(preview));
            assert_eq!((app.volume, app.muted), (volume, muted));
        }
        app.volume[1] = 1;
        assert!(warning(&mut app, None).is_none());
        app.volume[1] = 0;
        assert!(signal.waiting());
        warning(&mut app, Some(Key::F9));
        assert!(!signal.waiting());
        // F9 releases the preview. The worker normally acknowledges the
        // start when the first frame arrives. This mock has no frame source.
        assert_eq!(app.recorder.state(), State::Starting);
        assert!(warning(&mut app, None).is_none());
        let token = app.recorder.job.as_ref().unwrap().token;
        app.recorder.outputs.ready(token);
        assert_eq!(app.recorder.state(), State::Running);
        assert_eq!(
            warning(&mut app, None).as_deref(),
            Some("Both inputs are off. Recording without sound.")
        );
        app.muted[0] = false;
        assert!(warning(&mut app, None).is_none());
        app.muted[0] = true;
        app.recorder.stop();
        release.send(()).unwrap();
        assert!(warning(&mut app, None).is_none());
        finish(&mut app.recorder);
        assert!(warning(&mut app, None).is_none());
    }

    #[test]
    fn stop_waits_for_the_worker_and_blocks_duplicate_starts() {
        let mut recorder = Recorder::default();
        let (release, wait) = std::sync::mpsc::channel();
        recorder.launch("first".into(), [100; 2], move |signal| {
            wait.recv().unwrap();
            assert!(signal.stop_requested());
            Ok(Outcome::Saved { segments: 2 })
        });
        assert!(recorder.control().unwrap().waiting());
        assert_eq!(recorder.live_segments(), None);
        recorder.control().unwrap().start();
        assert_eq!(recorder.live_segments(), None);
        recorder.frames = 3600;
        assert_eq!(recorder.live_segments(), Some(0));
        recorder.stop();
        assert_eq!(recorder.live_segments(), Some(0));
        recorder.stop();
        recorder.launch("other".into(), [100; 2], |_| panic!());
        recorder.poll();
        assert_eq!(recorder.state(), State::Stopping);
        assert!(recorder.result.is_none());
        release.send(()).unwrap();
        finish(&mut recorder);
        assert_eq!(recorder.state(), State::Idle);
        assert_eq!(recorder.live_segments(), None);
        assert!(
            recorder
                .result
                .unwrap()
                .unwrap()
                .contains("2 MP4 file(s) in first")
        );
    }

    #[test]
    fn repeat_needs_a_new_frame_and_cannot_carry_over_to_a_later_preview() {
        for action in ["start", "cancel", "stop", "hide"] {
            let mut recorder = Recorder::default();
            let (release, wait) = std::sync::mpsc::channel();
            recorder.launch("second".into(), [100; 2], move |_| {
                wait.recv().unwrap();
                Ok(Outcome::Cancelled)
            });
            recorder.arm_repeat(None);
            recorder.poll();
            assert!(recorder.repeat_pending());
            assert!(recorder.control().unwrap().waiting());
            match action {
                "stop" => recorder.stop(),
                "hide" => recorder.disarm_repeat(),
                _ => {}
            }
            if action != "cancel" {
                recorder.fresh_preview();
                assert!(!recorder.repeat_pending());
            }
            assert_eq!(recorder.control().unwrap().waiting(), action != "start");
            release.send(()).unwrap();
            finish(&mut recorder);
            assert!(!recorder.repeat_pending());
            assert!(!recorder.has_saved_take());
            recorder.launch("manual".into(), [100; 2], |_| Ok(Outcome::Cancelled));
            recorder.fresh_preview();
            assert!(recorder.control().unwrap().waiting());
            finish(&mut recorder);
        }
    }

    #[test]
    fn a_completed_or_failed_repeat_never_exposes_a_cancelled_take_action() {
        for success in [true, false] {
            let mut recorder = Recorder::default();
            recorder.launch("second".into(), [100; 2], move |_| {
                if success {
                    Ok(Outcome::Saved { segments: 1 })
                } else {
                    Err(io::Error::other("preflight"))
                }
            });
            recorder.arm_repeat(Some("first".into()));
            finish(&mut recorder);
            assert_eq!(recorder.cancelled_repeat_folder(), None);
            assert_eq!(recorder.published_folder(), success.then_some("second"));
        }
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    fn cut_text(recorder: &Recorder) -> String {
        let mut viewer = crate::folder::Viewer::default();
        let ctx = eframe::egui::Context::default();
        let mut output = ctx.run_ui(Default::default(), |ui| {
            ui.set_width(212.0);
            viewer.first_cut(ui, recorder);
        });
        output.textures_delta.clear();
        output
            .shapes
            .into_iter()
            .filter_map(|shape| match shape.shape {
                eframe::egui::Shape::Text(t) => Some(t.galley.text().to_owned()),
                _ => None,
            })
            .collect::<Vec<_>>()
            .join(" ")
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn aac_first_cut_uses_original_setting_even_after_a_toggle() {
        let mut recorder = Recorder::default();
        for (enabled, segments) in [(false, 2), (true, 9)] {
            recorder.aac_preroll = enabled;
            recorder.launch("private-take".into(), [100; 2], move |_| {
                Ok(Outcome::Saved { segments })
            });
            assert!(cut_text(&recorder).is_empty());
            finish(&mut recorder);
            recorder.aac_preroll = !enabled;
            let text = cut_text(&recorder);
            assert!(text.contains("Show 00002.mp4"));
            assert_eq!(text.contains("three AAC packets (64 ms)"), enabled);
            assert_eq!(text.contains("how much to skip"), enabled);
            assert_eq!(text.contains("MP4 edit lists"), enabled);
            assert_eq!(text.contains("first sound"), !enabled);
            assert!(!text.contains("private-take"));
            recorder.published.as_mut().unwrap().folder = None;
            assert!(cut_text(&recorder).is_empty());
        }
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn aac_first_cut_requires_multiple_files_and_success() {
        let mut recorder = Recorder::default();
        assert!(cut_text(&recorder).is_empty());
        for outcome in [
            Ok(Outcome::Saved { segments: 1 }),
            Ok(Outcome::Saved { segments: 3 }),
            Ok(Outcome::Cancelled),
            Err(io::Error::other("interrupted")),
        ] {
            let multiple = matches!(outcome, Ok(Outcome::Saved { segments: 3 }));
            recorder.launch("private-take".into(), [100; 2], move |_| outcome);
            finish(&mut recorder);
            assert_eq!(cut_text(&recorder).is_empty(), !multiple);
        }
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn short_audio_slice_report_uses_the_joined_control() {
        let mut app = crate::Desktop::new(false);
        app.recorder.hold_period = true;
        for enabled in [true, false, true] {
            app.recorder.short_audio_slice = enabled;
            app.recorder
                .launch("private-take".into(), [100; 2], move |control| {
                    assert_eq!(control.short_audio_slice(), enabled);
                    assert!(control.linux_quantum_lock());
                    Ok(Outcome::Saved { segments: 2 })
                });
            finish(&mut app.recorder);
            assert!(app.recorder.result.as_ref().unwrap().is_ok());
            app.recorder.short_audio_slice = !enabled;
            assert_eq!(app.audio_report().contains("500 µs CPU time slice"), enabled);
        }
        app.recorder
            .launch("preview".into(), [100; 2], |_| Ok(Outcome::Cancelled));
        finish(&mut app.recorder);
        assert!(!app.recorder.saved_short_audio_slice);
        assert!(!app.audio_report().contains("500 µs CPU time slice"));
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn period_request_follows_the_saved_control_across_reselection() {
        let mut app = crate::Desktop::new(false);
        assert!(!app.recorder.hold_period);
        for enabled in [true, false, true] {
            app.recorder.hold_period = enabled;
            app.recorder.aac_preroll = true;
            app.recorder
                .launch("private-take".into(), [100; 2], move |control| {
                    assert_eq!(control.linux_quantum_lock(), enabled);
                    assert!(control.linux_aac_edits());
                    Ok(Outcome::Saved { segments: 2 })
                });
            finish(&mut app.recorder);
            assert!(app.recorder.result.as_ref().unwrap().is_ok());
            app.recorder.hold_period = !enabled;
            let report = app.audio_report();
            assert_eq!(report.contains("Requested a steady PipeWire period"), enabled);
            assert!(report.contains("AAC preroll"));
        }
        app.recorder
            .launch("preview".into(), [100; 2], |_| Ok(Outcome::Cancelled));
        finish(&mut app.recorder);
        assert!(!app.recorder.saved_period_request);
        assert!(!app.audio_report().contains("Requested a steady PipeWire period"));
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn aac_preroll_report_follows_confirmed_files_and_their_original_setting() {
        let mut app = crate::Desktop::new(false);
        for (enabled, segments, warn) in [(true, 2, true), (false, 2, false), (true, 1, false)] {
            app.recorder.aac_preroll = enabled;
            app.recorder
                .launch("private-take".into(), [100; 2], move |_| {
                    Ok(Outcome::Saved { segments })
                });
            finish(&mut app.recorder);
            app.recorder.aac_preroll = !enabled;
            let report = app.audio_report();
            assert_eq!(report.matches("AAC preroll").count(), usize::from(warn));
            assert_eq!(report.contains("three AAC packets (64 ms)"), warn);
            assert_eq!(report.contains("cut can fall inside a packet"), warn);
            assert_eq!(report.contains("MP4 edit lists"), warn);
            assert!(!report.contains("private-take"));
        }
        app.recorder
            .launch("preview".into(), [100; 2], |_| Ok(Outcome::Cancelled));
        finish(&mut app.recorder);
        assert!(!app.recorder.saved_aac_preroll);
        assert!(!app.audio_report().contains("AAC preroll"));
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn aac_preroll_survives_reselection_but_not_a_fresh_session() {
        let mut recorder = Recorder::default();
        assert!(!recorder.aac_preroll);
        for enabled in [false, true] {
            recorder.aac_preroll = enabled;
            for _ in 0..2 {
                recorder.launch("trial".into(), [100; 2], move |control| {
                    assert_eq!(control.linux_aac_edits(), enabled);
                    assert!(control.linux_aac_edit_report().is_none());
                    assert!(control.waiting());
                    Ok(Outcome::Cancelled)
                });
                finish(&mut recorder);
                assert!(recorder.result.as_ref().unwrap().is_ok());
                assert_eq!(recorder.aac_preroll, enabled);
            }
        }
        assert!(!Recorder::default().aac_preroll);
    }

    #[test]
    fn profile_changes_only_between_sessions() {
        let mut recorder = Recorder::default();
        assert_eq!(recorder.profile(), RecordingProfile::Hd30);
        recorder.set_profile(RecordingProfile::FullHd30);
        recorder.launch("profile".into(), [100; 2], |control| {
            assert_eq!(control.profile(), RecordingProfile::FullHd30);
            Ok(Outcome::Cancelled)
        });
        recorder.set_profile(RecordingProfile::Hd30);
        assert_eq!(recorder.profile(), RecordingProfile::FullHd30);
        assert!(recorder.control().unwrap().waiting());
        finish(&mut recorder);
        assert!(recorder.result.as_ref().unwrap().is_ok());
        recorder.set_profile(RecordingProfile::Hd30);
        assert_eq!(recorder.profile(), RecordingProfile::Hd30);
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn sixty_fps_control_locks_the_mode_and_keeps_the_previous_take_clock() {
        for mode in [RecordingMode::Hd60, RecordingMode::FullHd60] {
            let mut recorder = Recorder::default();
            recorder.set_mode(mode);
            recorder.keep_microphone(true);
            recorder.set_hardware(Some(Backend::Nvenc));
            recorder.launch("test".into(), [100; 2], move |control| {
                assert_eq!(control.mode(), mode);
                assert!(control.waiting());
                assert_eq!(control.required_backend(), Some(Backend::Nvenc));
                Ok(Outcome::Cancelled)
            });
            recorder.set_profile(RecordingProfile::Hd30);
            assert_eq!(recorder.mode(), mode);
            finish(&mut recorder);
            assert!(recorder.result.as_ref().unwrap().is_ok());
            recorder.frames = 119;
            assert_eq!(recorder.elapsed_seconds(), 1);
            recorder.set_profile(RecordingProfile::Hd30);
            assert_eq!(recorder.mode(), RecordingMode::Hd30);
            assert_eq!(recorder.elapsed_seconds(), 1);
        }
    }

    #[test]
    fn zero_segment_length_never_opens_a_picker() {
        let mut recorder = Recorder::default();
        recorder.select(".", true, 5, 0, [100; 2]);
        assert!(recorder.control().is_none());
        assert!(recorder.result.unwrap().unwrap_err().contains("segment"));
    }

    #[cfg(any(
        windows,
        all(target_os = "linux", feature = "linux-recording"),
        all(target_os = "macos", feature = "macos-recording")
    ))]
    #[test]
    fn microphone_selection_survives_a_retry_and_repeat_until_released() {
        let mut recorder = Recorder::default();
        assert!(recorder.fixed_microphone().is_none());
        recorder.keep_microphone(true);
        let selected = std::sync::Arc::downgrade(recorder.microphone.as_ref().unwrap());
        recorder.launch("failed".into(), [100; 2], |_| {
            Err(io::ErrorKind::BrokenPipe.into())
        });
        assert_eq!(selected.strong_count(), 2);
        recorder.keep_microphone(false);
        finish(&mut recorder);
        assert_eq!(selected.strong_count(), 1);
        recorder.set_profile(RecordingProfile::FullHd30);
        recorder.keep_microphone(true);
        recorder.launch("retry".into(), [0, 50], |control| {
            assert!(control.waiting() && !control.stop_requested());
            assert_eq!(control.profile(), RecordingProfile::FullHd30);
            Ok(Outcome::Saved { segments: 1 })
        });
        assert_eq!(selected.strong_count(), 2);
        finish(&mut recorder);
        assert!(recorder.has_saved_take());
        recorder.launch("repeat".into(), [0, 50], |_| Ok(Outcome::Cancelled));
        recorder.arm_repeat(None);
        assert_eq!(selected.strong_count(), 2);
        finish(&mut recorder);
        assert!(!recorder.fixed_microphone().unwrap().is_bound());
        recorder.keep_microphone(false);
        assert!(selected.upgrade().is_none());
        recorder.keep_microphone(true);
        assert!(!recorder.fixed_microphone().unwrap().is_bound());
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn audio_setting_changes_clear_pending_latency_action_without_applying_it() {
        use studio_platform::linux::audio::AudioLatency::{Frames960, Frames1024};

        let mut recorder = Recorder::default();
        recorder.set_audio_latency(Frames960);
        recorder.latency_suggestion = Some(Frames1024);
        recorder.keep_microphone(false);
        recorder.set_hardware(None);
        assert_eq!(recorder.latency_suggestion, Some(Frames1024));
        recorder.keep_microphone(true);
        assert!(recorder.latency_suggestion.is_none());
        recorder.latency_suggestion = Some(Frames1024);
        recorder.set_hardware(Some(Backend::Nvenc));
        assert!(recorder.latency_suggestion.is_none());
        assert!(recorder.fixed_microphone().is_some());
        assert_eq!(recorder.audio_latency(), Frames960);
    }

    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    #[test]
    fn fixed_microphone_preserves_required_encoder_and_explicit_software_retry() {
        let mut recorder = Recorder::default();
        recorder.keep_microphone(true);
        let pin = std::sync::Arc::downgrade(recorder.microphone.as_ref().unwrap());
        for backend in Backend::ALL.into_iter().map(Some).chain([None]) {
            recorder.set_hardware(backend);
            let control = recorder.preview_control();
            assert!(control.waiting());
            assert_eq!(control.required_backend(), backend);
            assert_eq!(pin.strong_count(), 2);
        }
    }

    #[test]
    fn failure_and_cancellation_are_distinct_and_permit_retry() {
        let mut recorder = Recorder::default();
        recorder.select(" ", true, 5, 300, [100; 2]);
        assert!(recorder.control().is_none());
        assert!(recorder.result.take().unwrap().is_err());
        recorder.launch("bad".into(), [100; 2], |_| {
            Err(io::Error::other("disk full"))
        });
        finish(&mut recorder);
        assert_eq!(recorder.state(), State::Failed(Failure::Backend));
        assert_eq!(recorder.result.take().unwrap().unwrap_err(), "disk full");
        recorder.launch("next".into(), [100; 2], |_| Ok(Outcome::Cancelled));
        finish(&mut recorder);
        assert_eq!(recorder.state(), State::Idle);
        assert!(recorder.result.unwrap().unwrap().contains("Cancelled"));
    }
    #[test]
    fn repeat_selection_never_reuses_a_timestamp_even_after_clock_rollback() {
        let mut recorder = Recorder::default();
        let now = UNIX_EPOCH + Duration::from_millis(123);
        for (parent, time, stamp) in [
            ("first", now, 123),
            ("first", now, 124),
            ("first", UNIX_EPOCH, 125),
            ("new", now + Duration::from_secs(1), 1123),
        ] {
            assert_eq!(
                recorder.next_path(parent, time),
                PathBuf::from(parent).join(format!("RustStudio-{stamp}"))
            );
        }
    }

    #[test]
    fn stop_time_rounds_up_and_flags_only_missed_targets() {
        for (ns, text) in [
            (1, "1 ms"),
            (113_811_000, "114 ms"),
            (5_000_000_000, "5000 ms"),
            (5_000_000_001, "5001 ms (over 5 s)"),
        ] {
            assert_eq!(
                stop_duration_label(Duration::from_nanos(ns)),
                format!("Stop to final MP4  ·  {text}")
            );
        }
    }

    #[test]
    fn video_summary_truncates_submillisecond_time_without_wrapping_hours() {
        assert_eq!(
            video_duration_label(Duration::from_nanos(16_666_666)),
            "Saved video  ·  00:00:00.016"
        );
        assert_eq!(
            video_duration_label(Duration::from_secs(360_001)),
            "Saved video  ·  100:00:01.000"
        );
    }

    #[test]
    fn saved_gap_shows_file_local_time_and_copies_only_numbered_files() {
        use eframe::egui::{Context, OutputCommand, Shape};
        let ctx = Context::default();
        let mut app = crate::Desktop::new(false);
        app.recorder.result = Some(Ok("Saved".into()));
        app.recorder.missing = [0, 200];
        app.recorder.saved_incomplete_gap = Some(46428..46628);
        app.recorder.published = Some(Published {
            input_gap: Some(studio_recorder::InputGapPublication {
                published_frames: 200,
                outside_frames: 0,
                span: Some(studio_core::recording::PublishedAudioSpan {
                    first: NonZeroU32::MIN,
                    start: 48028,
                    last: NonZeroU32::new(2).unwrap(),
                    end: 100,
                    frames: 200,
                }),
            }),
            video_duration: Duration::from_secs(3),
            count: NonZeroU32::new(3).unwrap(),
            mode: RecordingMode::Hd60,
            folder: Some("private/舊資料夾".into()),
        });
        app.folder = "private/next".into();
        app.recorder.set_mode(RecordingMode::FullHd30);
        let (frame, _) = crate::draw(&ctx, &mut app, None, false);
        assert!(frame.platform_output.commands.is_empty());
        for label in [
            "Input gap  ·  00001.mp4 at 00:00:01.000 through 00002.mp4",
            "Show gap file",
        ] {
            assert!(frame.shapes.iter().any(|s| matches!(&s.shape, Shape::Text(t)
                if t.galley.text()==label && s.clip_rect.contains(t.visual_bounding_rect().center()))), "{label}");
        }
        let clicked = crate::retry::click_text(&ctx, &mut app, "Copy audio report");
        let report = clicked
            .platform_output
            .commands
            .iter()
            .find_map(|cmd| match cmd {
                OutputCommand::CopyText(text) => Some(text),
                _ => None,
            })
            .unwrap();
        assert!(report.contains("Published input gap  ·  00001.mp4 frame 48028 to 00002.mp4 frame 100 (end excluded)  ·  200 stereo frames"));
        assert!(!report.contains("private") && !report.contains("00003.mp4"));
        app.recorder.select("", true, 1, 1, [100; 2]);
        let (frame, _) = crate::draw(&ctx, &mut app, None, false);
        assert!(
            !frame
                .shapes
                .iter()
                .any(|s| matches!(&s.shape, Shape::Text(t) if
            t.galley.text().contains("Show gap file") || t.galley.text().contains("00001.mp4 at")))
        );
    }

    #[test]
    fn unpublished_gap_has_no_file_action_even_in_a_verified_folder() {
        use eframe::egui::{Context, Shape};
        let ctx = Context::default();
        let mut app = crate::Desktop::new(false);
        app.recorder.result = Some(Err("Input stalled".into()));
        app.recorder.published = Some(Published {
            input_gap: Some(studio_recorder::InputGapPublication {
                published_frames: 0,
                outside_frames: 1536,
                span: None,
            }),
            video_duration: Duration::from_secs(1),
            count: NonZeroU32::MIN,
            mode: RecordingMode::Hd30,
            folder: Some("first".into()),
        });
        let (frame, _) = crate::draw(&ctx, &mut app, None, false);
        let has = |text| {
            frame.shapes.iter().any(|s| {
                matches!(&s.shape, Shape::Text(t)
            if t.galley.text() == text && s.clip_rect.contains_rect(t.visual_bounding_rect()))
            })
        };
        assert!(has(
            "Longest input gap  ·  0 ms in saved video  ·  32 ms outside"
        ));
        assert!(has("Show in folder"));
        assert!(!has("Show gap file"));
    }

    #[test]
    fn moved_folder_keeps_the_original_summary_without_a_stale_copy_action() {
        use eframe::egui;
        let ctx = egui::Context::default();
        let mut app = crate::Desktop::new(false);
        app.recorder.result = Some(Err("Recording folder moved".into()));
        app.recorder.published = Some(Published {
            input_gap: Some(studio_recorder::InputGapPublication {
                published_frames: 48,
                outside_frames: 49,
                span: Some(studio_core::recording::PublishedAudioSpan {
                    first: NonZeroU32::MIN,
                    start: 0,
                    last: NonZeroU32::MIN,
                    end: 48,
                    frames: 48,
                }),
            }),
            video_duration: Duration::from_millis(3_723_456),
            count: NonZeroU32::new(12).unwrap(),
            mode: RecordingMode::FullHd60,
            folder: None,
        });
        app.recorder.set_mode(RecordingMode::Hd30);
        let visible = |app: &mut crate::Desktop, expected: &str| {
            let (frame, _) = crate::draw(&ctx, app, None, false);
            let has = |label: &str| {
                frame.shapes.iter().any(|s| {
                matches!(&s.shape, egui::Shape::Text(t)
                  if t.galley.text() == label && s.clip_rect.contains_rect(t.visual_bounding_rect()))
            })
            };
            assert!(has(expected), "{expected}");
            assert!(has("Folder location unverified"));
            assert!(has(
                "Longest input gap  ·  1 ms in saved video  ·  2 ms outside"
            ));
            assert!(has("Input gap  ·  00001.mp4 at 00:00:00.000"));
            assert!(!has("Show gap file") && !has("Show earlier gap file"));
            assert!(has("Saved video  ·  01:02:03.456"));
            assert!(!has("Copy folder path") && !has("Copy previous folder path"));
            assert!(!has("Show in folder") && !has("Show earlier MP4"));
            assert!(frame.platform_output.commands.is_empty());
        };
        visible(
            &mut app,
            "Before interruption  ·  1080p60  ·  12 MP4s saved  ·  Latest 00012.mp4",
        );
        app.recorder.select("", true, 1, 1, [100; 2]);
        assert!(app.recorder.interrupted_files().is_none());
        visible(
            &mut app,
            "Earlier take  ·  1080p60  ·  12 MP4s saved  ·  Latest 00012.mp4",
        );
    }

    #[test]
    fn saved_report_is_opt_in_and_uses_the_original_take_until_next_attempt() {
        use crate::retry::click_text;
        use eframe::egui::{Context, OutputCommand, Shape};
        let ctx = Context::default();
        ctx.all_styles_mut(|style| style.animation_time = 0.0);
        let mut app = crate::Desktop::new(false);
        let report = "Saved take  ·  1080p30  ·  OpenH264 (software) + VisualOn AAC\nEncoder worker: 60 frames";
        app.recorder.launch("private-folder".into(), [100; 2], |_| {
            Ok(Outcome::Saved { segments: 1 })
        });
        finish(&mut app.recorder);
        assert!(app.recorder.has_saved_take());
        // A worker with no timings must not offer an empty report.
        let visible = |app: &mut crate::Desktop| {
            let (frame, _) = crate::draw(&ctx, app, None, false);
            assert!(frame.platform_output.commands.is_empty());
            frame.shapes.iter().any(|s| matches!(&s.shape, Shape::Text(t)
                if t.galley.text() == "Encoder report" && s.clip_rect.contains_rect(t.visual_bounding_rect())))
        };
        assert!(!visible(&mut app));
        app.recorder.encoder_report = Some(report.into());
        app.recorder.set_mode(RecordingMode::Hd30);
        assert!(visible(&mut app));
        let opened = click_text(&ctx, &mut app, "Encoder report");
        assert!(opened.platform_output.commands.is_empty());
        let copied = click_text(&ctx, &mut app, "Copy encoder report");
        assert!(matches!(copied.platform_output.commands.as_slice(),
            [OutputCommand::CopyText(text)] if text == report));
        app.recorder
            .launch("next".into(), [100; 2], |_| Ok(Outcome::Cancelled));
        assert!(app.recorder.encoder_report.is_none());
        finish(&mut app.recorder);
        assert!(!visible(&mut app));
    }

    #[test]
    fn a_rejected_destination_with_queued_frames_preserves_the_earlier_report() {
        let tmp = tempfile::tempdir().unwrap();
        let mut r = Recorder {
            frames: 12,
            result: Some(Err("earlier recording".into())),
            ..Default::default()
        };
        for kind in [io::ErrorKind::PermissionDenied, io::ErrorKind::StorageFull] {
            let path = tmp.path().join("take");
            r.launch(path.clone(), [100; 2], move |_| {
                studio_core::recording::RecordingSession::new(&path)?.prepare_live(
                    30,
                    move |_| {
                        if kind == io::ErrorKind::StorageFull {
                            Ok(0)
                        } else {
                            Err(kind.into())
                        }
                    },
                )?;
                panic!("destination should have been rejected")
            });
            finish(&mut r);
            assert!(r.result.as_ref().unwrap().is_err());
            // The encoder may receive frames before it tries to open the folder.
            r.frames = 3;
            r.reset_attempt();
            assert_eq!(
                r.previous_failure.as_ref().unwrap().message,
                "earlier recording"
            );
        }
        r.frames = 1;
        r.result = Some(Err("new capture failure".into()));
        r.reset_attempt();
        assert_eq!(r.previous_failure.unwrap().message, "new capture failure");
    }

    #[test]
    fn retry_keeps_the_last_failed_take_across_validation_preview_and_save() {
        let mut r = Recorder {
            result: Some(Err("old recording".into())),
            encoder_report: Some("interrupted".into()),
            interrupted_audio: Some("old audio".into()),
            published: Some(Published {
                input_gap: None,
                video_duration: Duration::from_secs(2),
                count: NonZeroU32::new(2).unwrap(),
                mode: RecordingMode::FullHd30,
                folder: Some("first".into()),
            }),
            frames: 42,
            ..Default::default()
        };
        r.select("", true, 1, 2, [100; 2]);
        assert_eq!(
            r.previous_failure.as_ref().unwrap().message,
            "old recording"
        );
        assert_eq!(r.frames, 0);
        assert!(r.encoder_report.is_none());
        r.launch("busy".into(), [0, 80], |_| {
            Err(io::Error::other("preflight"))
        });
        finish(&mut r);
        r.launch("cancel".into(), [0, 80], |control| {
            assert!(control.waiting());
            assert!(!control.stop_requested());
            Ok(Outcome::Cancelled)
        });
        assert_eq!(
            r.previous_failure.as_ref().unwrap().message,
            "old recording"
        );
        finish(&mut r);
        assert!(
            r.result
                .as_ref()
                .unwrap()
                .as_ref()
                .unwrap()
                .contains("Earlier recording files are unchanged")
        );
        r.launch("saved".into(), [0, 80], |_| {
            Ok(Outcome::Saved { segments: 1 })
        });
        finish(&mut r);
        assert!(
            r.result
                .as_ref()
                .unwrap()
                .as_ref()
                .unwrap()
                .contains("saved")
        );
        assert_eq!(
            r.previous_failure.as_ref().unwrap().message,
            "old recording"
        );
        assert_eq!(r.published_folder(), Some("saved"));
        assert!(r.interrupted_audio.is_none());
        assert_eq!(
            r.previous_failure.as_ref().unwrap().audio_report.as_deref(),
            Some("old audio")
        );
        assert!(r.encoder_report.is_none());
        assert_eq!(
            r.previous_failure
                .as_ref()
                .unwrap()
                .encoder_report
                .as_deref(),
            Some("interrupted")
        );
        assert!(r.interrupted_files().is_none());
        let earlier = r
            .previous_failure
            .as_ref()
            .unwrap()
            .published
            .as_ref()
            .unwrap();
        assert_eq!(earlier.folder(), Some("first"));
        assert_eq!(earlier.count.get(), 2);
        assert_eq!(earlier.video_duration, Duration::from_secs(2));
        assert_eq!(earlier.mode, RecordingMode::FullHd30);
        r.published = None;
        r.frames = 10;
        r.result = Some(Err("new failure".into()));
        r.launch("next".into(), [100; 2], |_| Ok(Outcome::Cancelled));
        finish(&mut r);
        assert_eq!(r.previous_failure.as_ref().unwrap().message, "new failure");
        let last = r.previous_failure.unwrap();
        assert!(last.published.is_none());
        assert!(last.encoder_report.is_none());
        assert!(last.audio_report.is_none());
    }
    #[cfg(any(
        windows,
        all(target_os = "linux", feature = "linux-recording"),
        all(target_os = "macos", feature = "macos-recording")
    ))]
    #[test]
    fn fixed_capture_advice_follows_the_pin_and_only_the_affected_input() {
        use studio_recorder::DeliveryStall;
        let mut recorder = Recorder::default();
        recorder.keep_microphone(true);
        for (stall, hint) in [
            (DeliveryStall::Microphone, "original microphone"),
            (DeliveryStall::Screen, "screen sharing"),
            (DeliveryStall::Playback, "playback device"),
        ] {
            recorder.launch("fixed".into(), [100; 2], move |_| {
                Err(io::Error::new(io::ErrorKind::TimedOut, stall))
            });
            finish(&mut recorder);
            assert!(recorder.retry_hint.unwrap().contains(hint));
            assert!(!recorder.failed_microphone_pin);
        }
        recorder.keep_microphone(false);
        recorder.launch("default".into(), [100; 2], |_| {
            Err(io::Error::new(
                io::ErrorKind::TimedOut,
                DeliveryStall::Microphone,
            ))
        });
        finish(&mut recorder);
        assert!(recorder.retry_hint.unwrap().contains("default input"));
    }

    #[test]
    #[cfg(any(windows, all(target_os = "macos", feature = "macos-recording")))]
    fn only_a_verified_input_failure_offers_to_release_the_pin() {
        use studio_platform::FixedMicrophoneError;
        let mut recorder = Recorder::default();
        recorder.keep_microphone(true);
        for (error, offer) in [
            (
                io::Error::new(
                    io::ErrorKind::NotFound,
                    FixedMicrophoneError::Unavailable(io::ErrorKind::NotFound.into()),
                ),
                true,
            ),
            (io::Error::from(io::ErrorKind::PermissionDenied), false),
            (io::Error::other(FixedMicrophoneError::Changed), true),
            (
                io::Error::other(FixedMicrophoneError::Changed.to_string()),
                false,
            ),
            (io::Error::from(io::ErrorKind::NotFound), false),
        ] {
            recorder.launch("fixed".into(), [100; 2], move |_| Err(error));
            finish(&mut recorder);
            assert_eq!(recorder.failed_microphone_pin, offer);
            assert!(recorder.fixed_microphone().is_some());
            if offer {
                assert!(recorder.retry_hint.unwrap().contains("original"));
                assert!(recorder.folder_recovery.is_none());
            }
        }
    }

    #[test]
    #[cfg(all(target_os = "linux", feature = "linux-recording"))]
    fn pipewire_advice_follows_the_failed_take_without_changing_the_device() {
        use studio_platform::linux::audio::AudioFailure;
        let mut recorder = Recorder::default();
        recorder.keep_microphone(true);
        for (error, expected, allow_release) in [
            (
                AudioFailure::AccessDenied(io::ErrorKind::PermissionDenied.into()),
                "audio capture permissions",
                false,
            ),
            (AudioFailure::Service, "PipeWire is running", false),
            (
                AudioFailure::FixedMicrophone,
                "original microphone source",
                true,
            ),
            (AudioFailure::MicrophoneRemoved, "no longer available", true),
            (
                AudioFailure::MicrophoneServerChanged,
                "service changed",
                true,
            ),
            (AudioFailure::MicrophoneRouteChanged, "both channels", true),
        ] {
            recorder.launch("failed".into(), [100; 2], move |_| Err(error.into()));
            finish(&mut recorder);
            assert!(recorder.retry_hint.unwrap().contains(expected));
            assert_eq!(recorder.failed_microphone_pin, allow_release);
            assert!(recorder.fixed_microphone().is_some());
            assert!(recorder.folder_recovery.is_none());
        }
        recorder.launch("new".into(), [100; 2], |_| Ok(Outcome::Cancelled));
        finish(&mut recorder);
        assert!(recorder.retry_hint.is_none());
        assert!(recorder.fixed_microphone().is_some());
    }

    #[test]
    fn recovery_advice_distinguishes_the_input_from_storage_or_driver_errors() {
        use studio_recorder::DeliveryStall;
        let mut recorder = Recorder::default();
        for (source, keyword) in [
            (DeliveryStall::Screen, "screen sharing"),
            (DeliveryStall::Playback, "playback device"),
            (DeliveryStall::Microphone, "microphone"),
        ] {
            recorder.launch("first".into(), [100; 2], move |_| Err(source.pipewire()));
            finish(&mut recorder);
            assert!(recorder.retry_hint.unwrap().contains(keyword));
            recorder.launch("second".into(), [100; 2], |_| {
                Err(io::ErrorKind::StorageFull.into())
            });
            finish(&mut recorder);
            assert_eq!(recorder.retry_hint, None);
        }
    }
}
