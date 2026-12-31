//! Shared software playout for recording and diagnostics. Only run after the portal has selected video.
mod lag;
#[cfg(all(test, feature = "linux-codecs"))]
mod queue_history;
mod timing;
mod overlay_cost;
use crate::{
    audio_probe::{AudioReport, Inputs, InterruptedDispatch},
    playout::{Audio, Pictures},
};
use lag::ClockEvent;
use std::{
    io,
    num::NonZeroU32,
    sync::Arc,
    time::{Duration, Instant},
};
use studio_media::{SAMPLE_RATE, Stereo, codec::RecordingMode};
use studio_platform::Yuv420Layout;
use studio_platform::linux::{
    video::{FeedStats, FrameTiming, SoftwareFeed, SoftwareFrame, with_timed_layout_feed},
    with_selection,
};
use timing::Timing;

use crate::PlayoutDeadline;
use crate::playout::{MAX_LATENESS, deadline_error};
const HISTORY: u64 = SAMPLE_RATE as u64 / 5;

// Report the first observed crossing. A poll can start too late for any
// work in that pass to meet the deadline, even when the poll is quick.
fn deadline_stage(slot: u32, due: Instant, start: Instant, polled: Instant) -> PlayoutDeadline {
    let limit = due + MAX_LATENESS;
    if start > limit {
        PlayoutDeadline::BeforePoll(slot)
    } else if polled > limit {
        PlayoutDeadline::AudioPoll(slot)
    } else {
        PlayoutDeadline::VideoProcessing(slot)
    }
}

fn hardware_factory(control: &crate::Control) -> Option<&'static str> {
    match control.encoder() {
        Some(crate::RecordingEncoder::LinuxHardware { factory, .. }) => Some(factory),
        _ => None,
    }
}

/// Called after timing the failed poll but before choosing or mixing this slot.
/// Only an uninterrupted recording prefix can be sealed by the encoder.
pub(super) fn missed_wake(
    control: &crate::Control,
    mode: RecordingMode,
    stage: PlayoutDeadline,
    excess: Duration,
) -> io::Error {
    let error = deadline_error(mode, hardware_factory(control), stage, excess);
    #[cfg(feature = "linux-codecs")]
    if let PlayoutDeadline::BeforePoll(slot)
    | PlayoutDeadline::AudioPoll(slot)
    | PlayoutDeadline::VideoProcessing(slot) = stage
        && slot != 0
        && control.frames() == slot
        && control.mode() == mode
        && !control.waiting()
    {
        return crate::encoder_queue::preserve_submitted(error);
    }
    error
}

fn sample_time(header: Option<FrameTiming>) -> io::Result<u64> {
    header
        .and_then(|h| h.pts)
        .and_then(|pts| pts.rescale(NonZeroU32::new(SAMPLE_RATE).unwrap()))
        .and_then(|stamp| u64::try_from(stamp.ticks).ok())
        .ok_or_else(|| {
            io::Error::new(
                io::ErrorKind::InvalidData,
                "missing or invalid PipeWire video PTS",
            )
        })
}

#[derive(Clone, Copy, Default)]
struct Delivery {
    conversion: Duration,
    queued: Duration,
}

impl Delivery {
    fn explains_lag(self, distance: u64) -> bool {
        let local = self.conversion.saturating_add(self.queued);
        u128::from(distance - HISTORY) * 1_000_000_000 < local.as_nanos() * u128::from(SAMPLE_RATE)
    }
}

impl std::fmt::Display for Delivery {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(
            f,
            "conversion {:.3} ms, ready queue {:.3} ms",
            self.conversion.as_secs_f64() * 1000.0,
            self.queued.as_secs_f64() * 1000.0
        )
    }
}

#[derive(Clone, Copy)]
struct StartupPicture {
    stamp: u64,
    delivery: Delivery,
}

/// One audio observation and the images ready at its cutoff. Keep only
/// timing so the frame lease can be returned at once.
struct VideoPoll {
    audio: u64,
    next_slot: u32,
    rejected_start: Option<StartupPicture>,
}

impl VideoPoll {
    fn new(audio: u64, next_slot: u32) -> Self {
        Self {
            audio,
            next_slot,
            rejected_start: None,
        }
    }

    fn finish(self, sync: &SyncClock) -> io::Result<()> {
        match self.rejected_start {
            Some(picture) => Err(sync.initial_error(
                self.audio,
                picture,
                "No newer picture was ready at this audio poll.",
            )),
            None => Ok(()),
        }
    }
}

#[derive(Default)]
struct SyncClock {
    mode: RecordingMode,
    hardware: Option<&'static str>,
    audio_start: Option<u64>,
    replaced_start: Option<StartupPicture>,
    origin: Option<u64>,
    last: Option<u64>,
    skipped_last: bool,
    expired: u64,
    peak_offset: i64,
    delivery: Delivery,
}

impl SyncClock {
    fn for_session(mode: RecordingMode, control: &crate::Control) -> Self {
        Self {
            hardware: hardware_factory(control),
            ..Self::new(mode)
        }
    }

    fn new(mode: RecordingMode) -> Self {
        Self {
            mode,
            ..Self::default()
        }
    }

    fn history_message(distance: u64) -> String {
        let ms = distance as f64 * 1000.0 / f64::from(SAMPLE_RATE);
        format!("PipeWire video and audio clocks outside 200 ms history: video PTS {ms:.3} ms")
    }

    fn lag_error(&self, distance: u64, delivery: Delivery, reason: &str) -> io::Error {
        let detail = format!(
            "{} behind latest audio ({delivery}). {reason} Check video source delivery.",
            Self::history_message(distance)
        );
        // Input lag alone cannot diagnose a hardware encoder failure.
        let error = if let Some(factory) = self.hardware {
            io::Error::other(format!("{detail} Active encoder: {factory}."))
        } else {
            crate::recovery::load_error(self.mode, io::ErrorKind::Other, detail)
        };
        // This picture has not entered the selector or the mixer.
        #[cfg(feature = "linux-codecs")]
        let error = crate::encoder_queue::preserve_submitted(error);
        error
    }

    fn initial_error(&self, audio: u64, picture: StartupPicture, reason: &str) -> io::Error {
        self.lag_error(
            audio - picture.stamp,
            picture.delivery,
            &format!("The initial picture did not align. {reason}"),
        )
    }

    /// Only a later picture in this bounded drain can establish the epoch.
    /// After alignment allow one isolated discard of an already played slot.
    fn observe_lag(
        &mut self,
        poll: &mut VideoPoll,
        stamp: u64,
        delivery: Delivery,
        discontinuity: bool,
    ) -> io::Result<()> {
        let distance = poll.audio - stamp;
        let Some(origin) = self.origin else {
            if let Some(first) = poll.rejected_start {
                return Err(self.initial_error(
                    poll.audio,
                    first,
                    "The next distinct picture was also late.",
                ));
            }
            let picture = StartupPicture { stamp, delivery };
            let reason = if discontinuity {
                "The initial picture signaled a discontinuity."
            } else if distance >= 2 * HISTORY {
                "Lag reached 400 ms."
            } else if !delivery.explains_lag(distance) {
                "Conversion and queue time do not explain the lag."
            } else {
                poll.rejected_start = Some(picture);
                return Ok(());
            };
            return Err(self.initial_error(poll.audio, picture, reason));
        };
        let picture = (stamp - origin) / u64::from(self.mode.ticks_per_frame());
        let next_slot = poll.next_slot;
        let reason = if distance >= 2 * HISTORY {
            "Lag reached 400 ms."
        } else if self.skipped_last {
            "The previous distinct picture was already discarded."
        } else if picture >= u64::from(next_slot) {
            "This slot has not played yet."
        } else if !delivery.explains_lag(distance) {
            "Conversion and queue time do not explain the lag."
        } else {
            self.last = Some(stamp);
            self.skipped_last = true;
            self.expired += 1;
            return Ok(());
        };
        Err(self.lag_error(
            distance,
            delivery,
            &format!("Picture slot {picture}, next output slot {next_slot}. {reason}"),
        ))
    }

