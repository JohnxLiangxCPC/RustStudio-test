//! State for one timed screen diagnostic. The native driver serializes calls
//! from the start handler, sample queue, error delegate and main thread.
use super::{
    audio::{AudioReport, AudioTimeline, Packet},
    handoff::Batch,
    microphone::{MicrophoneReport, MicrophoneTimeline, Reading},
    pixels::Frame,
    timeline::{Report, Sample, SampleTime, Timeline},
};
use crate::DeliveryStall;
use std::{
    io,
    ops::ControlFlow,
    time::{Duration, Instant},
};

const TIMEOUT: Duration = Duration::from_secs(5);

#[test]
fn failed_cleanup_suppresses_recovery_but_keeps_the_original_diagnostic() {
    use crate::after_capture_cleanup as after_cleanup;
    let stall = || {
        Err::<(), _>(io::Error::new(
            io::ErrorKind::TimedOut,
            DeliveryStall::Microphone,
        ))
    };
    let good = after_cleanup(stall(), [Ok(()), Ok(())]).unwrap_err();
    assert_eq!(
        DeliveryStall::from_error(&good),
        Some(DeliveryStall::Microphone)
    );
    let failed = after_cleanup(
        stall(),
        [
            Err(io::Error::other("stop failed")),
            Ok(()),
            Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "access revoked",
            )),
        ],
    );
    let error = after_cleanup(failed, [Err(io::Error::other("detach failed"))]).unwrap_err();
    assert_eq!(DeliveryStall::from_error(&error), None);
    assert_eq!(error.kind(), io::ErrorKind::TimedOut);
    let summary = error.to_string();
    assert!(summary.starts_with(&good.to_string()));
    for reason in ["stop failed", "access revoked", "detach failed"] {
        assert!(summary.contains(reason));
    }
    let denied = after_cleanup(
        Ok(7),
        [
            Ok(()),
            Err(io::Error::from(io::ErrorKind::PermissionDenied)),
        ],
    );
    assert_eq!(denied.unwrap_err().kind(), io::ErrorKind::PermissionDenied);
    assert_eq!(after_cleanup(Ok(7), [Ok(()), Ok(())]).unwrap(), 7);
}

#[derive(Clone, Copy, PartialEq, Eq)]
pub(super) enum Tracks {
    Screen,
    Playback,
    Dual,
}

/// Polled by the main-thread capture driver, never a native callback.
#[derive(Clone, Copy, PartialEq, Eq)]
pub enum CaptureAction {
    /// Monitor the selected source with all startup and liveness checks.
    /// The first Continue permanently starts the timed phase.
    Preview,
    Continue,
    /// Stop before submitting any media. Do not demand a sample report.
    Cancel,
    /// Deliver the final pending batch, then return the validated report.
    Finish,
}

struct Microphone {
    timeline: MicrophoneTimeline,
    host: Option<(SampleTime, SampleTime)>,
    deadline: Instant,
}

impl Microphone {
    fn push(&mut self, now: Instant, (reading, time): (Reading, SampleTime)) -> io::Result<()> {
        if let Some((_, last)) = self.host
            && time.difference(last)?.0 <= 0
        {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "Microphone host time did not advance.",
            ));
        }
        self.timeline.push(reading)?;
        self.host.get_or_insert((time, time)).1 = time;
        self.deadline = now + Duration::from_secs(1);
        Ok(())
    }

    fn report(&self) -> io::Result<MicrophoneObservation> {
        Ok(MicrophoneObservation {
            report: self.timeline.report()?,
            host: self
                .host
                .ok_or_else(|| io::Error::other("Missing microphone host time."))?,
        })
    }
}

#[derive(Debug)]
pub(super) struct MicrophoneObservation {
    pub report: MicrophoneReport,
    pub host: (SampleTime, SampleTime),
}

struct SystemAudio {
    timeline: AudioTimeline,
    deadline: Instant,
}

