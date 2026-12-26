//! Explicit, single-session H.264 checks and bounded NV12 submissions.
//! Registration alone does not establish that a device can encode.
mod video;
pub use video::Video;
mod latency;
use super::{TIMEOUT, gst};
use gst::prelude::*;
use gstreamer_app::AppSink;
pub use latency::Latency;
use std::{
    fs::File,
    io::{self, Write},
    path::Path,
    time::{Duration, Instant},
};
use studio_media::avc::AvcStream;
use studio_media::codec::RecordingMode;

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Backend {
    Va,
    VaLowPower,
    Nvenc,
}

/// Keep the exact failing video element separate from shared AAC, storage
/// and capture failures, even when an outer error adds publication details.
#[derive(Debug)]
struct VideoFailure {
    backend: Backend,
    cause: io::Error,
}

impl std::fmt::Display for VideoFailure {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        self.cause.fmt(f)
    }
}

impl std::error::Error for VideoFailure {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        Some(&self.cause)
    }
}

pub(super) fn video_failure(factory: &str, cause: io::Error) -> io::Error {
    let Some(backend) = Backend::ALL.into_iter().find(|b| b.factory() == factory) else {
        return cause;
    };
    io::Error::new(cause.kind(), VideoFailure { backend, cause })
}

impl Backend {
    pub const ALL: [Self; 3] = [Self::Va, Self::VaLowPower, Self::Nvenc];

    /// Identify a failed recording video encoder without parsing driver text.
    pub fn from_recording_error(error: &io::Error) -> Option<Self> {
        let mut source: &(dyn std::error::Error + 'static) = error;
        loop {
            if let Some(error) = source.downcast_ref::<io::Error>()
                && let Some(failure) = error
                    .get_ref()
                    .and_then(|e| e.downcast_ref::<VideoFailure>())
            {
                return Some(failure.backend);
            }
            source = source.source()?;
        }
    }

    pub fn plugin(self) -> &'static str {
        match self {
            Self::Va | Self::VaLowPower => "va",
            Self::Nvenc => "nvcodec",
        }
    }

    pub fn factory(self) -> &'static str {
        match self {
            Self::Va => "vah264enc",
            Self::VaLowPower => "vah264lpenc",
            Self::Nvenc => "nvh264enc",
        }
    }

    fn settings(self, profile: Profile) -> String {
        let options = match self {
            Self::Va | Self::VaLowPower => "b-frames=0 rate-control=cbr key-int-max",
            Self::Nvenc => "bframes=0 rc-mode=cbr zerolatency=true gop-size",
        };
        format!(
            "{} name=codec bitrate={} {options}={}",
            self.factory(),
            profile.kbps,
            profile.fps
        )
    }

    pub fn registration(self) -> io::Result<Registration> {
        gst::init().map_err(io::Error::other)?;
        let Some(plugin) = gst::Registry::get().find_plugin(self.plugin()) else {
            return Ok(Registration::MissingPlugin);
        };
        let version = plugin.version().to_string();
        if gst::ElementFactory::find(self.factory())
            .is_some_and(|f| f.plugin_name().as_deref() == Some(self.plugin()))
        {
            Ok(Registration::Registered(version))
        } else {
            Ok(Registration::MissingFactory(version))
        }
    }

    /// If requested, save the generated Annex B stream only after validation.
    pub fn probe(self, profile: Profile, sample: Option<&Path>) -> io::Result<Trial> {
        self.probe_for(profile, 1, sample)
    }

    /// Longer trials pace the generated source against the pipeline clock.
    pub fn probe_for(
        self,
        profile: Profile,
        seconds: u32,
        sample: Option<&Path>,
    ) -> io::Result<Trial> {
        let plan = TrialPlan::new(profile, seconds)?;
        if !matches!(self.registration()?, Registration::Registered(_)) {
            return Err(io::Error::new(
                io::ErrorKind::NotFound,
                format!("{} is not registered by {}", self.factory(), self.plugin()),
            ));
        }
        trial(plan, &self.settings(profile), sample)
    }
}