    #[cfg(test)]
    fn observe(
        &mut self,
        header: Option<FrameTiming>,
        audio: u64,
        delivery: Delivery,
        next_slot: u32,
    ) -> io::Result<Option<u64>> {
        let mut poll = VideoPoll::new(audio, next_slot);
        let elapsed = self.observe_timed(header, &mut poll, delivery, |_, _| {})?;
        poll.finish(self)?;
        Ok(elapsed)
    }

    /// Allow startup pictures to predate the second audio endpoint. Once
    /// aligned, reject clock changes instead of silently rebasing one track.
    fn observe_timed(
        &mut self,
        header: Option<FrameTiming>,
        poll: &mut VideoPoll,
        delivery: Delivery,
        on_picture: impl FnOnce(u64, ClockEvent),
    ) -> io::Result<Option<u64>> {
        let audio = poll.audio;
        let first = *self.audio_start.get_or_insert(audio);
        let stamp = sample_time(header)?;
        let pending = poll.rejected_start.map(|picture| picture.stamp);
        let discontinuity = header.is_some_and(|h| h.discontinuity);
        if let Some(last) = self.last.or(pending) {
            if discontinuity || stamp < last {
                return Err(io::Error::other("PipeWire video clock discontinuity"));
            }
            if stamp == last {
                return Ok(None);
            }
        } else if stamp < first {
            return Ok(None);
        }
        let distance = audio.abs_diff(stamp);
        if distance >= HISTORY {
            let result = if stamp < audio {
                self.observe_lag(poll, stamp, delivery, discontinuity)
            } else {
                Err(io::Error::other(format!(
                    "{} ahead of latest audio ({delivery}). Check system audio and microphone routing.",
                    Self::history_message(distance)
                )))
            };
            if self.origin.is_some() {
                let event = if result.is_err() {
                    ClockEvent::Rejected
                } else {
                    ClockEvent::Discarded
                };
                on_picture(stamp, event);
            }
            return result.map(|()| None);
        }
        if self.origin.is_none() {
            self.replaced_start = poll.rejected_start.take();
        }
        let peak = self.last.is_none() || distance > self.peak_offset.unsigned_abs();
        if peak || self.skipped_last {
            on_picture(stamp, ClockEvent::Accepted { peak });
        }
        if peak {
            // HISTORY bounds the difference even for large absolute timestamps.
            self.peak_offset = if stamp >= audio {
                distance as i64
            } else {
                -(distance as i64)
            };
            self.delivery = delivery;
        }
        self.last = Some(stamp);
        self.skipped_last = false;
        Ok(Some(stamp - *self.origin.get_or_insert(stamp)))
    }
}

/// Compare media timestamps only. Arrival and conversion can be delayed
/// without changing which picture was paired with the first audio sample.
#[derive(Default)]
struct SelectionStats {
    mode: RecordingMode,
    pictures: crate::control::PictureTracker,
    max_lead: u64,
    max_lag: u64,
}

impl SelectionStats {
    fn observe(&mut self, slot: u32, stamp: u64) {
        let start = u64::from(slot) * u64::from(self.mode.ticks_per_frame());
        self.max_lead = self.max_lead.max(stamp.saturating_sub(start));
        self.max_lag = self.max_lag.max(start.saturating_sub(stamp));
        self.pictures.observe(stamp);
    }
}

pub struct Report {
    mode: RecordingMode,
    pub frames: u32,
    audio: AudioReport,
    selection: SelectionStats,
    timing: Timing,
    feed: FeedStats,
    expired: u64,
    peak_offset: i64,
    delivery: Delivery,
}

pub struct Interval {
    pub picture: Arc<SoftwareFrame>,
    pub samples: Arc<[Stereo]>,
}

// One interval being mixed, one being encoded and the bounded queue.
// Preview and synchronous probes only ever need the first slot.
#[cfg(feature = "linux-codecs")]
const AUDIO_BUFFERS: usize = studio_platform::linux::video::ENCODER_QUEUE_CAPACITY + 2;
#[cfg(not(feature = "linux-codecs"))]
const AUDIO_BUFFERS: usize = 1;

struct IntervalBuffers {
    frames: usize,
    slots: [Option<Arc<[Stereo]>>; AUDIO_BUFFERS],
}

impl IntervalBuffers {
    fn new(mode: RecordingMode) -> Self {
        Self {
            frames: mode.ticks_per_frame() as usize,
            slots: Default::default(),
        }
    }

    fn fill(
        &mut self,
        audio: &mut Audio,
        mix: impl FnMut(u64) -> io::Result<studio_core::audio::MixBlock>,
    ) -> io::Result<(Arc<[Stereo]>, Option<studio_core::audio::Clipping>)> {
        for slot in &mut self.slots {
            let samples = slot.get_or_insert_with(|| vec![[0.0; 2]; self.frames].into());
            // A retained interval stays immutable until the worker releases it.
            if let Some(output) = Arc::get_mut(samples) {
                audio.fill(output, mix)?;
                let clipping = studio_core::audio::limit_interval(output);
                return Ok((Arc::clone(samples), clipping));
            }
        }
        Err(io::Error::other("audio interval pool exhausted"))
    }
}

/// Measure from the common epoch, including the 50 ms audio lookahead.
/// Rounding each slot independently avoids accumulating fractional-frame drift.
fn playout_offset(mode: RecordingMode, slot: u32) -> Duration {
    Duration::from_millis(50)
        + Duration::from_nanos((u64::from(slot) + 1) * 1_000_000_000 / u64::from(mode.fps()))
}

/// Both inputs may already have advanced while the first picture was being
/// converted. Count only their common progress towards the first deadline.
/// Keep the media origin unchanged and never start with a deadline in the past.
fn startup_advance(mode: RecordingMode, origin: u64, packet_starts: [Option<u64>; 2]) -> Duration {
    let [Some(system), Some(mic)] = packet_starts else {
        return Duration::ZERO;
    };
    let lead = system.min(mic).saturating_sub(origin).min(HISTORY);
    Duration::from_nanos(lead * 1_000_000_000 / u64::from(SAMPLE_RATE)).min(playout_offset(mode, 0))
}

fn play(
    feed: &SoftwareFeed,
    timing: &mut Timing,
    frames: u32,
    control: &crate::control::Control,
    interrupted: &mut Option<InterruptedDispatch>,
    consume: impl FnMut(Interval, &mut Inputs, Instant) -> io::Result<()>,
) -> io::Result<Option<Report>> {
    if control.stopping(0) {
        return Ok(None);
    }
    let mut devices = Inputs::open(control)?;
    let outcome = play_active(feed, timing, frames, control, &mut devices, consume);
    #[cfg(feature = "linux-codecs")]
    let outcome = outcome.map_err(crate::encoder_queue::capture_failure);
    let outcome = studio_platform::after_capture_cleanup(outcome, [devices.shutdown()]);
    timing.publish_wake(control);
    devices.report_private_tones();
    if outcome.is_err() && control.trace_recording_gaps() && !control.waiting() {
        *interrupted = devices.report_interrupted_deliveries();
    }
    let Some((slot, selection, sync)) = outcome? else {
        return Ok(None);
    };
    Ok(Some(Report {
        mode: timing.mode,
        frames: slot,
        audio: devices.finish(u64::from(slot) * u64::from(timing.mode.ticks_per_frame()))?,
        selection,
        timing: *timing,
        feed: feed.stats()?,
        expired: sync.expired,
        peak_offset: sync.peak_offset,
        delivery: sync.delivery,
    }))
}

// Leave future pictures in the bounded feed until a pending slot opens.
// Even with no room for a lease, surface native errors on this poll.
fn next_ready<T: Clone, F>(
    pictures: &mut Pictures<T>,
    slot: u32,
    batch: &mut impl Iterator<Item = io::Result<F>>,
    check_health: impl FnOnce() -> io::Result<()>,
) -> io::Result<Option<F>> {
    if !pictures.can_accept(u64::from(slot)) {
        check_health()?;
        return Ok(None);
    }
    batch.next().transpose()
}

