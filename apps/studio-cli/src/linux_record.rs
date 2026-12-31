//! Linux encoding and shared compressed output.
mod preflight;
#[cfg(feature = "linux-pipewire")]
use crate::encoder_queue as queue;
#[cfg(all(test, feature = "linux-pipewire"))]
mod backlog;
#[cfg(test)]
mod channel_trial;
#[cfg(all(test, not(debug_assertions)))]
mod pairing;
#[cfg(feature = "linux-pipewire")]
mod retry;
#[cfg(all(test, feature = "linux-pipewire"))]
mod segment_decode;
#[cfg(all(test, feature = "linux-pipewire"))]
mod short_rotation;
mod timing;
#[cfg(feature = "linux-pipewire")]
mod trace;
use crate::aac::AacInput;
use std::time::{Duration, Instant};
use std::{io, path::Path};
use studio_core::recording::{RecordingMode, RecordingSession};
use studio_media::{Stereo, codec::Track};
use studio_platform::Yuv420Layout;
use studio_platform::linux_codecs::{
    AAC_DELAY, AAC_FRAMES, RecordingCodecs, VideoSlices, available_space, hardware::Backend,
};
use timing::{Stages, Timing};

// VisualOn delays both channels by 1600 samples, independent of video rate.
// Pair that silence with exactly one or two complete black pictures.
fn lead_frames(mode: RecordingMode) -> u32 {
    AAC_DELAY as u32 / mode.ticks_per_frame()
}

struct Encoder {
    codecs: RecordingCodecs,
    output: RecordingSession,
    pcm: AacInput,
    audio_ticks: i64,
    frames: u32,
    timing: Timing,
}

fn open_codecs(
    profile: RecordingMode,
    hardware: Option<Backend>,
    slices: VideoSlices,
    scheduler: bool,
) -> io::Result<RecordingCodecs> {
    match hardware {
        // The capture pool can write the encoder's native chroma planes at either rate.
        None => RecordingCodecs::open_planar(profile, slices, scheduler),
        Some(_) if slices.count().is_some() => Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "OpenH264 slices require software recording",
        )),
        Some(backend) => RecordingCodecs::require_hardware(profile, backend),
    }
}

impl Encoder {
    fn scheduler_trial(session: RecordingSession) -> io::Result<Self> {
        let codecs = RecordingCodecs::scheduler_trial(session.mode())?;
        let mut encoder = Self::initialize(session, None, codecs)?;
        encoder.timing.report_scheduler = true;
        Ok(encoder)
    }

    fn open_with(output: RecordingSession, hardware: Option<Backend>) -> io::Result<Self> {
        let codecs = open_codecs(output.mode(), hardware, VideoSlices::PluginDefault, false)?;
        Self::initialize(output, hardware, codecs)
    }

    fn initialize(
        mut output: RecordingSession,
        hardware: Option<Backend>,
        mut codecs: RecordingCodecs,
    ) -> io::Result<Self> {
        let profile = output.mode();
        let mut black = vec![128; profile.nv12_bytes()];
        black[..profile.width() * profile.height()].fill(16);
        let black = std::sync::Arc::<[u8]>::from(black);
        for index in 0..lead_frames(profile) {
            let ticks = i64::from(index * profile.ticks_per_frame());
            output.push(
                Track::Video,
                ticks,
                codecs.video_with_layout(codecs.layout(), black.clone())?,
            )?;
        }
        Ok(Self {
            codecs,
            output,
            pcm: AacInput::default(),
            audio_ticks: 0,
            frames: 0,
            timing: Timing::new(hardware, profile),
        })
    }

    fn samples(&mut self, samples: &[Stereo]) -> io::Result<Duration> {
        let mut output = Duration::ZERO;
        let mut send = |block: &[Stereo; AAC_FRAMES]| {
            let data = self.codecs.audio(block)?;
            let start = Instant::now();
            self.output.push(Track::Audio, self.audio_ticks, data)?;
            output += start.elapsed();
            self.audio_ticks += AAC_FRAMES as i64;
            Ok(())
        };
        self.pcm.push(samples, &mut send)?;
        Ok(output)
    }