#[derive(Debug)]
pub(super) struct Observation {
    pub video: Report,
    pub audio: Option<AudioReport>,
    pub microphone: Option<MicrophoneObservation>,
}

pub(super) struct Session {
    pub pending: Option<Batch>,
    pub pixels: Option<Frame>,
    microphone: Option<Microphone>,
    audio: Option<SystemAudio>,
    timeline: Timeline,
    duration: Duration,
    startup: Instant,
    started: bool,
    preview: bool,
    end: Option<Instant>,
    stall: Option<Instant>,
    result: Option<io::Result<Observation>>,
    closed: bool,
}

impl Session {
    pub fn new(now: Instant, duration: Duration, tracks: Tracks) -> Self {
        Self {
            pending: None,
            pixels: None,
            microphone: (tracks == Tracks::Dual).then(|| Microphone {
                timeline: MicrophoneTimeline::default(),
                host: None,
                deadline: now + TIMEOUT,
            }),
            audio: (tracks != Tracks::Screen).then(|| SystemAudio {
                timeline: AudioTimeline::default(),
                deadline: now + TIMEOUT,
            }),
            timeline: Timeline::default(),
            duration,
            startup: now + TIMEOUT,
            started: false,
            preview: false,
            end: None,
            stall: None,
            result: None,
            closed: false,
        }
    }

    pub fn with_preview(mut self, preview: bool) -> Self {
        self.preview = preview;
        self
    }

    fn report(&self) -> io::Result<Observation> {
        let video = self.timeline.report()?;
        let audio = self
            .audio
            .as_ref()
            .map(|input| input.timeline.report(video.first))
            .transpose()?;
        let microphone = self
            .microphone
            .as_ref()
            .map(Microphone::report)
            .transpose()?;
        Ok(Observation {
            video,
            audio,
            microphone,
        })
    }

    /// Check deadlines in callbacks too. A delayed main-thread poll cannot
    /// extend the sample interval or revive a timed-out stream.
    fn active(&mut self, now: Instant) -> bool {
        if self.closed || self.result.is_some() {
            return false;
        }
        let timeout = io::ErrorKind::TimedOut;
        let failure = if now >= self.startup && !self.started {
            io::Error::new(
                timeout,
                "ScreenCaptureKit did not confirm startup within five seconds.",
            )
        } else if now >= self.startup && !self.timeline.received() {
            io::Error::new(timeout, "No complete screen frame within five seconds.")
        } else if let Some(input) = &self.audio
            && now >= input.deadline
            && self.end.is_none_or(|end| input.deadline <= end)
        {
            if input.timeline.received() && self.started && self.timeline.received() {
                io::Error::new(timeout, DeliveryStall::Playback)
            } else {
                io::Error::new(
                    timeout,
                    "No system audio during startup. Check the selected source and audio access.",
                )
            }
        } else if let Some(mic) = &self.microphone
            && now >= mic.deadline
            && self.end.is_none_or(|end| mic.deadline <= end)
        {
            if mic.host.is_some() && self.started && self.timeline.received() {
                io::Error::new(timeout, DeliveryStall::Microphone)
            } else {
                io::Error::new(
                    timeout,
                    "No microphone input during startup. Check the device and microphone access.",
                )
            }
        } else if let Some(stall) = self.stall
            && self.timeline.received()
            && self.end.is_none_or(|end| stall <= end)
            && now >= stall
        {
            io::Error::new(timeout, DeliveryStall::Screen)
        } else if self.started && self.end.is_some_and(|end| now >= end) {
            self.result = Some(self.report());
            return false;
        } else {
            return true;
        };
        self.result = Some(Err(failure));
        false
    }

    pub fn start(&mut self, now: Instant, result: io::Result<()>) {
        if self.active(now) && !self.started {
            match result {
                Ok(()) => self.started = true,
                Err(e) => self.fail(e),
            }
        }
    }