fn play_active(
    feed: &SoftwareFeed,
    timing: &mut Timing,
    frames: u32,
    control: &crate::control::Control,
    devices: &mut Inputs,
    mut consume: impl FnMut(Interval, &mut Inputs, Instant) -> io::Result<()>,
) -> io::Result<Option<(u32, SelectionStats, SyncClock)>> {
    let mode = timing.mode;
    let step = mode.ticks_per_frame();
    let mut buffers = IntervalBuffers::new(mode);
    let mut pictures = Pictures::for_mode(mode);
    let mut sync = SyncClock::for_session(mode, control);
    let mut epoch: Option<(Instant, Audio)> = None;
    let mut selection = SelectionStats {
        mode,
        pictures: crate::control::PictureTracker::new(control),
        ..Default::default()
    };
    let mut slot = 0;
    let total = u64::from(frames) * u64::from(step);
    let mut launched = Instant::now();
    let mut waiting = control.waiting();
    // Direct CLI recordings do not go through the preview timeline reset.
    let tracing = control.trace_recording_gaps();
    let mut program = [overlay_cost::Cost::default(), overlay_cost::Cost::default()];
    let meter = trace_playout(control).then(studio_platform::linux::ThreadMeter::current);
    if !waiting && meter.is_some() {
        devices.trace_waits();
    }
    if !waiting && tracing {
        devices.enable_gap_trace();
    }
    while (waiting || slot < frames) && !control.stopping_at(if waiting { 0 } else { slot }, mode) {
        if waiting && !control.waiting() {
            // Re-align from fresh input. Preview time and mixer lookahead
            // must never enter the saved recording or its coverage report.
            waiting = false;
            slot = 0;
            epoch = None;
            sync = SyncClock::for_session(mode, control);
            pictures = Pictures::for_mode(mode);
            *timing = Timing::new(mode);
            devices.reset_timeline();
            if meter.is_some() {
                devices.trace_waits();
            }
            launched = Instant::now();
        }
        let offset = playout_offset(mode, slot);
        let start = Instant::now();
        let mut receive = || devices.poll_until(epoch.as_ref().map(|(clock, _)| *clock + offset));
        let ((latest, poll), thread) = if let Some(meter) = meter.as_ref().filter(|_| !waiting) {
            let (result, cost) = meter.measure(receive);
            (result?, Some(cost))
        } else {
            (receive()?, None)
        };
        let polled = Instant::now();
        // A picture arriving later belongs to the next audio observation.
        let mut batch = feed.ready_with_timing(polled);
        let mut video_poll = latest.map(|audio| VideoPoll::new(audio, slot));
        let mut compared = None;
        while let Some((frame, cost)) =
            next_ready(&mut pictures, slot, &mut batch, || feed.check_health())?
        {
            let Some(observation) = video_poll.as_mut() else {
                continue;
            };
            let first = observation.audio;
            let delivery = Delivery {
                conversion: cost.lease.conversion,
                queued: cost.queued,
            };
            let Some(elapsed) = sync.observe_timed(
                frame.source.timing,
                observation,
                delivery,
                |stamp, event| {
                    timing
                        .lag
                        .observe(event, stamp, first, frame.source.received, polled, cost);
                    if event.is_peak() {
                        timing.clock_peak(
                            stamp,
                            first,
                            frame.source.received,
                            polled,
                            devices.accepted_packets(),
                            poll.empty,
                        );
                    }
                },
            )?
            else {
                continue;
            };
            if tracing && !waiting {
                // Only distinct, aligned pictures reach this point. The last
                // accepted stamp is the most advanced one in the drain.
                let count = compared.map_or(0, |(count, _)| count);
                compared = Some((count + 1, sync.origin.unwrap() + elapsed));
            }
            if waiting || elapsed < total {
                if elapsed == 0 {
                    let origin = sync.origin.unwrap();
                    let advance = startup_advance(mode, origin, devices.packet_starts());
                    let now = Instant::now();
                    let clock = now.checked_sub(advance).unwrap_or(now);
                    timing.replaced_start = sync.replaced_start;
                    timing.startup_advance = Some(now.duration_since(clock));
                    epoch = Some((clock, Audio::new(origin)));
                }
                pictures.offer(u64::from(slot), elapsed, || Ok((elapsed, frame)))?;
            }
        }
        if let Some(observation) = video_poll {
            observation.finish(&sync)?;
        }
        if tracing
            && !waiting
            && let Some(audio) = latest
        {
            devices.trace_video_poll(polled, audio, compared);
        }
        let Some((clock, audio)) = &mut epoch else {
            if launched.elapsed() >= Duration::from_secs(5) {
                return Err(devices.startup_error("five", "no common PipeWire timeline within five seconds. Check the selected video source and timestamps"));
            }
            continue;
        };
        let due = *clock + offset;
        let ready = Instant::now();
        let Some(late) = timing.observe(due, start, polled, ready, poll, thread) else {
            continue;
        };
        if late > MAX_LATENESS {
            return Err(missed_wake(
                control,
                mode,
                deadline_stage(slot, due, start, polled),
                late - MAX_LATENESS,
            ));
        }
        let (stamp, picture) = pictures.take(u64::from(slot)).map_err(|error| {
            if slot > 0 && error.kind() == io::ErrorKind::TimedOut {
                studio_platform::DeliveryStall::Screen.pipewire()
            } else {
                error
            }
        })?;
        devices.refresh_before_mix(audio.next_reads(step as usize))?;
        let (samples, clipping) = buffers.fill(audio, |first| {
            if tracing && !waiting {
                devices.trace_recovery_read(first, due);
            }
            devices.sum_for_playout(first)
        })?;
        let mixed = Instant::now();
        let program_start = (tracing && !waiting).then(Instant::now);
        // Snapshot once for both preview and submission. Never write into
        // the source pool, since a held frame can outlive a scene change.
        let composed = control.overlay()
            .map(|overlay| picture.with_overlay(mode, &overlay).map(Arc::new))
            .transpose()?;
        if let Some(start) = program_start {
            program[usize::from(composed.is_some())].sample(start.elapsed());
        }
        let picture = composed.as_ref().unwrap_or(&picture);
        let mut submitted = mixed;
        let submit = || {
            consume(
                Interval {
                    picture: Arc::clone(picture),
                    samples: Arc::clone(&samples),
                },
                devices,
                due + MAX_LATENESS,
            )?;
            submitted = Instant::now();
            devices.observe_limited(&samples);
            control.accept_audio(slot, clipping);
            selection.observe(slot, stamp);
            Ok::<_, io::Error>(())
        };
        let preview = control.present(
            slot,
            (picture.layout(), picture.pixels()),
            picture.source.received,
            *clock + playout_offset(mode, slot + 1),
            waiting,
            submit,
        )?;
        timing.complete(late, ready, mixed, submitted, preview, Instant::now());
        slot += 1;
    }
    if waiting || slot == 0 {
        return Ok(None);
    }
    if program[1].slots > 0 {
        program[0].report("direct");
        program[1].report("overlay");
    }
    Ok(Some((slot, selection, sync)))
}

// A probe has no encoder. Normal recordings need no scheduler reads.
fn trace_playout(control: &crate::Control) -> bool {
    control.encoder().is_none() || control.trace_recording_gaps()
}

pub fn run(
    mode: RecordingMode,
    layout: Yuv420Layout,
    frames: u32,
    control: &crate::control::Control,
    cursor: bool,
    interrupted: &mut Option<InterruptedDispatch>,
    consume: impl FnMut(Interval, &mut Inputs, Instant) -> io::Result<()>,
) -> io::Result<Option<Report>> {
    with_selection(cursor, |selection, remote| {
        let trace_scheduler = trace_playout(control);
        with_timed_layout_feed(selection, remote, mode, layout, trace_scheduler, |feed| {
            let mut timing = Timing::new(mode);
            play(feed, &mut timing, frames, control, interrupted, consume).inspect_err(|_| {
                eprintln!("{timing}");
                // Preserve the original error even if the worker failed while reporting.
                if let Ok(stats) = feed.stats()
                    && let Some(line) = source_report(mode, &stats)
                {
                    eprintln!("{line}");
                }
            })
        })
    })
    .map(Option::flatten)
}