    fn frame(
        &mut self,
        layout: Yuv420Layout,
        video: impl AsRef<[u8]> + Send + 'static,
        audio: &[Stereo],
        queued: Duration,
    ) -> io::Result<Option<Duration>> {
        let step = self.output.mode().ticks_per_frame();
        if audio.len() != step as usize {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "wrong PCM interval for video rate",
            ));
        }
        let start = Instant::now();
        let data = self.codecs.video_with_layout(layout, video)?;
        let encoded = Instant::now();
        self.output.push(
            Track::Video,
            AAC_DELAY as i64 + i64::from(self.frames) * i64::from(step),
            data,
        )?;
        let mixed = Instant::now();
        let audio_output = self.samples(audio)?;
        let slow = self.timing.observe_frame(
            start,
            queued,
            Stages {
                video: encoded.duration_since(start),
                avc: self.codecs.video_time(),
                audio: mixed.elapsed().saturating_sub(audio_output),
                output: mixed.duration_since(encoded) + audio_output,
            },
        );
        self.frames += 1;
        Ok(slow)
    }

    fn finish(mut self, expected: u32) -> io::Result<u32> {
        if self.frames != expected {
            return Err(io::Error::other("incomplete Linux recording"));
        }
        self.output.begin_encoder_drain();
        // Flush the delayed signal followed by only enough padding to
        // complete the last 1024-sample packet.
        self.samples(&[[0.0; 2]; AAC_DELAY])?;
        self.pcm.finish(|block| {
            let data = self.codecs.audio(block)?;
            self.output.push(Track::Audio, self.audio_ticks, data)
        })?;
        self.codecs.finish()?;
        let lead = lead_frames(self.output.mode());
        self.output.finish(expected + lead)
    }
}

/// A disposable encoder pair. Never request a picker, microphone or output file.
pub fn check_encoder(mode: RecordingMode, hardware: Option<Backend>) -> io::Result<()> {
    let elapsed = preflight::run_mode(&crate::Control::default(), mode, hardware)?
        .ok_or_else(|| io::Error::other("encoder check cancelled"))?;
    let name = hardware.map_or("openh264enc", Backend::factory);
    println!(
        "{} encoder check: {} video frames and {} AAC blocks in {:.3} ms ({name}, voaacenc). Capture and storage not tested.",
        mode.name(),
        crate::software_check::pictures(mode),
        crate::software_check::BLOCKS,
        elapsed.as_secs_f64() * 1000.0
    );
    Ok(())
}

pub fn synthetic(path: &Path) -> io::Result<()> {
    synthetic_for(path, crate::RecordingProfile::default())
}

pub fn synthetic_for(path: &Path, profile: crate::RecordingProfile) -> io::Result<()> {
    synthetic_with(path, profile, None)
}

pub fn synthetic_with(
    path: &Path,
    profile: impl Into<RecordingMode>,
    hardware: Option<Backend>,
) -> io::Result<()> {
    run_trial(path, profile.into(), hardware, false, 2)
}

pub fn scheduler_trial(path: &Path, profile: RecordingMode) -> io::Result<()> {
    run_trial(path, profile, None, true, 2)
}

/// Encode one flash and a stereo pulse per second without starting capture.
pub fn run_trial(
    path: &Path,
    profile: RecordingMode,
    hardware: Option<Backend>,
    scheduler: bool,
    seconds: u32,
) -> io::Result<()> {
    run_segmented_trial(path, profile, hardware, scheduler, seconds, None)
}