#[derive(Debug)]
pub enum Registration {
    MissingPlugin,
    MissingFactory(String),
    Registered(String),
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Profile {
    width: u32,
    height: u32,
    fps: u32,
    kbps: u32,
}

impl Profile {
    pub const ALL: [Self; 4] = [
        Self::from_mode(RecordingMode::Hd30),
        Self::from_mode(RecordingMode::Hd60),
        Self::from_mode(RecordingMode::FullHd30),
        Self::from_mode(RecordingMode::FullHd60),
    ];

    const fn from_mode(mode: RecordingMode) -> Self {
        Self {
            width: mode.width() as u32,
            height: mode.height() as u32,
            fps: mode.fps(),
            kbps: mode.video_bps() / 1000,
        }
    }

    pub fn name(self) -> String {
        format!("{}p{}", self.height, self.fps)
    }

    pub fn kbps(self) -> u32 {
        self.kbps
    }
}

#[derive(Debug)]
pub struct Trial {
    pub device: Option<String>,
    pub frames: u32,
    pub bytes: usize,
    pub idrs: u32,
    /// Largest consecutive group starting at an IDR, including the last group.
    pub max_gop: u32,
    /// Unavailable unless every input and output can be paired.
    pub latency: Option<Latency>,
    pub first: Duration,
    pub elapsed: Duration,
}

// A device may apply a fixed offset to all timestamps. Require the original
// cadence after removing that offset, allowing one ns of integer rounding.
fn check_time(base: u64, index: u32, fps: u32, pts: u64, dts: Option<u64>) -> io::Result<()> {
    let expected = u64::from(index) * 1_000_000_000 / u64::from(fps);
    if pts
        .checked_sub(base)
        .is_none_or(|delta| delta.abs_diff(expected) > 1)
        || dts.is_some_and(|d| pts.abs_diff(d) > 1)
    {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            format!("mistimed or reordered H.264 frame {index}"),
        ));
    }
    Ok(())
}

fn device(codec: &gst::Element) -> Option<String> {
    if codec.has_property("device-path") {
        codec
            .property_value("device-path")
            .get::<String>()
            .ok()
            .filter(|s| !s.is_empty())
    } else if codec.has_property("cuda-device-id") {
        codec
            .property_value("cuda-device-id")
            .get::<u32>()
            .ok()
            .map(|id| format!("CUDA {id}"))
    } else {
        None
    }
}

pub const MAX_SECONDS: u32 = 60;
const SECOND_LIMIT: usize = 16 * 1024 * 1024;
const TOTAL_LIMIT: usize = 128 * 1024 * 1024;

#[derive(Clone, Copy)]
struct TrialPlan {
    profile: Profile,
    seconds: u32,
}

impl TrialPlan {
    fn new(profile: Profile, seconds: u32) -> io::Result<Self> {
        if !(1..=MAX_SECONDS).contains(&seconds) {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "expected 1 to 60 seconds",
            ));
        }
        Ok(Self { profile, seconds })
    }

    fn frames(self) -> u32 {
        self.profile.fps * self.seconds
    }

    fn remaining(self, elapsed: Duration) -> io::Result<gst::ClockTime> {
        let budget = Duration::from_secs(u64::from(self.seconds) + 4);
        let left = budget.saturating_sub(elapsed);
        if left.is_zero() {
            return Err(io::Error::new(
                io::ErrorKind::TimedOut,
                "encoder trial deadline exceeded",
            ));
        }
        Ok(TIMEOUT.min(gst::ClockTime::from_nseconds(left.as_nanos() as u64)))
    }
}

#[derive(Default)]
struct Groups {
    count: u32,
    current: u32,
    longest: u32,
}