    pub fn fail(&mut self, error: io::Error) {
        if !self.closed && self.result.is_none() {
            self.result = Some(Err(error));
        }
    }

    #[cfg(test)]
    fn sample(&mut self, now: Instant, result: io::Result<Sample>) {
        self.screen(now, result, |_| panic!("unexpected pixel request"));
    }

    pub fn screen(
        &mut self,
        now: Instant,
        result: io::Result<Sample>,
        copy: impl FnOnce(&mut [u8]) -> io::Result<()>,
    ) {
        if !self.active(now) || self.end.is_some_and(|end| now >= end) {
            return;
        }
        let sample = match result {
            Ok(sample) => sample,
            Err(error) => return self.fail(error),
        };
        if let Err(error) = self.timeline.push(sample) {
            return self.fail(error);
        }
        if let Sample::Complete(time) = sample {
            if let Some(frame) = &mut self.pixels
                && let Err(error) = frame.accept(time, copy)
            {
                return self.fail(error);
            }
            if !self.preview {
                self.end.get_or_insert(now + self.duration);
            }
        }
        if matches!(sample, Sample::Complete(_) | Sample::Idle) {
            self.stall = Some(now + TIMEOUT);
        }
    }

    pub fn audio(
        &mut self,
        now: Instant,
        result: io::Result<Packet>,
        pcm: &[studio_media::Stereo],
    ) {
        if !self.active(now) || self.end.is_some_and(|end| now >= end) {
            return;
        }
        if let Some(input) = &mut self.audio {
            match result.and_then(|packet| {
                let time = packet.time;
                input.timeline.push(packet)?;
                if let Some(batch) = &mut self.pending {
                    batch.playback(time, pcm)?;
                }
                Ok(())
            }) {
                Ok(()) => input.deadline = now + Duration::from_secs(1),
                Err(error) => self.fail(error),
            }
        }
    }

    pub fn microphone(
        &mut self,
        now: Instant,
        result: io::Result<(Reading, SampleTime)>,
        pcm: &[f32],
    ) {
        if !self.active(now) || self.end.is_some_and(|end| now >= end) {
            return;
        }
        if let Some(mic) = &mut self.microphone
            && let Err(error) = result.and_then(|(reading, time)| {
                mic.push(now, (reading, time))?;
                if let Some(batch) = &mut self.pending {
                    batch.microphone(time, pcm)?;
                }
                Ok(())
            })
        {
            self.fail(error);
        }
    }

    /// A stop cannot turn an earlier callback failure or a due timeout into
    /// success. Wait for startup confirmation before closing a submitted stream.
    pub fn poll(
        &mut self,
        now: Instant,
        action: CaptureAction,
    ) -> io::Result<ControlFlow<Option<Observation>>> {
        if let Some(result) = self.take(now) {
            return result.map(|report| {
                ControlFlow::Break((action != CaptureAction::Cancel).then_some(report))
            });
        }
        if self.preview && action == CaptureAction::Continue {
            self.preview = false;
            if self.timeline.received() {
                self.end = Some(now + self.duration);
            }
        }
        if self.closed
            || !self.started
            || matches!(action, CaptureAction::Preview | CaptureAction::Continue)
        {
            return Ok(ControlFlow::Continue(()));
        }
        self.closed = true;
        if action == CaptureAction::Cancel {
            return Ok(ControlFlow::Break(None));
        }
        self.report().map(|report| ControlFlow::Break(Some(report)))
    }