/// An optional MP4 rotation interval never resets the shared FLV encoder.
pub fn run_segmented_trial(
    path: &Path,
    profile: RecordingMode,
    hardware: Option<Backend>,
    scheduler: bool,
    seconds: u32,
    segment_seconds: Option<std::num::NonZeroU32>,
) -> io::Result<()> {
    if !(1..=studio_platform::linux_codecs::hardware::MAX_SECONDS).contains(&seconds)
        || (scheduler && hardware.is_some())
    {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "invalid encoder trial options",
        ));
    }
    let frames = profile.fps() * seconds;
    let session = match segment_seconds {
        Some(interval) => RecordingSession::diagnostic_segmented(path, interval, profile)?,
        None => RecordingSession::diagnostic_for(path, profile)?,
    };
    session.preflight(frames + lead_frames(profile), available_space)?;
    let name = hardware.map_or("openh264enc", Backend::factory);
    let mut encoder = if scheduler {
        Encoder::scheduler_trial(session)?
    } else {
        Encoder::open_with(session, hardware)?
    };
    println!("Linux codecs: {}", encoder.codecs.runtime_description());
    for index in 0..frames {
        let (nv12, audio) = crate::test_signal::frame(index, profile);
        // The diagnostic and preflight use neutral chroma in either layout.
        encoder.frame(
            encoder.codecs.layout(),
            nv12,
            &audio[..profile.ticks_per_frame() as usize],
            Duration::ZERO,
        )?;
    }
    let timing = encoder.timing.to_string();
    let count = encoder.finish(frames)?;
    println!("{timing}");
    println!(
        "{}: {count} synthetic MP4 segment(s) and shared.flv ({name}, voaacenc)",
        path.display()
    );
    Ok(())
}