fn source_report(mode: RecordingMode, feed: &FeedStats) -> Option<String> {
    let source = feed.source?;
    let stats = feed.conversion;
    let count = feed.frames;
    let ms = |d: Duration| d.as_secs_f64() * 1000.0;
    let gap = feed.peak_receipt_gap.map_or_else(String::new, |gap| {
        format!(
            "\nPipeWire receipt gap: peak {:.3} ms at frame {} (source PTS step {:.3} ms, prior conversion {:.3} ms)\nPipeWire prior lease: {} registered buffers, {:.3} ms to requeue, {:.3} ms until next receipt",
            ms(gap.elapsed),
            gap.index,
            ms(gap.pts_step),
            ms(gap.previous_conversion),
            gap.previous_buffers,
            ms(gap.previous_held),
            ms(gap.elapsed.saturating_sub(gap.previous_held)),
        )
    });
    let leases = match (feed.last_lease, feed.longest_lease) {
        (Some(last), Some(longest)) => {
            use std::fmt::Write;
            let mut rows = String::new();
            for (label, lease) in [("last", last), ("longest", longest)] {
                write!(
                    rows,
                    "\nPipeWire {label} lease: frame {}, {} registered buffers, {} ns conversion, {} ns to requeue, {} ns from requeue to ready queue",
                    lease.index, lease.buffers, lease.conversion.as_nanos(), lease.held.as_nanos(), lease.to_queue.as_nanos()
                ).unwrap();
            }
            rows
        }
        _ => String::new(),
    };
    Some(format!(
        "PipeWire source: {}x{} {:?}, {count} conversions in {:.3} ms, mean {:.3} ms wall, {:.3} ms CPU, p95 <= {:.3} ms, peak {:.3} ms, {} over 1/{} s{gap}{leases}",
        source.width,
        source.height,
        source.format,
        ms(feed.elapsed),
        ms(stats.wall_total) / count as f64,
        ms(stats.cpu_total) / count as f64,
        feed.p95_upper.as_nanos().div_ceil(1000) as f64 / 1000.0,
        ms(stats.wall_max),
        if mode.fps() == 60 {
            stats.over_60fps_budget
        } else {
            stats.over_30fps_budget
        },
        mode.fps()
    ))
}

impl Report {
    pub fn print(&self) {
        let frames = self.frames;
        println!(
            "PipeWire {}: {frames} output frames, {} repeated, {} capture queue drops, max video vs latest audio timestamp distance {:.3} ms",
            self.mode.name(),
            self.selection.pictures.stats.repeated,
            self.feed.dropped,
            self.peak_offset.unsigned_abs() as f64 * 1000.0 / f64::from(SAMPLE_RATE)
        );
        println!("Expired video frames discarded: {}", self.expired);
        println!(
            "Video delivery at maximum timestamp distance: {} samples, {}",
            self.peak_offset, self.delivery
        );
        println!(
            "selected picture PTS vs audio slot start: max lead {} samples, max lag {} samples at 48000 Hz",
            self.selection.max_lead, self.selection.max_lag
        );
        if let Some(line) = source_report(self.mode, &self.feed) {
            println!("{line}");
        }
        println!("{}", self.timing);
        self.audio.print_av();
        if let Some(poll) = self.timing.peak_poll() {
            self.audio.print_clock_trace(poll);
        }
    }
}

pub fn probe(frames: u32, cursor: bool) -> io::Result<()> {
    probe_mode(RecordingMode::Hd30, frames, cursor)
}