impl Groups {
    fn picture(&mut self, idr: bool, fps: u32) -> io::Result<()> {
        if idr {
            self.current = 0;
            self.count += 1;
        }
        self.current += 1;
        if self.count == 0 || self.current > fps {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "expected H.264 IDR at least once per second",
            ));
        }
        self.longest = self.longest.max(self.current);
        Ok(())
    }
}

fn trial(plan: TrialPlan, codec: &str, sample: Option<&Path>) -> io::Result<Trial> {
    let Profile {
        width, height, fps, ..
    } = plan.profile;
    // Retain the fast inventory. Pace sustained trials without forcing
    // synchronous input/output on encoders that buffer frames internally.
    let live = plan.seconds > 1;
    let frames = plan.frames();
    let pipeline = gst::parse::launch(&format!(
        "videotestsrc pattern=ball is-live={live} num-buffers={frames} !
         video/x-raw,format=NV12,width={width},height={height},framerate={fps}/1,colorimetry=bt709 !
         {codec} ! video/x-h264,stream-format=byte-stream,alignment=au,width={width},height={height},framerate={fps}/1 !
         appsink name=output sync=false max-buffers=2"
    ))
    .map_err(io::Error::other)?
    .downcast::<gst::Pipeline>()
    .map_err(|_| io::Error::other("invalid trial pipeline"))?;
    with_sample(sample, |file| {
        let result = measure(&pipeline, plan, file);
        let stopped = pipeline.set_state(gst::State::Null);
        let report = result?;
        stopped.map_err(io::Error::other)?;
        Ok(report)
    })
}

// Keep the output private until validation and pipeline shutdown both succeed.
// A competing writer may create the destination at any point during a trial.
fn with_sample<T>(
    path: Option<&Path>,
    run: impl FnOnce(Option<&mut File>) -> io::Result<T>,
) -> io::Result<T> {
    let Some(path) = path else {
        return run(None);
    };
    match path.symlink_metadata() {
        Ok(_) => return Err(io::ErrorKind::AlreadyExists.into()),
        Err(e) if e.kind() == io::ErrorKind::NotFound => {}
        Err(e) => return Err(e),
    }
    let parent = path.parent().ok_or(io::ErrorKind::InvalidInput)?;
    let mut file = tempfile::NamedTempFile::new_in(parent)?;
    let result = run(Some(file.as_file_mut()))?;
    file.as_file().sync_all()?;
    file.persist_noclobber(path).map_err(|e| e.error)?;
    Ok(result)
}