/// Warm up the requested video encoder before the picker. The first video
/// packet remains in memory until the first audio packet arrives.
#[cfg(feature = "linux-pipewire")]
pub fn capture(
    session: RecordingSession,
    path: &Path,
    frames: u32,
    cursor: bool,
    control: &crate::Control,
) -> io::Result<crate::Outcome> {
    use crate::linux_av::{self, Interval};
    use std::{
        sync::{Arc, mpsc},
        thread,
    };
    use studio_platform::linux::video::{ENCODER_QUEUE_CAPACITY, SoftwareFrame};

    let mode = session.mode();
    if mode != control.mode() {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "recording mode mismatch",
        ));
    }
    struct Picture(Arc<SoftwareFrame>);
    impl AsRef<[u8]> for Picture {
        fn as_ref(&self) -> &[u8] {
            self.0.pixels()
        }
    }

    let Some(elapsed) = preflight::run(control)? else {
        return Ok(crate::Outcome::Cancelled);
    };
    let hardware = control.required_backend();
    let name = hardware.map_or("openh264enc", Backend::factory);
    let kind = if hardware.is_some() {
        "Hardware"
    } else {
        "Software"
    };
    eprintln!(
        "{kind} preflight: {} video frames and {} AAC blocks in {:.3} ms ({name}, voaacenc)",
        crate::software_check::pictures(mode),
        crate::software_check::BLOCKS,
        elapsed.as_secs_f64() * 1000.0
    );
    // Only opt-in software traces sample the streaming thread's run queue.
    // Keep the requested backend and the disposable preflight unchanged.
    let trace_gaps = control.trace_recording_gaps();
    let scheduler = trace_gaps && hardware.is_none();
    let slices = control.software_slices();
    let (codecs, trial) = if let Some(nice) = control.encoder_nice() {
        let (codecs, probe) = RecordingCodecs::priority_trial(mode, nice)?;
        (codecs, Some((nice, probe)))
    } else {
        (open_codecs(mode, hardware, slices, scheduler)?, None)
    };
    let mut encoder = Encoder::initialize(session, hardware, codecs)?;
    if let Some((_, probe)) = &trial
        && !probe.verified(lead_frames(mode))
    {
        return Err(io::Error::other(
            "OpenH264 nice trial could not verify lead pictures",
        ));
    }
    if scheduler {
        encoder
            .timing
            .trace_interruption(control.watch_encoder_intervals());
    }
    if let Some(n) = slices.count() {
        eprintln!("OpenH264 recording: {n} fixed slices per picture, {n} requested workers");
    }
    if control.stop_requested() {
        return Ok(crate::Outcome::Cancelled);
    }
    control.encoder_ready(if hardware.is_some() {
        eprintln!("Recording codecs: {}", encoder.codecs.runtime_description());
        crate::RecordingEncoder::LinuxHardware {
            factory: name,
            preflight: elapsed,
        }
    } else {
        crate::RecordingEncoder::OpenH264 { preflight: elapsed }
    })?;
    let (tx, rx) = mpsc::sync_channel::<(Instant, Interval)>(ENCODER_QUEUE_CAPACITY);
    let (notify, vacancies) = queue::vacancies();
    let progress = control.track_queue(ENCODER_QUEUE_CAPACITY)?;
    let mut trace = trace_gaps.then(trace::SlowFrames::new);
    let publication = trace_gaps.then(|| {
        let progress = encoder.output.progress();
        progress.enable_sync_sampling(|| {
            let counters = studio_platform::linux::current_thread_counters();
            studio_core::recording::ThreadCounters {
                cpu: counters.cpu,
                runnable_wait: counters.runnable_wait,
            }
        });
        progress
    });
    let layout = encoder.codecs.layout();
    let worker = thread::Builder::new()
        .name(format!("linux-{name}"))
        .spawn(move || {
            let result = rx.into_iter().try_for_each(|(sent, interval)| {
                let _active = progress.received();
                // Release the producer as soon as a slot is free, before
                // spending any more time in the codecs or output sink.
                let _ = notify.try_send(());
                let start = trace.as_ref().map(|_| trace::now());
                let queued = sent.elapsed();
                let slow = encoder.frame(
                    interval.picture.layout(),
                    Picture(interval.picture),
                    &interval.samples[..],
                    queued,
                )?;
                if let (Some(trace), Some(publication), Some(start)) =
                    (&mut trace, &publication, start)
                {
                    let end = trace::now();
                    let frame = encoder.frames - 1;
                    if let Some(work) = slow {
                        trace.record(frame, start, end, work, encoder.codecs.video_time());
                    }
                    trace.check_rotation(publication, frame, start, end, queued, &encoder.timing);
                }
                if let Some(peak) = encoder.timing.peak_window() {
                    progress.publish_peak(peak);
                }
                Ok::<_, io::Error>(())
            });
            // Snapshot completed intervals even when the next frame failed.
            // Do this once after the last active-frame guard has been dropped.
            progress.publish_report(encoder.frames, &encoder.timing);
            result.map(|()| (encoder, trace))
        })?;
    let microphone = match control.microphone_pin() {
        Some(pin) if pin.is_bound() => "the original PipeWire microphone",
        Some(_) => "the default microphone to keep for this session",
        None => "microphone",
    };
    let lead = if lead_frames(mode) == 1 {
        "one black lead-in frame"
    } else {
        "two black lead-in frames"
    };
    eprintln!(
        "Select video to record with default system audio and {microphone}. {kind} {} ({name}, voaacenc), {} s plus {lead}.",
        mode.name(),
        frames / mode.fps()
    );
    let mut pressure = queue::Pressure {
        control: Some(control),
        mode,
        hardware: hardware.map(Backend::factory),
        ..Default::default()
    };
    let mut retries = retry::Trace::default();
    let mut observed = trace_gaps.then_some(&mut retries);
    let stats = &mut pressure;
    let mut interrupted = None;
    let result = linux_av::run(
        mode,
        layout,
        frames,
        control,
        cursor,
        &mut interrupted,
        move |interval, devices, deadline| {
            if let Some(trace) = observed.as_deref_mut() {
                return trace.submit(stats, &tx, interval, deadline, &vacancies, devices);
            }
            let mut retry = retry::Retry::default();
            stats.submit(&tx, interval, deadline, Instant::now, || {
                retry.service_inputs(deadline, &vacancies, devices, None)
            })
        },
    );
    // Selection releases the sender on every exit. Drain all accepted
    // intervals before deciding whether the last segment can be closed.
    let joined = worker.join();
    // Report only after capture and worker teardown. Diagnostics must not
    // replace the original error or prevent sealing a drained prefix.
    if trace_gaps {
        let _ = retries.write(&mut io::stderr().lock());
    }
    let timing = control.encoder_report().unwrap_or(Timing::EMPTY);
    let joined = match joined {
        Ok(result) => result.inspect_err(|_| eprintln!("{timing}")),
        Err(_) => Err(io::Error::other("Linux encoder worker panicked")),
    };
    let (encoder, trace) = queue::joined(&result, joined)?;
    if let Some((nice, probe)) = trial {
        use std::io::Write;
        let pictures = encoder.frames + lead_frames(mode);
        // Keep failed diagnostics independent of draining accepted media.
        let _ = writeln!(
            io::stderr().lock(),
            "OpenH264 nice trial: target {}, pictures {pictures}, verified {}",
            nice.value(),
            probe.verified(pictures)
        );
    }
    if pressure.recovered != 0 {
        eprintln!(
            "Encoder queue recovered on {} intervals, longest retry {:.3} ms",
            pressure.recovered,
            pressure.longest.as_secs_f64() * 1_000.0
        );
    }
    let report = match result {
        Ok(Some(report)) => report,
        Ok(None) => return Ok(crate::Outcome::Cancelled),
        Err(error) => {
            use std::io::Write;
            // Keep relative diagnostic timing outside the failure and clipboard.
            // A closed diagnostic pipe must not block sealing accepted media.
            let peak = interrupted.and_then(|(anchor, history)| {
                encoder.timing.interrupted_peak(anchor, history.as_ref())
            });
            let failure =
                queue::finish_accepted(error, control.frames(), encoder.frames, |accepted| {
                    encoder.finish(accepted)
                });
            let mut output = io::stderr().lock();
            let _ = writeln!(output, "{timing}");
            if let Some(peak) = peak {
                let _ = writeln!(output, "{peak}");
            }
            return Err(failure);
        }
    };
    let count = encoder
        .finish(report.frames)
        .inspect_err(|_| eprintln!("{timing}"))?;
    println!("{timing}");
    if let Some(trace) = trace {
        println!("{trace}");
    }
    report.print();
    println!(
        "{}: {count} completed MP4 segment(s) ({name}, voaacenc)",
        path.display()
    );
    Ok(crate::Outcome::Saved { segments: count })
}