    pub fn take(&mut self, now: Instant) -> Option<io::Result<Observation>> {
        self.active(now);
        let result = self.result.take()?;
        self.closed = true;
        Some(result)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn frame(ticks: i64) -> io::Result<Sample> {
        SampleTime::new(ticks, 30, 0).map(Sample::Complete)
    }

    fn pixel_session(now: Instant) -> Session {
        use crate::macos::{Source, SourceKind};
        let mut session = Session::new(now, Duration::from_secs(1), Tracks::Screen);
        session.pixels = Some(
            Frame::new(Source {
                kind: SourceKind::Display,
                width: 1,
                height: 1,
                scale: 1.0,
            })
            .unwrap(),
        );
        session.start(now, Ok(()));
        session
    }

    #[test]
    fn screen_copy_is_opt_in_and_keeps_complete_counts_while_busy() {
        use crate::macos::pixels::Converter;
        use studio_media::codec::RecordingProfile;
        let now = Instant::now();
        let mut state = pixel_session(now);
        state.sample(now, Ok(Sample::Started));
        state.sample(now, Ok(Sample::Idle));
        state.screen(now, frame(1), |out| {
            out.fill(0);
            Ok(())
        });
        state.sample(now, frame(2));
        let mut first = Frame::take(&mut state.pixels).unwrap();
        state.sample(now, frame(3));
        let mut delivered = vec![];
        let mut consume = |time: SampleTime, _: Instant, _: &[u8]| {
            delivered.push(time.pts.ticks);
            Ok(())
        };
        let mut driver = Converter::new(RecordingProfile::Hd30, &mut consume);
        driver.deliver(&mut first).unwrap();
        state.pixels = Some(first);
        state.screen(now, frame(4), |out| {
            out.fill(255);
            Ok(())
        });
        let end = now + Duration::from_secs(1);
        state.sample(end, frame(5));
        let report = state.take(end).unwrap().unwrap().video;
        driver
            .deliver(&mut Frame::take(&mut state.pixels).unwrap())
            .unwrap();
        let stats = driver.finish(report.complete).unwrap();
        assert_eq!(delivered, [1, 4]);
        assert_eq!((stats.converted, stats.skipped, report.idle), (2, 2, 1));
    }

    #[test]
    fn mapping_error_stops_delivery_and_rejected_timestamps_never_map() {
        let now = Instant::now();
        let mut state = pixel_session(now);
        state.screen(now, frame(1), |_| Err(io::Error::other("read lock")));
        state.sample(now, frame(2));
        assert_eq!(
            state.take(now).unwrap().unwrap_err().to_string(),
            "read lock"
        );
        assert!(Frame::take(&mut state.pixels).is_none());
        let mut state = pixel_session(now);
        state.screen(now, frame(1), |_| Ok(()));
        assert!(Frame::take(&mut state.pixels).is_some());
        state.pixels = pixel_session(now).pixels;
        state.sample(now, frame(1));
        assert!(state.take(now).unwrap().is_err());
        assert!(Frame::take(&mut state.pixels).is_none());
    }

    #[test]
    fn start_and_first_frame_can_arrive_in_either_order() {
        let now = Instant::now();
        let first = now + Duration::from_secs(2);
        for early_start in [true, false] {
            let mut session = Session::new(now, Duration::from_secs(2), Tracks::Screen);
            if early_start {
                session.start(now, Ok(()));
            }
            session.sample(first, frame(2));
            if !early_start {
                session.start(first, Ok(()));
            }
            session.sample(first + Duration::from_secs(1), frame(32));
            assert!(session.take(first + Duration::from_secs(1)).is_none());
            let end = first + Duration::from_secs(2);
            session.sample(end, frame(62));
            let observation = session.take(end).unwrap().unwrap();
            assert!(observation.audio.is_none());
            let report = observation.video;
            assert_eq!(report.complete, 2);
            assert_eq!(report.span, Duration::from_secs(1));
            session.fail(io::Error::other("late stop"));
            assert!(session.take(end).is_none());
        }
    }

    #[test]
    fn preview_does_not_spend_or_restart_the_recording_budget() {
        let now = Instant::now();
        let mut session =
            Session::new(now, Duration::from_secs(1), Tracks::Screen).with_preview(true);
        session.start(now, Ok(()));
        session.sample(now, frame(0));
        for second in [4, 8, 12] {
            let at = now + Duration::from_secs(second);
            session.sample(at, Ok(Sample::Idle));
            assert!(
                session
                    .poll(at, CaptureAction::Preview)
                    .unwrap()
                    .is_continue()
            );
        }
        let start = now + Duration::from_secs(12);
        for (ms, request) in [
            (0, CaptureAction::Continue),
            (500, CaptureAction::Preview),
            (999, CaptureAction::Continue),
        ] {
            assert!(
                session
                    .poll(start + Duration::from_millis(ms), request)
                    .unwrap()
                    .is_continue()
            );
        }
        let report = session
            .take(start + Duration::from_secs(1))
            .unwrap()
            .unwrap();
        assert_eq!((report.video.complete, report.video.idle), (1, 3));
    }

    #[test]
    fn preview_keeps_startup_screen_and_audio_deadlines() {
        let now = Instant::now();
        let preview = |tracks| {
            let mut s = Session::new(now, Duration::from_secs(1), tracks).with_preview(true);
            s.start(now, Ok(()));
            s
        };
        let mut empty = preview(Tracks::Screen);
        assert_eq!(
            empty
                .poll(now + TIMEOUT, CaptureAction::Preview)
                .unwrap_err()
                .kind(),
            io::ErrorKind::TimedOut
        );
        let mut screen = preview(Tracks::Screen);
        screen.sample(now, frame(0));
        let failure = screen
            .poll(now + TIMEOUT, CaptureAction::Continue)
            .unwrap_err();
        assert_eq!(
            DeliveryStall::from_error(&failure),
            Some(DeliveryStall::Screen)
        );
        let mut audio = preview(Tracks::Playback);
        audio.sample(now, frame(0));
        audio.audio(now, silence(0, 0), &[]);
        let failure = audio
            .poll(now + Duration::from_secs(1), CaptureAction::Cancel)
            .unwrap_err();
        assert_eq!(
            DeliveryStall::from_error(&failure),
            Some(DeliveryStall::Playback)
        );
        let mut cancelled = preview(Tracks::Screen);
        assert!(matches!(
            cancelled.poll(now, CaptureAction::Cancel).unwrap(),
            ControlFlow::Break(None)
        ));
    }

    #[test]
    fn idle_does_not_start_capture_but_keeps_a_static_source_alive() {
        let now = Instant::now();
        for initial in [true, false] {
            let mut session = Session::new(now, Duration::from_secs(10), Tracks::Screen);
            session.start(now, Ok(()));
            if initial {
                session.sample(now, frame(1));
            }
            for second in [4, 8] {
                session.sample(now + Duration::from_secs(second), Ok(Sample::Idle));
            }
            let result = session.take(now + Duration::from_secs(10)).unwrap();
            if initial {
                let report = result.unwrap().video;
                assert_eq!((report.complete, report.idle), (1, 2));
            } else {
                assert_eq!(result.unwrap_err().kind(), io::ErrorKind::TimedOut);
            }
        }
    }

    #[test]
    fn late_start_or_delivery_does_not_hide_timeout() {
        let now = Instant::now();
        for confirm in [true, false] {
            let mut session = Session::new(now, Duration::from_secs(8), Tracks::Screen);
            if confirm {
                session.start(now, Ok(()));
            }
            session.sample(now, frame(0));
            session.start(now + TIMEOUT, Ok(()));
            session.sample(now + TIMEOUT, frame(1));
            assert_eq!(
                session
                    .take(now + Duration::from_secs(10))
                    .unwrap()
                    .unwrap_err()
                    .kind(),
                io::ErrorKind::TimedOut
            );
        }
    }

    #[test]
    fn delayed_start_acknowledgement_does_not_extend_the_observation() {
        let now = Instant::now();
        let mut session = Session::new(now, Duration::from_secs(1), Tracks::Screen);
        session.sample(now, frame(0));
        let late = now + Duration::from_secs(2);
        session.sample(late, frame(60));
        assert!(session.take(late).is_none());
        session.start(late, Ok(()));
        assert_eq!(session.take(late).unwrap().unwrap().video.complete, 1);
    }

    fn silence(tick: i64, epoch: i64) -> io::Result<Packet> {
        let mut packet = Packet::new(SampleTime::new(tick, 48000, epoch)?);
        packet.interleaved(&[0.0; 960])?;
        Ok(packet)
    }

    #[test]
    fn silent_preroll_counts_and_late_callbacks_do_not_extend_the_interval() {
        let now = Instant::now();
        let mut session = Session::new(now, Duration::from_secs(1), Tracks::Playback);
        session.audio(now, silence(-480, 0), &[]);
        session.start(now, Ok(()));
        let first = now + Duration::from_millis(10);
        session.sample(first, frame(0));
        session.audio(first + Duration::from_millis(50), silence(0, 0), &[]);
        let end = first + Duration::from_secs(1);
        session.audio(end, Err(io::Error::other("late")), &[]);
        let audio = session.take(end + TIMEOUT).unwrap().unwrap().audio.unwrap();
        assert_eq!((audio.packets, audio.frames, audio.offset), (2, 960, -480));
        assert_eq!(audio.peak, [0.0; 2]);
    }

    #[test]
    fn no_audio_fails_at_the_earlier_of_end_and_startup_deadline() {
        let now = Instant::now();
        for seconds in [1, 10] {
            let duration = Duration::from_secs(seconds);
            let mut session = Session::new(now, duration, Tracks::Playback);
            session.start(now, Ok(()));
            session.sample(now, frame(0));
            let deadline = now + TIMEOUT.min(duration);
            session.audio(deadline, silence(0, 0), &[]);
            let error = session.take(deadline).unwrap().unwrap_err();
            assert!(error.to_string().contains("audio"));
            assert_eq!(DeliveryStall::from_error(&error), None);
        }
    }

    #[test]
    fn only_a_live_screen_timeout_is_a_delivery_stall() {
        let now = Instant::now();
        for sample in [
            None,
            Some(frame(0)),
            Some(Ok(Sample::Stopped)),
            Some(Ok(Sample::Suspended)),
        ] {
            let mut session = Session::new(now, TIMEOUT * 2, Tracks::Screen);
            session.start(now, Ok(()));
            let live = matches!(sample, Some(Ok(Sample::Complete(_))));
            if let Some(sample) = sample {
                session.sample(now, sample);
            }
            let error = session.take(now + TIMEOUT).unwrap().unwrap_err();
            assert_eq!(
                DeliveryStall::from_error(&error),
                live.then_some(DeliveryStall::Screen)
            );
        }
        let generic = io::Error::new(io::ErrorKind::TimedOut, DeliveryStall::Screen.to_string());
        assert_eq!(DeliveryStall::from_error(&generic), None);
    }

    #[test]
    fn video_heartbeats_and_late_audio_cannot_mask_a_stall() {
        let now = Instant::now();
        let mut session = Session::new(now, Duration::from_secs(2), Tracks::Playback);
        session.start(now, Ok(()));
        session.sample(now, frame(0));
        session.audio(now, silence(0, 0), &[]);
        session.sample(now + Duration::from_millis(800), Ok(Sample::Idle));
        session.audio(now + Duration::from_secs(1), silence(480, 0), &[]);
        let error = session.take(now + TIMEOUT).unwrap().unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::TimedOut);
        assert!(error.to_string().contains("audio"));
        assert_eq!(
            DeliveryStall::from_error(&error),
            Some(DeliveryStall::Playback)
        );
    }