pub fn probe_mode(mode: RecordingMode, frames: u32, cursor: bool) -> io::Result<()> {
    eprintln!(
        "Select video to check {} software playout with system audio and microphone. No file will be saved.",
        mode.name()
    );
    let result = run(
        mode,
        Yuv420Layout::Nv12,
        frames,
        &crate::control::Control::default(),
        cursor,
        &mut None,
        |interval, _, _| {
            // Consume the same pair as the recorder without retaining media.
            drop((interval.picture, interval.samples));
            Ok(())
        },
    )?;
    let Some(report) = result else {
        println!("Selection cancelled. No audio started.");
        return Ok(());
    };
    report.print();
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::playout::STEP;
    use studio_media::frame::Timestamp;

    #[test]
    fn preview_storage_is_reused_but_no_preview_samples_enter_a_fresh_take() {
        use studio_core::audio::FRAMES;
        for (mode, frames) in [(RecordingMode::Hd30, 1600), (RecordingMode::Hd60, 800)] {
            let mut buffers = IntervalBuffers::new(mode);
            let mut preview = Audio::new(0);
            for _ in 0..100 {
                let (samples, _) = buffers
                    .fill(&mut preview, |_| Ok([[0.75; 2]; FRAMES]))
                    .unwrap();
                assert_eq!(samples.len(), frames);
            }
            assert_eq!(buffers.slots.iter().flatten().count(), 1);
            let mut take = Audio::new(0);
            for interval in 0..3 {
                let (samples, _) = buffers
                    .fill(&mut take, |first| {
                        Ok(std::array::from_fn(|i| {
                            [(first as usize + i) as f32 / 8192.0; 2]
                        }))
                    })
                    .unwrap();
                assert!(Arc::ptr_eq(&samples, buffers.slots[0].as_ref().unwrap()));
                for (i, sample) in samples.iter().enumerate() {
                    assert_eq!(*sample, [(interval * frames + i) as f32 / 8192.0; 2]);
                }
            }
        }
    }

    #[test]
    fn clipping_in_the_mixer_tail_belongs_only_to_the_next_accepted_slot() {
        use studio_core::audio::Clipping;
        for mode in RecordingMode::ALL {
            let mut buffers = IntervalBuffers::new(mode);
            let mut audio = Audio::new(0);
            let control = crate::Control::preview_with_gap_trace(mode);
            control.start();
            let step = u64::from(mode.ticks_per_frame());
            let mix = |first| {
                Ok(std::array::from_fn(|i| {
                    let tick = first + i as u64;
                    if tick == step || tick == 2 * step - 1 || tick == 2 * step {
                        [1.5, -1.5]
                    } else {
                        [0.0; 2]
                    }
                }))
            };
            let (_, clips) = buffers.fill(&mut audio, mix).unwrap();
            control.accept_audio(0, clips);
            assert_eq!(control.submitted_clipping(), None);
            let (pcm, clips) = buffers.fill(&mut audio, mix).unwrap();
            assert_eq!(pcm[0], [1.0, -1.0]);
            assert_eq!(pcm.last().unwrap(), &[1.0, -1.0]);
            control.accept_audio(1, clips);
            let expected = Some(Clipping {
                first: step,
                frames: 2,
            });
            assert_eq!(control.submitted_clipping(), expected);
            drop(pcm);
            let (_, rejected) = buffers.fill(&mut audio, mix).unwrap();
            assert_eq!(rejected.unwrap().frames, 1);
            assert_eq!(control.submitted_clipping(), expected);
            control.reset_audio();
            assert_eq!(control.submitted_clipping(), None);
        }
    }

    #[test]
    fn busy_audio_intervals_are_never_overwritten_or_replaced_on_exhaustion() {
        use studio_core::audio::FRAMES;
        let mut buffers = IntervalBuffers::new(RecordingMode::Hd60);
        let mut audio = Audio::new(0);
        let mut held = Vec::new();
        for index in 0..AUDIO_BUFFERS {
            let value = (index + 1) as f32 / AUDIO_BUFFERS as f32;
            held.push(
                buffers
                    .fill(&mut audio, |_| Ok([[value; 2]; FRAMES]))
                    .unwrap()
                    .0,
            );
        }
        assert!(
            buffers
                .fill(&mut audio, |_| panic!("advanced the mixer"))
                .is_err()
        );
        let released = held.remove(0);
        let address = released.as_ptr();
        drop(released);
        let mut fresh = Audio::new(0);
        let (samples, _) = buffers
            .fill(&mut fresh, |_| Ok([[0.0; 2]; FRAMES]))
            .unwrap();
        assert_eq!(samples.as_ptr(), address);
        assert!(samples.iter().all(|s| *s == [0.0; 2]));
        for (i, interval) in held.iter().enumerate() {
            assert_eq!(
                interval.last().unwrap(),
                &[(i + 2) as f32 / AUDIO_BUFFERS as f32; 2]
            );
        }
    }

    fn header(ticks: i64) -> FrameTiming {
        FrameTiming {
            pts: Some(Timestamp {
                ticks,
                ticks_per_second: NonZeroU32::new(1_000_000_000).unwrap(),
            }),
            discontinuity: false,
            sequence: 0,
        }
    }

    // Model an earlier audio observation with a pre-roll picture, followed
    // by the measured 209.292 ms lag. Successors are synthetic.
    fn startup_poll(mode: RecordingMode) -> (SyncClock, VideoPoll, Delivery) {
        let mut sync = SyncClock::new(mode);
        assert_eq!(
            sync.observe(Some(header(0)), 48_000, Delivery::default(), 0)
                .unwrap(),
            None
        );
        let slow = Delivery {
            conversion: Duration::from_micros(146_682),
            queued: Duration::from_micros(8_845),
        };
        (sync, VideoPoll::new(58_046, 0), slow)
    }

    #[test]
    fn align_only_the_next_distinct_ready_picture_and_keep_its_first_audio_block() {
        use studio_core::audio::{FRAMES, TimelineBuffer};

        for mode in RecordingMode::ALL {
            let (mut sync, mut poll, slow) = startup_poll(mode);
            let mut peaks = Vec::new();
            for _ in 0..2 {
                assert_eq!(
                    sync.observe_timed(Some(header(1_000_000_000)), &mut poll, slow, |stamp, _| {
                        peaks.push(stamp)
                    })
                    .unwrap(),
                    None
                );
                assert_eq!((sync.origin, sync.last), (None, None));
            }
            let elapsed = sync
                .observe_timed(
                    Some(header(1_050_000_000)),
                    &mut poll,
                    Delivery::default(),
                    |stamp, _| peaks.push(stamp),
                )
                .unwrap();
            let audio = poll.audio;
            poll.finish(&sync).unwrap();
            assert_eq!(elapsed, Some(0));
            assert_eq!(peaks, [50_400]);
            assert_eq!(
                (sync.origin, sync.peak_offset, sync.expired),
                (Some(50_400), -7646, 0)
            );
            let origin = sync.origin.unwrap();
            assert_eq!(
                startup_advance(mode, origin, [Some(audio); 2]),
                playout_offset(mode, 0)
            );
            let mut history = TimelineBuffer::default();
            let mut samples = vec![[0.0; 2]; 10_046];
            samples[2400..2400 + FRAMES].fill([0.25, -0.25]);
            history.push(48_000, &samples);
            let mut block = [[0.0; 2]; FRAMES];
            history.read(origin, &mut block);
            assert_eq!(
                (history.gaps().expired, block),
                (0, [[0.25, -0.25]; FRAMES])
            );
            assert_eq!(
                sync.observe(Some(header(1_100_000_000)), audio, Delivery::default(), 1)
                    .unwrap(),
                Some(2400)
            );
            assert_eq!(sync.origin, Some(origin));
        }
    }

    #[test]
    fn replacement_timing_stays_relative_to_the_initial_audio_poll() {
        let mode = RecordingMode::Hd60;
        let (mut sync, mut poll, slow) = startup_poll(mode);
        let mut timing = Timing::new(mode);
        let now = Instant::now();
        for pts in [1_000_000_000, 1_050_000_000] {
            let audio = poll.audio;
            sync.observe_timed(Some(header(pts)), &mut poll, slow, |stamp, _| {
                timing.clock_peak(stamp, audio, now, now, [None; 2], Default::default());
            })
            .unwrap();
        }
        poll.finish(&sync).unwrap();
        timing.replaced_start = sync.replaced_start;
        timing.clock_peak(60_000, 69_000, now, now, [None; 2], Default::default());
        let report = timing.to_string();
        assert!(
            report.contains(
                "Clock comparison: video minus audio -9000 samples, initial -7646 samples"
            )
        );
        assert!(report.contains("Startup replacement: lag 10046 samples, step 2400 samples, conversion 146682000 ns, ready queue 8845000 ns"));
        assert!(
            !Timing::new(mode)
                .to_string()
                .contains("Startup replacement")
        );
    }

    #[test]
    fn startup_cannot_wait_across_polls_or_skip_a_second_late_picture() {
        for successor in [None, Some(1_000_000_000), Some(1_005_000_000)] {
            let (mut sync, mut poll, slow) = startup_poll(RecordingMode::Hd60);
            let result = [Some(1_000_000_000), successor]
                .into_iter()
                .flatten()
                .try_for_each(|pts| {
                    let elapsed =
                        sync.observe_timed(Some(header(pts)), &mut poll, slow, |_, _| panic!())?;
                    assert_eq!(elapsed, None);
                    Ok(())
                })
                .and_then(|()| poll.finish(&sync));
            let error = result.unwrap_err().to_string();
            assert!(error.contains("209.292 ms behind latest audio (conversion 146.682 ms, ready queue 8.845 ms). The initial picture did not align."));
            let expected = if successor == Some(1_005_000_000) {
                "The next distinct picture was also late."
            } else {
                "No newer picture was ready at this audio poll."
            };
            assert!(error.contains(expected));
            assert_eq!((sync.origin, sync.last, sync.expired), (None, None, 0));
        }
    }

    #[test]
    fn invalid_successors_never_establish_an_epoch() {
        for successor in [
            None,
            Some(header(999_000_000)),
            Some(FrameTiming {
                discontinuity: true,
                ..header(1_050_000_000)
            }),
            Some(header(1_410_000_000)),
        ] {
            let (mut sync, mut poll, slow) = startup_poll(RecordingMode::Hd60);
            sync.observe_timed(
                Some(header(1_000_000_000)),
                &mut poll,
                slow,
                |_, _| panic!(),
            )
            .unwrap();
            assert!(
                sync.observe_timed(successor, &mut poll, slow, |_, _| panic!())
                    .is_err()
            );
            assert_eq!(sync.origin, None);
        }
    }

    #[test]
    fn startup_requires_local_delay_and_strict_history_bounds() {
        for (lag, micros, reset, eligible) in [
            (9600, 1, false, true),
            (12000, 50_000, false, false),
            (12000, 50_001, false, true),
            (12000, 50_001, true, false),
            (19199, 200_000, false, true),
            (19200, 300_000, false, false),
        ] {
            let (mut sync, _, _) = startup_poll(RecordingMode::Hd30);
            let mut poll = VideoPoll::new(48_000 + lag, 0);
            let picture = FrameTiming {
                discontinuity: reset,
                ..header(1_000_000_000)
            };
            let local = Delivery {
                queued: Duration::from_micros(micros),
                ..Delivery::default()
            };
            let result = sync.observe_timed(Some(picture), &mut poll, local, |_, _| panic!());
            assert_eq!(result.is_ok(), eligible);
            assert_eq!(poll.rejected_start.is_some(), eligible);
            assert_eq!(sync.origin, None);
            if eligible {
                assert!(poll.finish(&sync).is_err());
            } else {
                let reason = if reset {
                    "signaled a discontinuity"
                } else if lag >= 2 * HISTORY {
                    "Lag reached 400 ms"
                } else {
                    "do not explain the lag"
                };
                assert!(result.unwrap_err().to_string().contains(reason));
            }
        }
    }

    #[test]
    fn clock_trace_ignores_late_discard_and_reports_actual_history_failure() {
        let mut sync = SyncClock::default();
        let mut peaks = Vec::new();
        let mut observe = |pts, audio, conversion| {
            sync.observe_timed(
                Some(header(pts)),
                &mut VideoPoll::new(audio, 10),
                Delivery {
                    conversion: Duration::from_millis(conversion),
                    ..Delivery::default()
                },
                |stamp, event| {
                    if event.is_peak() {
                        peaks.push(stamp)
                    }
                },
            )
        };
        assert_eq!(observe(1_000_000_000, 48000, 0).unwrap(), Some(0));
        assert_eq!(observe(1_100_000_000, 64800, 65).unwrap(), None);
        assert_eq!(observe(1_100_000_000, 64800, 65).unwrap(), None);
        assert_eq!(observe(1_350_000_000, 67200, 0).unwrap(), Some(16800));
        assert_eq!(observe(1_380_000_000, 67680, 0).unwrap(), Some(18240));
        assert!(observe(1_400_000_000, 81600, 0).is_err());
        assert_eq!(peaks, [48000, 64800, 67200]);
    }

    #[test]
    fn playout_targets_keep_lookahead_and_do_not_accumulate_rounding_error() {
        assert_eq!(
            playout_offset(RecordingMode::Hd30, 0),
            Duration::from_nanos(83_333_333)
        );
        assert_eq!(
            playout_offset(RecordingMode::Hd30, 1),
            Duration::from_nanos(116_666_666)
        );
        assert_eq!(
            playout_offset(RecordingMode::Hd30, 2),
            Duration::from_millis(150)
        );
        assert_eq!(
            playout_offset(RecordingMode::Hd30, 30 * 3600 * 8 - 1),
            Duration::from_millis(28_800_050)
        );
    }

    #[test]
    fn sixty_fps_uses_the_same_epoch_for_all_sample_and_deadline_checks() {
        let mode = RecordingMode::FullHd60;
        let first = Duration::from_nanos(66_666_666);
        assert_eq!(playout_offset(mode, 0), first);
        assert_eq!(startup_advance(mode, 0, [Some(9600); 2]), first);
        assert_eq!(
            playout_offset(mode, 60 * 3600 * 8 - 1),
            Duration::from_millis(28_800_050)
        );

        let mut stats = SelectionStats {
            mode,
            ..Default::default()
        };
        stats.observe(0, 799);
        stats.observe(1, 799);
        stats.observe(2, 1600);
        assert_eq!(
            (stats.max_lead, stats.max_lag, stats.pictures.stats.repeated),
            (799, 1, 1)
        );

        let control = crate::Control::default();
        control.stop();
        for i in 0..120 {
            assert_eq!(control.stopping_at(i, mode), i % 3 == 0);
        }
    }

    #[test]
    fn a_seventh_in_range_picture_waits_in_the_feed_at_both_frame_rates() {
        for mode in RecordingMode::ALL {
            let step = u64::from(mode.ticks_per_frame());
            let mut pictures = Pictures::for_mode(mode);
            let mut sync = SyncClock::new(mode);
            let mut offer = |pictures: &mut Pictures<u64>, slot: u32, index: u64, audio: u64| {
                let timing = FrameTiming {
                    pts: Some(Timestamp {
                        ticks: (index * step) as i64,
                        ticks_per_second: NonZeroU32::new(SAMPLE_RATE).unwrap(),
                    }),
                    ..header(0)
                };
                let elapsed = sync
                    .observe(Some(timing), audio, Delivery::default(), slot)
                    .unwrap()
                    .unwrap();
                pictures
                    .offer(u64::from(slot), elapsed, || Ok(index))
                    .unwrap();
            };
            offer(&mut pictures, 0, 0, 0);
            assert_eq!(pictures.take(0).unwrap(), 0);
            // Just before slot 1 is due. At 30 fps picture 8 leads audio
            // by 166.7 ms, within history even though slots 2..=7 are full.
            for index in 2..=7 {
                offer(&mut pictures, 1, index, 3 * step);
            }
            assert!(8 * step - 3 * step < HISTORY);
            let mut ready = [Ok(8)].into_iter();
            let failure = next_ready(&mut pictures, 1, &mut ready, || {
                Err(io::Error::other("worker failed"))
            });
            assert_eq!(failure.unwrap_err().to_string(), "worker failed");
            assert_eq!(
                next_ready(&mut pictures, 1, &mut ready, || Ok(())).unwrap(),
                None
            );
            assert_eq!(ready.len(), 1);
            assert_eq!(pictures.take(1).unwrap(), 0);
            let frame = next_ready(&mut pictures, 2, &mut ready, || panic!("room available"))
                .unwrap()
                .unwrap();
            offer(&mut pictures, 2, frame, 4 * step);
            for slot in 2..=8 {
                assert_eq!(pictures.take(slot).unwrap(), slot);
            }
        }
    }

    #[test]
    fn sixty_fps_cannot_discard_a_late_picture_in_the_current_slot() {
        let mut sync = SyncClock::new(RecordingMode::Hd60);
        sync.observe(Some(header(0)), 0, Delivery::default(), 0)
            .unwrap();
        let delivery = Delivery {
            conversion: Duration::from_millis(15),
            ..Default::default()
        };
        // 20 ms belongs to slot 1 at 60 fps. This frame has not yet expired.
        let err = sync
            .observe(Some(header(20_000_000)), 10560, delivery, 1)
            .unwrap_err();
        assert!(err.to_string().contains("behind latest audio"));
        assert_eq!(sync.expired, 0);
    }

    #[test]
    fn startup_counts_only_the_common_audio_lead_and_never_backdates_the_first_deadline() {
        let origin = 48_000;
        let advance = |left, right| startup_advance(RecordingMode::Hd30, origin, [left, right]);
        assert_eq!(advance(Some(55_200), None), Duration::ZERO);
        assert_eq!(advance(Some(47_999), Some(55_200)), Duration::ZERO);
        assert_eq!(
            advance(Some(55_200), Some(48_960)),
            Duration::from_millis(20)
        );
        assert_eq!(
            advance(Some(48_960), Some(55_200)),
            Duration::from_millis(20)
        );
        assert_eq!(
            advance(Some(u64::MAX), Some(u64::MAX)),
            playout_offset(RecordingMode::Hd30, 0)
        );
    }

    #[test]
    fn delayed_first_picture_keeps_the_original_samples_in_the_mix_history() {
        use studio_core::audio::{FRAMES, TimelineBuffer};

        let origin = 48_000;
        let lead = 7_200; // 150 ms of audio has arrived before picture conversion finishes.
        let starts = [Some(origin + lead); 2];
        let read_first = |advance: Duration| {
            let wait = playout_offset(RecordingMode::Hd30, 0) - advance;
            let additional = wait.as_nanos() * u128::from(SAMPLE_RATE) / 1_000_000_000;
            let mut history = TimelineBuffer::default();
            let samples = vec![[0.25, -0.25]; lead as usize + additional as usize];
            history.push(origin, &samples);
            let mut block = [[0.0; 2]; FRAMES];
            history.read(origin, &mut block);
            (history.gaps().expired, block)
        };
        // Waiting the full 83 ms again discards the first 10 ms mix block.
        assert_eq!(read_first(Duration::ZERO).0, FRAMES as u64);
        let (expired, block) = read_first(startup_advance(RecordingMode::Hd30, origin, starts));
        assert_eq!(expired, 0);
        assert_eq!(block, [[0.25, -0.25]; FRAMES]);
    }

    #[test]
    fn flashes_and_pulses_stay_paired_for_a_minute_at_25_to_30_fps() {
        // The project starts well after boot and off the mix block boundary.
        let origin_ns = 86_400_123_000_000;
        let origin = sample_time(Some(header(origin_ns))).unwrap();
        let mut sync = SyncClock::default();
        let mut pictures = Pictures::new();
        let mut stats = SelectionStats::default();
        let mut audio = Audio::new(origin);
        let mut source = 0;
        for slot in 0..1800 {
            let end = (u64::from(slot) + 1) * STEP as u64;
            while source * 1920 < end {
                let pts = header(origin_ns + source as i64 * 40_000_000);
                let now = origin + source * 1920;
                let stamp = sync
                    .observe(Some(pts), now, Delivery::default(), slot)
                    .unwrap()
                    .unwrap();
                let flash = source % 25 == 0;
                pictures
                    .offer(u64::from(slot), stamp, || Ok((stamp, flash)))
                    .unwrap();
                source += 1;
            }
            let (stamp, flash) = pictures.take(u64::from(slot)).unwrap();
            stats.observe(slot, stamp);
            let samples = audio
                .read(|first| {
                    Ok(std::array::from_fn(|i| {
                        let offset = (first - origin + i as u64) % 48_000;
                        if offset < 480 { [0.25; 2] } else { [0.0; 2] }
                    }))
                })
                .unwrap();
            assert_eq!(flash, slot % 30 == 0);
            for (i, sample) in samples.iter().enumerate() {
                let expected = if flash && i < 480 { 0.25 } else { 0.0 };
                assert_eq!(*sample, [expected; 2]);
            }
        }
        assert_eq!(source, 1500);
        assert_eq!(stats.pictures.stats.repeated, 300);
        assert_eq!((stats.max_lead, stats.max_lag), (1280, 320));
    }

    #[test]
    fn picture_offsets_include_the_last_sample_and_the_longest_allowed_hold() {
        let mut stats = SelectionStats::default();
        stats.observe(0, 0);
        stats.observe(29, 0);
        stats.observe(30, 31 * STEP as u64 - 1);
        assert_eq!(stats.max_lead, 1599);
        assert_eq!(stats.max_lag, 29 * 1600);
        assert_eq!(stats.pictures.stats.repeated, 1);
    }

    #[test]
    fn skip_preroll_and_duplicates_without_rebasing() {
        let mut sync = SyncClock::default();
        assert_eq!(
            sync.observe(Some(header(999_000_000)), 48_000, Delivery::default(), 0)
                .unwrap(),
            None
        );
        assert_eq!(
            sync.observe(Some(header(1_000_000_000)), 48_480, Delivery::default(), 0)
                .unwrap(),
            Some(0)
        );
        assert_eq!(
            sync.observe(Some(header(1_000_000_000)), 48_480, Delivery::default(), 0)
                .unwrap(),
            None
        );
        assert_eq!(
            sync.observe(Some(header(1_040_000_000)), 49_920, Delivery::default(), 0)
                .unwrap(),
            Some(1920)
        );
        assert_eq!(sync.peak_offset, -480);
    }

    #[test]
    fn keep_the_delivery_costs_of_the_same_picture_as_the_clock_peak() {
        let mut sync = SyncClock::default();
        let delivery = Delivery {
            conversion: Duration::from_millis(8),
            queued: Duration::from_millis(37),
        };
        sync.observe(Some(header(1_000_000_000)), 48_000, Delivery::default(), 0)
            .unwrap();
        sync.observe(Some(header(1_100_000_000)), 55_200, delivery, 0)
            .unwrap();
        sync.observe(Some(header(1_200_000_000)), 58_000, Delivery::default(), 0)
            .unwrap();
        assert_eq!(sync.peak_offset, -2400);
        assert_eq!(
            sync.delivery.to_string(),
            "conversion 8.000 ms, ready queue 37.000 ms"
        );
        let error = sync
            .observe(Some(header(1_300_000_000)), 72_000, Delivery::default(), 0)
            .unwrap_err();
        assert!(
            error
                .to_string()
                .contains("conversion 0.000 ms, ready queue 0.000 ms")
        );
        assert_eq!(sync.delivery.queued, delivery.queued);
    }

    #[test]
    fn discard_one_locally_delayed_past_picture_without_rebasing() {
        let mut sync = SyncClock::default();
        let slow = Delivery {
            conversion: Duration::from_millis(45),
            queued: Duration::from_millis(20),
        };
        let observe = |sync: &mut SyncClock, ms: i64, audio_ms, slot| {
            sync.observe(Some(header(ms * 1_000_000)), audio_ms * 48u64, slow, slot)
        };
        assert_eq!(observe(&mut sync, 1000, 1000, 0).unwrap(), Some(0));
        // The picture from slot 3 is 250 ms behind. Slot 8 is next.
        assert_eq!(observe(&mut sync, 1100, 1350, 8).unwrap(), None);
        assert_eq!(observe(&mut sync, 1100, 1350, 8).unwrap(), None);
        assert_eq!(sync.expired, 1);
        assert_eq!(sync.peak_offset, 0);
        assert!(observe(&mut sync, 1090, 1350, 8).is_err());
        assert!(observe(&mut sync, 1120, 1370, 8).is_err());
        assert_eq!(observe(&mut sync, 1300, 1380, 9).unwrap(), Some(14_400));
        assert_eq!(sync.peak_offset, -3840);
        assert_eq!(observe(&mut sync, 1400, 1650, 17).unwrap(), None);
        assert_eq!(sync.expired, 2);
    }

    #[test]
    fn late_conversion_cannot_replace_already_played_video_or_shift_the_audio_cursor() {
        let mut sync = SyncClock::default();
        let mut pictures = Pictures::new();
        let mut stats = SelectionStats::default();
        let mut audio = Audio::new(48_000);
        // A 25 fps source stalls after 80 ms. The 120 ms picture arrives
        // at 350 ms, just as the eighth (zero-based) slot becomes due.
        let arrivals = [
            (0, 0),
            (1, 40),
            (2, 80),
            (8, 120),
            (9, 320),
            (10, 360),
            (12, 400),
        ];
        for slot in 0..13u32 {
            for &(_, ms) in arrivals.iter().filter(|(at, _)| *at == slot) {
                let header = header(1_000_000_000 + ms * 1_000_000);
                let now = 48_000
                    + if slot == 0 {
                        0
                    } else {
                        u64::from(slot) * STEP as u64 + 4000
                    };
                let delivery = Delivery {
                    conversion: Duration::from_millis(if slot == 8 { 45 } else { 2 }),
                    ..Delivery::default()
                };
                if let Some(stamp) = sync.observe(Some(header), now, delivery, slot).unwrap() {
                    pictures
                        .offer(u64::from(slot), stamp, || Ok(stamp))
                        .unwrap();
                }
            }
            let stamp = pictures.take(u64::from(slot)).unwrap();
            stats.observe(slot, stamp);
            let expected_ms = [0, 40, 80, 80, 80, 80, 80, 80, 80, 320, 360, 360, 400];
            assert_eq!(stamp, expected_ms[slot as usize] * 48u64);
            let samples = audio
                .read(|first| {
                    Ok(std::array::from_fn(|i| {
                        let tick = first + i as u64 - 48_000;
                        if tick == 320 * 48 { [0.5; 2] } else { [0.0; 2] }
                    }))
                })
                .unwrap();
            for (i, sample) in samples.iter().enumerate() {
                let pulse = slot == 9 && i == 960;
                assert_eq!(*sample, if pulse { [0.5; 2] } else { [0.0; 2] });
            }
        }
        assert_eq!((sync.expired, stats.pictures.stats.repeated), (1, 7));
    }

    #[test]
    fn same_lag_can_be_recoverable_or_still_needed_for_playout() {
        // Replay the observed 15,011-sample lag with a known relative PTS.
        // The old failure report did not record the original picture slot.
        let delivery = Delivery {
            conversion: Duration::from_micros(308_903),
            queued: Duration::from_micros(3_400),
        };
        for mode in RecordingMode::ALL {
            let mut sync = SyncClock::new(mode);
            let origin = 48_000_000;
            sync.observe(
                Some(header(1_000_000_000_000)),
                origin,
                Delivery::default(),
                0,
            )
            .unwrap();
            let next = mode.fps();
            let picture = Some(header(1_001_000_000_000));
            let audio = origin + 48_000 + 15_011;
            let error = sync
                .observe(picture, audio, delivery, next)
                .unwrap_err()
                .to_string();
            assert!(error.contains(&format!(
                "Picture slot {next}, next output slot {next}. This slot has not played yet."
            )));
            assert_eq!(sync.expired, 0);
            assert_eq!(
                sync.observe(picture, audio, delivery, next + 1).unwrap(),
                None
            );
            assert_eq!(sync.expired, 1);
            let repeated = sync
                .observe(
                    Some(header(1_001_010_000_000)),
                    audio + 480,
                    delivery,
                    next + 2,
                )
                .unwrap_err()
                .to_string();
            assert!(repeated.contains("previous distinct picture was already discarded"));
            assert_eq!(sync.origin, Some(origin));
        }
    }

    #[test]
    fn lag_report_respects_exact_history_and_delivery_limits() {
        let mut sync = SyncClock::default();
        sync.observe(Some(header(0)), 0, Delivery::default(), 0)
            .unwrap();
        let mut check = |distance: u64, micros| {
            let delivery = Delivery {
                queued: Duration::from_micros(micros),
                ..Default::default()
            };
            sync.observe(Some(header(100_000_000)), 4800 + distance, delivery, 10)
        };
        assert!(
            check(19_200, 250_000)
                .unwrap_err()
                .to_string()
                .contains("Lag reached 400 ms.")
        );
        assert!(
            check(12_000, 50_000)
                .unwrap_err()
                .to_string()
                .contains("Conversion and queue time do not explain the lag.")
        );
        assert_eq!(check(12_000, 50_001).unwrap(), None);
    }

    #[test]
    fn reject_expired_current_slots_and_unexplained_or_extreme_offsets() {
        for (slot, audio_ms, local_ms) in [
            (3, 1350, 65), // current picture
            (8, 1350, 50), // still outside history before local delivery
            (8, 1350, 0),
            (8, 1500, 350), // two complete histories
            (8, 900, 220),  // video ahead
        ] {
            let mut sync = SyncClock::default();
            sync.observe(Some(header(1_000_000_000)), 48_000, Delivery::default(), 0)
                .unwrap();
            let slow = Delivery {
                conversion: Duration::from_millis(local_ms),
                ..Delivery::default()
            };
            assert!(
                sync.observe(Some(header(1_100_000_000)), audio_ms * 48, slow, slot)
                    .is_err()
            );
            assert_eq!(sync.expired, 0);
            assert_eq!(sync.last, Some(48_000));
        }
    }

    #[test]
    fn clock_errors_include_distance_and_direction_after_alignment() {
        for (audio, expected, hint) in [
            (48_000, "200.000 ms ahead of", "microphone routing"),
            (72_000, "300.000 ms behind", "video source delivery"),
        ] {
            let mut sync = SyncClock::new(RecordingMode::FullHd30);
            sync.observe(Some(header(1_000_000_000)), 48_000, Delivery::default(), 0)
                .unwrap();
            let error = sync
                .observe(Some(header(1_200_000_000)), audio, Delivery::default(), 0)
                .unwrap_err();
            assert!(error.to_string().contains(expected));
            assert!(error.to_string().contains(hint));
            assert_eq!(error.to_string().contains("select 720p30"), audio == 72_000);
            assert_eq!(
                crate::suggested_profile(&error),
                (audio == 72_000).then_some(crate::RecordingProfile::Hd30)
            );
            assert_eq!(sync.last, Some(48_000));
        }
        assert!(source_report(RecordingMode::Hd30, &FeedStats::default()).is_none());
    }

    #[cfg(feature = "linux-codecs")]
    #[test]
    fn overdue_wake_requires_a_matching_recorded_prefix_and_clean_shutdown() {
        use crate::encoder_queue::finish_accepted;
        let mode = RecordingMode::FullHd30;
        let control = crate::Control::preview_for(crate::RecordingProfile::FullHd30);
        let failure = |slot| {
            missed_wake(
                &control,
                mode,
                PlayoutDeadline::VideoProcessing(slot),
                Duration::from_millis(8),
            )
        };
        let preview = failure(5);
        control.start();
        let empty = failure(0);
        control.submitted(5);
        let cleanup = studio_platform::after_capture_cleanup::<(), 1>(
            Err(failure(5)),
            [Err(io::Error::other("portal close failed"))],
        )
        .unwrap_err();
        let mismatched = missed_wake(
            &control,
            RecordingMode::Hd30,
            PlayoutDeadline::AudioPoll(5),
            Duration::ZERO,
        );
        for rejected in [preview, empty, failure(4), failure(6), mismatched, cleanup] {
            let result = finish_accepted(rejected, 5, 5, |_| panic!("unexpected drain"));
            assert!(!result.to_string().contains("Saved"));
        }
        let saved = finish_accepted(failure(5), 5, 5, |n| {
            assert_eq!(n, 5);
            Ok(1)
        });
        assert_eq!(saved.kind(), io::ErrorKind::TimedOut);
        assert_eq!(
            PlayoutDeadline::from_error(&saved),
            Some(PlayoutDeadline::VideoProcessing(5))
        );
        assert!(
            saved
                .to_string()
                .contains("during video processing at slot 5")
        );
        assert!(saved.to_string().contains("Saved all 5 submitted frames."));
        assert_eq!(
            crate::suggested_profile(&saved),
            Some(crate::RecordingProfile::Hd30)
        );
    }

    #[cfg(feature = "linux-codecs")]
    #[test]
    fn hardware_video_lag_keeps_the_submitted_prefix_without_a_quality_or_encoder_retry() {
        use studio_platform::linux_codecs::hardware::Backend;
        for backend in Backend::ALL {
            for mode in [
                RecordingMode::FullHd30,
                RecordingMode::Hd60,
                RecordingMode::FullHd60,
            ] {
                let control = crate::Control::linux_preview(mode, Some(backend), None);
                control
                    .encoder_ready(crate::RecordingEncoder::LinuxHardware {
                        factory: backend.factory(),
                        preflight: Duration::ZERO,
                    })
                    .unwrap();
                let failure = || {
                    let mut sync = SyncClock::for_session(mode, &control);
                    sync.observe(Some(header(1_000_000_000)), 48_000, Delivery::default(), 0)
                        .unwrap();
                    sync.observe(Some(header(1_200_000_000)), 72_000, Delivery::default(), 6)
                        .unwrap_err()
                };
                let preview = failure();
                control.start();
                let saved = crate::encoder_queue::finish_accepted(failure(), 6, 6, |_| Ok(1));
                assert!(saved.to_string().contains("Saved all 6 submitted frames."));
                for error in [preview, saved] {
                    let text = error.to_string();
                    assert!(text.contains("Check video source delivery."));
                    assert!(text.contains(backend.factory()));
                    assert!(!text.contains("Reduce"));
                    assert_eq!(error.kind(), io::ErrorKind::Other);
                    assert_eq!(crate::suggested_profile(&error), None);
                    assert!(!control.suggests_30fps(&error));
                    assert_eq!(Backend::from_recording_error(&error), None);
                }
            }
        }
    }

    #[cfg(feature = "linux-codecs")]
    #[test]
    fn only_video_lag_after_alignment_preserves_submitted_media() {
        use crate::encoder_queue::finish_accepted;
        let error = |audio| {
            let mut sync = SyncClock::new(RecordingMode::FullHd30);
            sync.observe(Some(header(1_000_000_000)), 48_000, Delivery::default(), 0)
                .unwrap();
            sync.observe(Some(header(1_200_000_000)), audio, Delivery::default(), 6)
                .unwrap_err()
        };
        let lag = error(72_000);
        let copy = io::Error::other(lag.to_string());
        let saved = finish_accepted(lag, 6, 6, |n| {
            assert_eq!(n, 6);
            Ok(1)
        });
        assert!(saved.to_string().contains("Saved all 6 submitted frames."));
        assert_eq!(
            crate::suggested_profile(&saved),
            Some(crate::RecordingProfile::Hd30)
        );
        let cleanup = studio_platform::after_capture_cleanup::<(), 1>(
            Err(error(72_000)),
            [Err(io::Error::other("cleanup failed"))],
        )
        .unwrap_err();
        for failure in [error(48_000), copy, cleanup] {
            let failure = finish_accepted(failure, 6, 6, |_| panic!("unexpected drain"));
            assert!(!failure.to_string().contains("Saved"));
        }
    }

    #[test]
    fn reject_incompatible_clocks_and_missing_or_discontinuous_pts() {
        let mut sync = SyncClock::default();
        assert!(sync.observe(None, 0, Delivery::default(), 0).is_err());
        assert!(
            sync.observe(Some(header(-1)), 0, Delivery::default(), 0)
                .is_err()
        );
        assert!(
            sync.observe(Some(header(1_200_000_000)), 48_000, Delivery::default(), 0)
                .is_err()
        );
        sync.observe(Some(header(1_000_000_000)), 48_000, Delivery::default(), 0)
            .unwrap();
        assert!(
            sync.observe(Some(header(990_000_000)), 48_000, Delivery::default(), 0)
                .is_err()
        );
        let mut reset = header(1_040_000_000);
        reset.discontinuity = true;
        assert!(
            sync.observe(Some(reset), 49_920, Delivery::default(), 0)
                .is_err()
        );
    }
}

#[test]
fn deadline_crossing_is_located_without_widening_the_budget() {
    let due = Instant::now();
    let limit = due + MAX_LATENESS;
    let beyond = limit + Duration::from_nanos(1);
    assert_eq!(
        deadline_stage(9, due, beyond, beyond),
        PlayoutDeadline::BeforePoll(9)
    );
    assert_eq!(
        deadline_stage(9, due, limit, beyond),
        PlayoutDeadline::AudioPoll(9)
    );
    assert_eq!(
        deadline_stage(9, due, due, limit),
        PlayoutDeadline::VideoProcessing(9)
    );
    let ms = Duration::from_micros;
    assert_eq!(
        deadline_stage(9, due, due + ms(203_577), due + ms(239_368)),
        PlayoutDeadline::BeforePoll(9)
    );
}