fn measure(
    pipeline: &gst::Pipeline,
    plan: TrialPlan,
    mut annex_b: Option<&mut File>,
) -> io::Result<Trial> {
    let bus = pipeline
        .bus()
        .ok_or_else(|| io::Error::other("missing trial bus"))?;
    let codec = pipeline
        .by_name("codec")
        .ok_or_else(|| io::Error::other("missing encoder"))?;
    let output = pipeline
        .by_name("output")
        .and_then(|e| e.downcast::<AppSink>().ok())
        .ok_or_else(|| io::Error::other("missing trial sink"))?;
    let failure = |fallback: &str| {
        if let Some(message) = bus.pop_filtered(&[gst::MessageType::Error])
            && let gst::MessageView::Error(e) = message.view()
        {
            return io::Error::other(e.error());
        }
        io::Error::other(fallback.to_string())
    };
    let probe = latency::Probe::install(&codec, plan.frames());
    let mut stream = AvcStream::default();
    let mut base = None;
    let mut first = Duration::ZERO;
    let fps = plan.profile.fps;
    let mut groups = Groups::default();
    let mut bytes = 0;
    let mut second_bytes = 0;
    let start = Instant::now();
    pipeline
        .set_state(gst::State::Playing)
        .map_err(|_| failure("encoder failed to start"))?;
    for index in 0..plan.frames() {
        let sample = output
            .try_pull_sample(plan.remaining(start.elapsed())?)
            .ok_or_else(|| failure("missing H.264 frame or two-second timeout"))?;
        if index == 0 {
            first = start.elapsed();
        }
        let buffer = sample
            .buffer()
            .ok_or_else(|| failure("missing H.264 buffer"))?;
        let pts = buffer
            .pts()
            .ok_or_else(|| failure("missing PTS"))?
            .nseconds();
        check_time(
            *base.get_or_insert(pts),
            index,
            fps,
            pts,
            buffer.dts().map(|d| d.nseconds()),
        )?;
        if index % fps == 0 {
            second_bytes = 0;
        }
        if buffer.size() > SECOND_LIMIT - second_bytes || buffer.size() > TOTAL_LIMIT - bytes {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "H.264 trial exceeded 16 MiB per second or 128 MiB total",
            ));
        }
        let data = buffer.map_readable().map_err(io::Error::other)?;
        let unit = stream
            .inspect(&data)?
            .ok_or_else(|| failure("missing H.264 picture"))?;
        if index == 0 && (!unit.idr || stream.parameters().is_none()) {
            return Err(failure("missing initial IDR or H.264 configuration"));
        }
        groups.picture(unit.idr, fps)?;
        bytes += data.len();
        second_bytes += data.len();
        if let Some(payload) = &mut annex_b {
            payload.write_all(&data)?;
        }
    }
    if output
        .try_pull_sample(plan.remaining(start.elapsed())?)
        .is_some()
        || !output.is_eos()
    {
        return Err(failure("extra H.264 frame or drain timeout"));
    }
    let message = bus
        .timed_pop_filtered(
            plan.remaining(start.elapsed())?,
            &[gst::MessageType::Eos, gst::MessageType::Error],
        )
        .ok_or_else(|| failure("missing end-of-stream confirmation"))?;
    if let gst::MessageView::Error(e) = message.view() {
        return Err(io::Error::other(e.error()));
    }
    let elapsed = start.elapsed();
    plan.remaining(elapsed)?;
    Ok(Trial {
        elapsed,
        device: device(&codec),
        latency: probe.and_then(|probe| probe.finish(fps)),
        frames: plan.frames(),
        idrs: groups.count,
        max_gop: groups.longest,
        bytes,
        first,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn failed_trials_and_competing_writers_leave_no_partial_sample() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("sample.h264");
        let result = with_sample(Some(&path), |file| {
            file.unwrap().write_all(b"partial")?;
            assert!(!path.exists());
            Err::<(), _>(io::Error::other("drain failed"))
        });
        assert!(result.is_err());
        assert_eq!(dir.path().read_dir().unwrap().count(), 0);
        let result = with_sample(Some(&path), |file| {
            file.unwrap().write_all(b"complete")?;
            std::fs::write(&path, b"concurrent")
        });
        assert_eq!(result.unwrap_err().kind(), io::ErrorKind::AlreadyExists);
        assert_eq!(std::fs::read(path).unwrap(), b"concurrent");
        assert_eq!(dir.path().read_dir().unwrap().count(), 1);
    }

    #[test]
    fn dangling_symlink_and_missing_parent_fail_before_encoding() {
        let dir = tempfile::tempdir().unwrap();
        let link = dir.path().join("link");
        let missing = dir.path().join("missing/sample.h264");
        std::os::unix::fs::symlink(&missing, &link).unwrap();
        for (path, expected) in [
            (link, io::ErrorKind::AlreadyExists),
            (missing, io::ErrorKind::NotFound),
        ] {
            let err =
                with_sample::<()>(Some(&path), |_| panic!("unexpected encoding")).unwrap_err();
            assert_eq!(err.kind(), expected);
        }
        with_sample(None, |file| {
            assert!(file.is_none());
            Ok(())
        })
        .unwrap();
    }

    #[test]
    fn allow_constant_offset_but_reject_missing_or_reordered_frames() {
        let base = 3_600_000_000_000;
        check_time(base, 1, 60, base + 16_666_667, None).unwrap();
        assert!(check_time(base, 1, 60, base + 33_333_333, None).is_err());
        assert!(check_time(base, 0, 30, base - 1, None).is_err());
        assert!(check_time(base, 0, 30, base, Some(base + 2)).is_err());
    }

    #[test]
    fn bound_duration_and_deadline_before_opening_an_encoder() {
        let profile = Profile::ALL[3];
        for seconds in [0, 61, u32::MAX] {
            assert_eq!(
                Backend::Va
                    .probe_for(profile, seconds, None)
                    .unwrap_err()
                    .kind(),
                io::ErrorKind::InvalidInput
            );
        }
        let plan = TrialPlan::new(profile, 60).unwrap();
        assert_eq!(plan.frames(), 3600);
        assert_eq!(plan.remaining(Duration::ZERO).unwrap(), TIMEOUT);
        assert_eq!(
            plan.remaining(Duration::from_secs(63)).unwrap(),
            gst::ClockTime::SECOND
        );
        assert_eq!(
            plan.remaining(Duration::from_secs(64)).unwrap_err().kind(),
            io::ErrorKind::TimedOut
        );
    }

    #[test]
    fn require_an_initial_idr_and_bound_each_group_including_the_tail() {
        assert!(Groups::default().picture(false, 30).is_err());
        let mut groups = Groups::default();
        for index in 0..65 {
            groups.picture(matches!(index, 0 | 30 | 35), 30).unwrap();
        }
        assert_eq!((groups.count, groups.longest), (3, 30));
        assert!(groups.picture(false, 30).is_err());
    }

    #[test]
    fn fixed_profiles_use_kilobits_and_disable_b_frames() {
        for backend in Backend::ALL {
            for profile in Profile::ALL {
                let settings = backend.settings(profile);
                assert!(settings.starts_with(backend.factory()));
                assert!(settings.contains(&format!("bitrate={} ", profile.kbps)));
                assert!(settings.contains("frames=0"));
                assert!(settings.ends_with(&format!("={}", profile.fps)));
            }
        }
    }

    #[test]
    #[ignore = "requires GStreamer videotestsrc, OpenH264 and ffprobe"]
    fn validate_the_trial_with_a_software_control() {
        gst::init().unwrap();
        let dir = tempfile::tempdir().unwrap();
        let sustained = if std::env::var("RUSTSTUDIO_TEST_ENCODER_60S").as_deref() == Ok("1") {
            MAX_SECONDS
        } else {
            2
        };
        for (profile, seconds) in Profile::ALL
            .into_iter()
            .map(|p| (p, 1))
            .chain([(Profile::ALL[0], sustained)])
        {
            let plan = TrialPlan::new(profile, seconds).unwrap();
            let codec = format!("videoconvert ! video/x-raw,format=I420 !
                openh264enc name=codec rate-control=bitrate enable-frame-skip=false bitrate={} gop-size={}",
                profile.kbps * 1000, profile.fps);
            let path = dir
                .path()
                .join(format!("{}-{seconds}.h264", profile.name()));
            let result = trial(plan, &codec, Some(&path)).unwrap();
            assert_eq!(path.metadata().unwrap().len(), result.bytes as u64);
            let probe = std::process::Command::new("ffprobe")
                .args([
                    "-v",
                    "error",
                    "-count_frames",
                    "-show_entries",
                    "stream=codec_name,width,height,has_b_frames,nb_read_frames:frame=key_frame,pict_type",
                    "-of",
                    "json",
                ])
                .arg(&path)
                .output()
                .unwrap();
            assert!(
                probe.status.success() && probe.stderr.is_empty(),
                "{probe:?}"
            );
            let metadata: serde_json::Value = serde_json::from_slice(&probe.stdout).unwrap();
            let stream = &metadata["streams"][0];
            assert_eq!(stream["codec_name"], "h264");
            assert_eq!(stream["width"], profile.width);
            assert_eq!(stream["height"], profile.height);
            assert_eq!(stream["has_b_frames"], 0);
            assert_eq!(stream["nb_read_frames"], plan.frames().to_string());
            let pictures = metadata["frames"].as_array().unwrap();
            assert_eq!(pictures.len(), plan.frames() as usize);
            for (index, picture) in pictures.iter().enumerate() {
                let key = index % profile.fps as usize == 0;
                assert_eq!(picture["key_frame"], u8::from(key), "frame {index}");
                assert_eq!(
                    picture["pict_type"],
                    if key { "I" } else { "P" },
                    "frame {index}"
                );
            }
            assert_eq!(result.frames, plan.frames());
            assert_eq!(result.idrs, seconds);
            assert_eq!(result.max_gop, profile.fps);
            if seconds > 1 {
                let expected = Duration::from_secs(u64::from(seconds));
                assert!(result.elapsed >= expected - Duration::from_millis(100));
                println!(
                    "OpenH264 {} {seconds} s, ffprobe verified {} frames, {result:?}",
                    profile.name(),
                    pictures.len()
                );
            }
            assert!(result.bytes > 0 && result.elapsed >= result.first);
            assert!(result.device.is_none());
            let latency = result.latency.unwrap();
            assert!(latency.p50 <= latency.p95 && latency.p95 <= latency.max);
            assert!(latency.max <= result.elapsed);
            assert!(latency.max_index < result.frames);
            assert!(latency.over_period <= result.frames);
            assert_eq!(
                latency.over_period > 0,
                latency.max.as_nanos() * u128::from(profile.fps) > 1_000_000_000
            );
        }
        let plan = TrialPlan::new(Profile::ALL[0], 1).unwrap();
        let path = dir.path().join("existing.h264");
        assert!(trial(plan, "identity name=codec", Some(&path)).is_err());
        assert!(!path.exists());
        std::fs::write(&path, b"existing").unwrap();
        let codec = "videoconvert ! video/x-raw,format=I420 ! openh264enc name=codec enable-frame-skip=false";
        let error = trial(plan, codec, Some(&path)).unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::AlreadyExists);
        assert_eq!(std::fs::read(path).unwrap(), b"existing");
    }
}