    #[test]
    fn invalid_audio_or_mismatched_clock_epochs_prevent_joint_success() {
        let now = Instant::now();
        for packet in [
            silence(0, 1),
            Err(io::Error::from(io::ErrorKind::InvalidData)),
        ] {
            let mut session = Session::new(now, Duration::from_secs(1), Tracks::Playback);
            session.start(now, Ok(()));
            session.sample(now, frame(0));
            session.audio(now + Duration::from_millis(100), packet, &[]);
            assert_eq!(
                session.take(now + TIMEOUT).unwrap().unwrap_err().kind(),
                io::ErrorKind::InvalidData
            );
        }
    }

    fn microphone(sample: f64, host: i64) -> io::Result<(Reading, SampleTime)> {
        Ok((
            Reading::measure(sample, &[0.5; 480])?,
            SampleTime::new(host, 48000, 0)?,
        ))
    }

    #[test]
    fn joint_capture_preserves_preroll_and_uses_the_picture_deadline() {
        let now = Instant::now();
        let mut session = Session::new(now, Duration::from_secs(1), Tracks::Dual);
        session.microphone(now, microphone(0.0, 720), &[]);
        session.start(now, Ok(()));
        session.audio(now, silence(0, 0), &[]);
        let first = now + Duration::from_millis(10);
        session.sample(first, frame(1));
        let later = first + Duration::from_millis(100);
        session.audio(later, silence(480, 0), &[]);
        session.microphone(later, microphone(480.0, 1200), &[]);
        let end = first + Duration::from_secs(1);
        session.microphone(end, Err(io::Error::other("late")), &[]);
        let result = session.take(end + TIMEOUT).unwrap().unwrap();
        let mic = result.microphone.unwrap();
        assert_eq!((mic.host.0.pts.ticks, mic.host.1.pts.ticks), (720, 1200));
        assert_eq!(
            (mic.report.buffers, mic.report.samples, mic.report.peak),
            (2, 960, 0.5)
        );
        assert_eq!(result.audio.unwrap().packets, 2);
    }