#[test]
#[ignore = "requires OpenH264 and VisualOn AAC"]
fn software_recording_accepts_planar_input_at_both_rates() -> io::Result<()> {
    for mode in RecordingMode::ALL {
        let mut codecs = open_codecs(mode, None, VideoSlices::PluginDefault, false)?;
        assert_eq!(codecs.layout(), Yuv420Layout::I420);
        let (pixels, _) = crate::test_signal::frame(0, mode);
        assert!(
            !codecs
                .video_with_layout(Yuv420Layout::I420, pixels)?
                .is_empty()
        );
        assert!(!codecs.audio(&[[0.0; 2]; AAC_FRAMES])?.is_empty());
        codecs.finish()?;
    }
    Ok(())
}

#[test]
fn lead_and_flash_use_the_same_audio_origin_at_both_rates() {
    for mode in RecordingMode::ALL {
        let (captured, stored) = crate::frame_counts(mode, std::num::NonZeroU32::MIN).unwrap();
        assert_eq!(stored - captured, lead_frames(mode));
        assert_eq!(lead_frames(mode) * mode.ticks_per_frame(), AAC_DELAY as u32);
        for index in [0, mode.fps() / 2, mode.fps()] {
            let (picture, audio) = crate::test_signal::frame(index, mode);
            assert!(
                picture[mode.width() * mode.height()..]
                    .iter()
                    .all(|&byte| byte == 128)
            );
            let flash = index != mode.fps() / 2;
            assert_eq!(picture[0] == 235, flash);
            assert_eq!(audio[0][0] > 0.0, flash);
            assert_eq!(audio[480], [0.0; 2]);
        }
    }
}