#[test]
fn only_tagged_hardware_video_failures_identify_a_recording_backend() {
    #[derive(Debug)]
    struct Published(io::Error);
    impl std::fmt::Display for Published {
        fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
            write!(f, "Published prefix. {}", self.0)
        }
    }
    impl std::error::Error for Published {
        fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
            Some(&self.0)
        }
    }
    for backend in Backend::ALL {
        let detail = format!(
            "{} is not registered by {}",
            backend.factory(),
            backend.plugin()
        );
        let cause = || io::Error::new(io::ErrorKind::NotFound, detail.clone());
        assert_eq!(Backend::from_recording_error(&cause()), None);
        for factory in ["voaacenc", "openh264enc", ""] {
            assert_eq!(
                Backend::from_recording_error(&video_failure(factory, cause())),
                None
            );
        }
        let tagged = video_failure(backend.factory(), cause());
        assert_eq!(tagged.kind(), io::ErrorKind::NotFound);
        assert_eq!(tagged.to_string(), detail);
        assert_eq!(Backend::from_recording_error(&tagged), Some(backend));
        let wrapped = io::Error::other(Published(tagged));
        assert_eq!(Backend::from_recording_error(&wrapped), Some(backend));
    }
}

#[test]
fn hardware_trials_use_recording_modes_and_the_48khz_clock() {
    for ((profile, mode), kbps) in Profile::ALL
        .into_iter()
        .zip(RecordingMode::ALL)
        .zip([4000, 6000, 8000, 12000])
    {
        assert_eq!(profile.name(), mode.name());
        assert_eq!(profile.kbps(), kbps);
        assert_eq!(profile.fps * mode.ticks_per_frame(), 48000);
        assert_eq!(
            mode.nv12_bytes(),
            (profile.width * profile.height * 3 / 2) as usize
        );
    }
}