    #[test]
    fn missing_or_stalled_microphone_cannot_be_masked_by_playback() {
        let now = Instant::now();
        for present in [true, false] {
            let mut session = Session::new(now, Duration::from_secs(2), Tracks::Dual);
            session.start(now, Ok(()));
            session.sample(now, frame(0));
            if present {
                session.microphone(now, microphone(0.0, 0), &[]);
            }
            for i in 0..4 {
                session.audio(
                    now + Duration::from_millis(i * 500),
                    silence(i as i64 * 480, 0),
                    &[],
                );
            }
            let error = session.take(now + TIMEOUT).unwrap().unwrap_err();
            assert!(error.to_string().to_lowercase().contains("microphone"));
            assert_eq!(
                DeliveryStall::from_error(&error),
                present.then_some(DeliveryStall::Microphone)
            );
        }
    }

    #[test]
    fn joint_capture_rejects_unusable_host_clock_even_if_local_samples_advance() {
        for second in [
            microphone(480.0, 300),
            microphone(480.0, 299),
            Err(io::Error::from(io::ErrorKind::InvalidData)),
        ] {
            let now = Instant::now();
            let mut session = Session::new(now, Duration::from_secs(1), Tracks::Dual);
            session.microphone(now, microphone(0.0, 300), &[]);
            session.microphone(now, second, &[]);
            assert_eq!(
                session.take(now).unwrap().unwrap_err().kind(),
                io::ErrorKind::InvalidData
            );
        }
    }

    #[test]
    fn completed_session_drains_only_accepted_pcm_in_callback_order() {
        use crate::macos::handoff::InputKind;
        let now = Instant::now();
        let mut session = Session::new(now, Duration::from_secs(1), Tracks::Dual);
        session.pending = Some(Batch::new());
        session.start(now, Ok(()));
        session.sample(now, frame(0));
        let later = now + Duration::from_millis(100);
        session.microphone(later, microphone(0.0, 1200), &[0.5; 480]);
        session.audio(later, silence(100, 0), &[[0.0; 2]; 480]);
        let end = now + Duration::from_secs(1);
        session.audio(end, silence(580, 0), &[[0.0; 2]; 480]);
        session.take(end).unwrap().unwrap();
        session.microphone(end, microphone(480.0, 1680), &[0.5; 480]);
        let mut seen = Vec::new();
        session
            .pending
            .as_mut()
            .unwrap()
            .drain(Ok, &mut |kind, start, pcm| {
                seen.push((kind, start, pcm.len(), pcm[0]));
                Ok(())
            })
            .unwrap();
        assert_eq!(
            seen,
            [
                (InputKind::Microphone, 1200, 480, [0.5; 2]),
                (InputKind::Playback, 100, 480, [0.0; 2])
            ]
        );
    }

    #[test]
    fn oversized_mix_batch_fails_before_publication() {
        let now = Instant::now();
        let mut session = Session::new(now, Duration::from_secs(2), Tracks::Dual);
        session.pending = Some(Batch::new());
        for i in 0..11 {
            session.microphone(now, microphone((i * 480) as f64, i * 480), &[0.5; 480]);
        }
        let error = session.take(now).unwrap().unwrap_err();
        assert!(error.to_string().contains("capacity"));
    }

    #[test]
    fn preserve_the_first_callback_error() {
        let now = Instant::now();
        for failure in 0..3 {
            let mut session = Session::new(now, Duration::from_secs(1), Tracks::Screen);
            let error = io::Error::other("original");
            match failure {
                0 => session.start(now, Err(error)),
                1 => session.sample(now, Err(error)),
                _ => session.fail(error),
            }
            session.start(now, Ok(()));
            session.sample(now, frame(1));
            session.fail(io::Error::other("secondary"));
            assert_eq!(
                session
                    .take(now + TIMEOUT)
                    .unwrap()
                    .unwrap_err()
                    .to_string(),
                "original"
            );
        }
    }
}

#[cfg(test)]
mod stop_tests {
    use super::*;

    #[test]
    fn cancellation_waits_for_start_and_closes_without_requiring_media() {
        let now = Instant::now();
        let mut state = Session::new(now, TIMEOUT, Tracks::Dual);
        assert!(
            state
                .poll(now, CaptureAction::Cancel)
                .unwrap()
                .is_continue()
        );
        state.start(now, Ok(()));
        assert!(matches!(
            state.poll(now, CaptureAction::Cancel).unwrap(),
            ControlFlow::Break(None)
        ));
        state.fail(io::Error::other("late"));
        assert!(state.take(now + TIMEOUT).is_none());
    }

    #[test]
    fn early_finish_reports_once_and_rejects_missing_tracks() {
        let now = Instant::now();
        for tracks in [Tracks::Screen, Tracks::Dual] {
            let mut state = Session::new(now, TIMEOUT, tracks);
            state.start(now, Ok(()));
            state.sample(
                now,
                Ok(Sample::Complete(SampleTime::new(0, 30, 0).unwrap())),
            );
            assert!(
                state
                    .poll(now, CaptureAction::Continue)
                    .unwrap()
                    .is_continue()
            );
            let end = state.poll(now, CaptureAction::Finish);
            if tracks == Tracks::Screen {
                assert_eq!(
                    end.unwrap().break_value().unwrap().unwrap().video.complete,
                    1
                );
            } else {
                assert!(end.is_err());
            }
            assert!(state.take(now + TIMEOUT).is_none());
        }
    }

    #[test]
    fn neither_stop_path_masks_failure_or_expired_startup() {
        for action in [CaptureAction::Cancel, CaptureAction::Finish] {
            let now = Instant::now();
            let mut state = Session::new(now, TIMEOUT, Tracks::Dual);
            state.start(now, Ok(()));
            state.fail(io::Error::other("device lost"));
            assert_eq!(
                state.poll(now, action).unwrap_err().to_string(),
                "device lost"
            );
            let mut state = Session::new(now, TIMEOUT, Tracks::Dual);
            assert_eq!(
                state.poll(now + TIMEOUT, action).unwrap_err().kind(),
                io::ErrorKind::TimedOut
            );
        }
    }
}
