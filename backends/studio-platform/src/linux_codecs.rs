//! Explicit Linux encoding prototype. Only named system encoders are allowed.
//! One input per track at a time keeps the encoder and application queues bounded.
pub mod hardware;
mod priority;
pub use priority::{EncoderNice, PriorityTrial};
mod timing;
use crate::Yuv420Layout;
use gst::prelude::*;
use gstreamer as gst;
use gstreamer_app::{AppSink, AppSrc};
use std::{
    io,
    path::Path,
    time::{Duration, Instant},
};
use studio_media::{
    SAMPLE_RATE, Stereo,
    codec::{RecordingMode, RecordingProfile},
};
pub use timing::VideoTime;

pub const WIDTH: usize = RecordingProfile::Hd30.width();
pub const HEIGHT: usize = RecordingProfile::Hd30.height();
pub const AAC_FRAMES: usize = 1024;
/// Measured by decoding VisualOn AAC-LC at 48 kHz. Recheck with the
/// synthetic diagnostic on every supported runtime.
pub const AAC_DELAY: usize = 1600;
const TIMEOUT: gst::ClockTime = gst::ClockTime::from_seconds(2);

/// The system encoder's speed/quality setting. Leave it unchanged in
/// recordings. Explicit settings allow controlled video-only comparisons.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum Complexity {
    #[default]
    PluginDefault,
    Low,
    Medium,
    High,
}

/// Content hint for isolated video comparisons. Regular recording preserves
/// the plugin default until native quality and timing have been verified.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum VideoUsage {
    #[default]
    PluginDefault,
    Camera,
    Screen,
}

/// Match one requested worker to each slice. The default leaves both unset.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum VideoSlices {
    #[default]
    PluginDefault,
    Two,
    Four,
}

impl VideoSlices {
    pub fn count(self) -> Option<u32> {
        match self {
            Self::PluginDefault => None,
            Self::Two => Some(2),
            Self::Four => Some(4),
        }
    }
}

fn video_pipeline(
    profile: RecordingMode,
    complexity: Complexity,
    usage: VideoUsage,
    slices: VideoSlices,
    layout: Yuv420Layout,
) -> String {
    let (format, convert) = match layout {
        Yuv420Layout::Nv12 => ("NV12", "videoconvert ! video/x-raw,format=I420 !"),
        Yuv420Layout::I420 => ("I420", ""),
    };
    let parallel = slices.count().map_or_else(String::new, |n| {
        format!(" multi-thread={n} slice-mode=n-slices num-slices={n}")
    });
    let content = match usage {
        VideoUsage::PluginDefault => "",
        VideoUsage::Camera => " usage-type=camera",
        VideoUsage::Screen => " usage-type=screen",
    };
    let setting = match complexity {
        Complexity::PluginDefault => "",
        Complexity::Low => " complexity=low",
        Complexity::Medium => " complexity=medium",
        Complexity::High => " complexity=high",
    };
    let width = profile.width();
    let height = profile.height();
    let bitrate = profile.video_bps();
    let fps = profile.fps();
    format!("appsrc name=input format=time !
    video/x-raw,format={format},width={width},height={height},framerate={fps}/1,colorimetry=bt709 !
    {convert}
    openh264enc name=avc{setting}{content}{parallel} rate-control=bitrate bitrate={bitrate} gop-size={fps} enable-frame-skip=false !
    video/x-h264,stream-format=byte-stream,alignment=au !
    appsink name=output sync=false max-buffers=2")
}

const AUDIO: &str = "appsrc name=input format=time !
    audio/x-raw,format=S16LE,layout=interleaved,rate=48000,channels=2,channel-mask=(bitmask)0x3 !
    voaacenc name=aac bitrate=128000 !
    audio/mpeg,mpegversion=4,stream-format=raw,base-profile=lc !
    appsink name=output sync=false max-buffers=2";

pub fn available_space(directory: &Path) -> io::Result<u64> {
    let stats = rustix::fs::statvfs(directory)?;
    Ok(stats.f_bavail.saturating_mul(stats.f_frsize))
}

struct Encoder {
    pipeline: gst::Pipeline,
    input: AppSrc,
    output: AppSink,
    ticks: u64,
    pending: Option<Instant>,
    name: &'static str,
}

impl Drop for Encoder {
    fn drop(&mut self) {
        let _ = self.pipeline.set_state(gst::State::Null);
    }
}

fn timestamp(ticks: u64) -> gst::ClockTime {
    gst::ClockTime::from_nseconds(
        (u128::from(ticks) * 1_000_000_000 / u128::from(SAMPLE_RATE)) as u64,
    )
}

fn remaining(elapsed: Duration) -> gst::ClockTime {
    gst::ClockTime::from_nseconds(
        u128::from(TIMEOUT.nseconds()).saturating_sub(elapsed.as_nanos()) as u64,
    )
}

impl Encoder {
    fn open(name: &'static str, description: &str) -> io::Result<Self> {
        let pipeline = gst::parse::launch(description)
            .map_err(|e| io::Error::other(format!("GStreamer {name}: {e}")))?
            .downcast::<gst::Pipeline>()
            .map_err(|_| io::Error::other("invalid GStreamer pipeline"))?;
        let input = pipeline
            .by_name("input")
            .and_then(|e| e.downcast::<AppSrc>().ok())
            .ok_or_else(|| io::Error::other("missing GStreamer appsrc"))?;
        let output = pipeline
            .by_name("output")
            .and_then(|e| e.downcast::<AppSink>().ok())
            .ok_or_else(|| io::Error::other("missing GStreamer appsink"))?;
        let encoder = Self {
            pipeline,
            input,
            output,
            ticks: 0,
            pending: None,
            name,
        };
        encoder
            .pipeline
            .set_state(gst::State::Playing)
            .map_err(io::Error::other)?;
        Ok(encoder)
    }

    fn plugin_version(&self, element: &str) -> String {
        self.pipeline
            .by_name(element)
            .and_then(|e| e.factory())
            .and_then(|factory| factory.plugin())
            .map(|plugin| plugin.version().to_string())
            .unwrap_or_else(|| "unknown".to_owned())
    }

    fn failure(&self, reason: &str) -> io::Error {
        if let Some(message) = self
            .pipeline
            .bus()
            .and_then(|b| b.pop_filtered(&[gst::MessageType::Error]))
            && let gst::MessageView::Error(e) = message.view()
        {
            return io::Error::other(format!("{}: {}", self.name, e.error()));
        }
        io::Error::other(format!("{}: {reason}", self.name))
    }

    fn encode(
        &mut self,
        data: impl AsRef<[u8]> + Send + 'static,
        step: u64,
    ) -> io::Result<Vec<u8>> {
        self.send(data, step)?;
        self.receive(step)
    }

    fn receive(&mut self, step: u64) -> io::Result<Vec<u8>> {
        let pts = timestamp(self.ticks);
        let sample = self.pull()?;
        let output = sample
            .buffer()
            .ok_or_else(|| self.failure("missing encoded buffer"))?;
        // The audio encoder derives timestamps from sample counts. Allow
        // nanosecond rounding, but never accept reordering or a skipped frame.
        if output
            .pts()
            .is_none_or(|t| t.nseconds().abs_diff(pts.nseconds()) > 1)
            || output
                .dts()
                .is_some_and(|d| d.nseconds().abs_diff(pts.nseconds()) > 1)
            || output.size() == 0
        {
            return Err(self.failure("empty or mistimed access unit"));
        }
        let map = output.map_readable().map_err(io::Error::other)?;
        self.ticks += step;
        Ok(map.as_slice().to_vec())
    }

    // Keep one input in flight. The caller validates timestamps and advances
    // the media clock only after accepting a complete access unit.
    fn send(&mut self, data: impl AsRef<[u8]> + Send + 'static, step: u64) -> io::Result<()> {
        if self.pending.is_some() {
            return Err(self.failure("previous input still outstanding"));
        }
        let pts = timestamp(self.ticks);
        let next = self.ticks + step;
        let mut input = gst::Buffer::from_slice(data);
        let buffer = input.get_mut().unwrap();
        buffer.set_pts(pts);
        buffer.set_duration(timestamp(next) - pts);
        self.input
            .push_buffer(input)
            .map_err(|_| self.failure("input rejected"))?;
        self.pending = Some(Instant::now());
        Ok(())
    }

    fn pull(&mut self) -> io::Result<gst::Sample> {
        let sent = self
            .pending
            .ok_or_else(|| self.failure("no pending input"))?;
        // When the other track took time, do not start a second full wait.
        // A zero timeout still accepts an already queued output.
        let sample = self
            .output
            .try_pull_sample(remaining(sent.elapsed()))
            .ok_or_else(|| self.failure("no access unit within two seconds"))?;
        self.pending = None;
        Ok(sample)
    }

    fn finish(self) -> io::Result<()> {
        if self.pending.is_some() {
            return Err(self.failure("cannot finish with outstanding input"));
        }
        self.input
            .end_of_stream()
            .map_err(|_| self.failure("failed to drain"))?;
        if self.output.try_pull_sample(TIMEOUT).is_some() || !self.output.is_eos() {
            return Err(self.failure("unexpected delayed output or drain timeout"));
        }
        let message = self
            .pipeline
            .bus()
            .and_then(|bus| {
                bus.timed_pop_filtered(TIMEOUT, &[gst::MessageType::Eos, gst::MessageType::Error])
            })
            .ok_or_else(|| self.failure("missing end-of-stream confirmation"))?;
        match message.view() {
            gst::MessageView::Eos(..) => Ok(()),
            gst::MessageView::Error(e) => {
                Err(io::Error::other(format!("{}: {}", self.name, e.error())))
            }
            _ => unreachable!(),
        }
    }
}

/// The video side of a software recording, also usable without audio devices or AAC.
pub struct SoftwareVideo {
    layout: Yuv420Layout,
    profile: RecordingMode,
    video: Encoder,
    probe: Option<timing::Probe>,
    latest: Option<VideoTime>,
}

impl SoftwareVideo {
    pub fn open(profile: impl Into<RecordingMode>, complexity: Complexity) -> io::Result<Self> {
        Self::open_with_usage(profile, complexity, VideoUsage::PluginDefault)
    }

    pub fn open_with_usage(
        profile: impl Into<RecordingMode>,
        complexity: Complexity,
        usage: VideoUsage,
    ) -> io::Result<Self> {
        Self::open_configured(
            profile.into(),
            complexity,
            usage,
            VideoSlices::PluginDefault,
            Yuv420Layout::Nv12,
            false,
        )
    }

    pub fn open_with_slices(profile: RecordingMode, slices: VideoSlices) -> io::Result<Self> {
        Self::open_configured(
            profile,
            Complexity::PluginDefault,
            VideoUsage::PluginDefault,
            slices,
            Yuv420Layout::Nv12,
            false,
        )
    }

    pub fn open_with_layout(profile: RecordingMode, layout: Yuv420Layout) -> io::Result<Self> {
        Self::open_configured(
            profile,
            Complexity::PluginDefault,
            VideoUsage::PluginDefault,
            VideoSlices::PluginDefault,
            layout,
            false,
        )
    }

    fn open_configured(
        profile: RecordingMode,
        complexity: Complexity,
        usage: VideoUsage,
        slices: VideoSlices,
        layout: Yuv420Layout,
        scheduler: bool,
    ) -> io::Result<Self> {
        gst::init().map_err(io::Error::other)?;
        let video = Encoder::open(
            "openh264enc",
            &video_pipeline(profile, complexity, usage, slices, layout),
        )?;
        if let Some(count) = slices.count() {
            let encoder = video
                .pipeline
                .by_name("avc")
                .ok_or_else(|| io::Error::other("missing OpenH264 element"))?;
            for name in ["multi-thread", "num-slices"] {
                if encoder.find_property(name).is_none()
                    || encoder.property_value(name).get::<u32>().ok() != Some(count)
                {
                    return Err(io::Error::other(format!("unexpected OpenH264 {name}")));
                }
            }
        }
        Ok(Self {
            profile,
            layout,
            probe: timing::Probe::install(&video.pipeline, scheduler),
            latest: None,
            video,
        })
    }

    /// Read the effective GStreamer property instead of inferring it from the request.
    pub fn usage(&self) -> Option<VideoUsage> {
        let encoder = self.video.pipeline.by_name("avc")?;
        encoder.find_property("usage-type")?;
        let value = encoder.property_value("usage-type");
        match gst::glib::EnumValue::from_value(&value)?.1.nick() {
            "camera" => Some(VideoUsage::Camera),
            "screen" => Some(VideoUsage::Screen),
            _ => None,
        }
    }

    /// One complete limited-range Rec.709 frame to one Annex B access unit.
    pub fn video(&mut self, nv12: impl AsRef<[u8]> + Send + 'static) -> io::Result<Vec<u8>> {
        self.video_with_layout(Yuv420Layout::Nv12, nv12)
    }

    pub fn video_with_layout(
        &mut self,
        layout: Yuv420Layout,
        pixels: impl AsRef<[u8]> + Send + 'static,
    ) -> io::Result<Vec<u8>> {
        self.latest = None;
        if layout != self.layout || pixels.as_ref().len() != self.profile.nv12_bytes() {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "picture does not match the selected encoder layout or size",
            ));
        }
        let pts = timestamp(self.video.ticks);
        let data = self
            .video
            .encode(pixels, u64::from(self.profile.ticks_per_frame()))?;
        self.latest = self.probe.as_ref().and_then(|probe| probe.take(pts));
        Ok(data)
    }

    /// The last OpenH264 pad interval, if both probes ran on the same thread.
    pub fn video_time(&self) -> Option<VideoTime> {
        self.latest
    }

    pub fn finish(self) -> io::Result<()> {
        self.video.finish()
    }
}

/// A single 48 kHz stereo VisualOn session, independent of video hardware.
pub struct AacEncoder {
    encoder: Encoder,
}

impl AacEncoder {
    pub fn open() -> io::Result<Self> {
        gst::init().map_err(io::Error::other)?;
        Ok(Self {
            encoder: Encoder::open("voaacenc", AUDIO)?,
        })
    }

    /// One raw access unit per complete PCM block. The caller flushes
    /// AAC_DELAY silent frames before padding and draining the last block.
    pub fn encode(&mut self, samples: &[Stereo; AAC_FRAMES]) -> io::Result<Vec<u8>> {
        self.send(samples)?;
        self.receive()
    }

    fn send(&mut self, samples: &[Stereo; AAC_FRAMES]) -> io::Result<()> {
        self.encoder.send(Self::pcm(samples)?, AAC_FRAMES as u64)
    }

    fn receive(&mut self) -> io::Result<Vec<u8>> {
        self.encoder.receive(AAC_FRAMES as u64)
    }

    fn pcm(samples: &[Stereo; AAC_FRAMES]) -> io::Result<Vec<u8>> {
        let mut pcm = Vec::with_capacity(AAC_FRAMES * 4);
        for &value in samples.as_flattened() {
            if !value.is_finite() {
                return Err(io::Error::new(io::ErrorKind::InvalidInput, "invalid PCM"));
            }
            pcm.extend_from_slice(&((value * 32768.0).round() as i16).to_le_bytes());
        }
        Ok(pcm)
    }

    pub fn finish(self) -> io::Result<()> {
        self.encoder.finish()
    }
}

enum VideoEncoder {
    OpenH264(SoftwareVideo),
    Hardware(hardware::Video),
}

/// One timestamp-checked output per track. The video call can overlap AAC.
#[derive(Debug)]
pub struct EncodedPair {
    pub video: Vec<u8>,
    pub audio: Vec<u8>,
    pub video_elapsed: Duration,
}

/// One explicitly selected H.264 session and one VisualOn AAC session.
pub struct RecordingCodecs {
    video: VideoEncoder,
    audio: Encoder,
    slices: Option<SliceCheck>,
}

struct SliceCheck {
    expected: u32,
    stream: studio_media::avc::AvcStream,
}

impl SliceCheck {
    fn check(&mut self, encoded: &[u8]) -> io::Result<()> {
        let actual = self
            .stream
            .inspect(encoded)?
            .map_or(0, |picture| picture.slices);
        if actual != self.expected as usize {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                format!(
                    "OpenH264 produced {actual} slices, expected {}",
                    self.expected
                ),
            ));
        }
        Ok(())
    }
}

/// Retain the software constructors for existing callers.
pub type SoftwareCodecs = RecordingCodecs;

impl RecordingCodecs {
    pub fn open() -> io::Result<Self> {
        Self::open_for(RecordingProfile::default())
    }

    pub fn open_for(profile: impl Into<RecordingMode>) -> io::Result<Self> {
        Self::open_with_layout(profile.into(), Yuv420Layout::Nv12)
    }

    pub fn open_with_layout(profile: RecordingMode, layout: Yuv420Layout) -> io::Result<Self> {
        Ok(Self {
            video: VideoEncoder::OpenH264(SoftwareVideo::open_with_layout(profile, layout)?),
            audio: Encoder::open("voaacenc", AUDIO)?,
            slices: None,
        })
    }

    /// Opt-in OpenH264 diagnostic for offline trials and traced recordings.
    /// Read scheduling counters on the streaming thread with default slicing.
    pub fn scheduler_trial(profile: RecordingMode) -> io::Result<Self> {
        Self::open_planar(profile, VideoSlices::PluginDefault, true)
    }

    /// Open software recording with native I420. For an explicit parallel
    /// request verify the encoded pictures as well as the plugin properties.
    /// Scheduler counters cover only the streaming thread, never its helpers.
    pub fn open_planar(
        profile: RecordingMode,
        slices: VideoSlices,
        scheduler: bool,
    ) -> io::Result<Self> {
        let video = SoftwareVideo::open_configured(
            profile,
            Complexity::PluginDefault,
            VideoUsage::PluginDefault,
            slices,
            Yuv420Layout::I420,
            scheduler,
        )?;
        Ok(Self {
            video: VideoEncoder::OpenH264(video),
            audio: Encoder::open("voaacenc", AUDIO)?,
            slices: slices.count().map(|expected| SliceCheck {
                expected,
                stream: Default::default(),
            }),
        })
    }

    /// Require one named backend. Failure never selects a software substitute.
    pub fn require_hardware(
        profile: impl Into<RecordingMode>,
        backend: hardware::Backend,
    ) -> io::Result<Self> {
        Ok(Self {
            video: VideoEncoder::Hardware(
                hardware::Video::open(profile.into(), backend)
                    .map_err(|e| hardware::video_failure(backend.factory(), e))?,
            ),
            audio: Encoder::open("voaacenc", AUDIO)?,
            slices: None,
        })
    }

    /// Inspect the active elements. The core and the loaded plugins can be
    /// different versions, and neither identifies the underlying codec library.
    pub fn runtime_description(&self) -> String {
        let (major, minor, patch, _) = gst::version();
        let video = match &self.video {
            VideoEncoder::OpenH264(v) => format!("openh264enc {}", v.video.plugin_version("avc")),
            VideoEncoder::Hardware(v) => format!(
                "{} {}, device {}",
                v.factory(),
                v.version(),
                v.device().as_deref().unwrap_or("unreported")
            ),
        };
        format!(
            "GStreamer {major}.{minor}.{patch}, {video}, voaacenc {}",
            self.audio.plugin_version("aac")
        )
    }

    /// Start the first complete AAC block before encoding its video interval.
    /// Both appsrc pipelines already own streaming threads. Preserve the
    /// independent track clocks and return neither payload on a failure.
    pub fn pair(
        &mut self,
        nv12: impl AsRef<[u8]> + Send + 'static,
        samples: &[Stereo; AAC_FRAMES],
    ) -> io::Result<EncodedPair> {
        self.pair_with_layout(Yuv420Layout::Nv12, nv12, samples)
    }

    /// Validate the selected video layout before advancing either track.
    /// Software encoders can accept planar input, hardware requires NV12.
    pub fn pair_with_layout(
        &mut self,
        layout: Yuv420Layout,
        pixels: impl AsRef<[u8]> + Send + 'static,
        samples: &[Stereo; AAC_FRAMES],
    ) -> io::Result<EncodedPair> {
        let profile = match &mut self.video {
            VideoEncoder::OpenH264(v) => {
                v.latest = None;
                v.profile
            }
            VideoEncoder::Hardware(v) => v.profile(),
        };
        if self.layout() != layout || pixels.as_ref().len() != profile.nv12_bytes() {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "picture does not match the selected encoder layout or size",
            ));
        }
        let pcm = Self::pcm(samples)?;
        self.audio.send(pcm, AAC_FRAMES as u64)?;
        let start = Instant::now();
        let video = self.video_with_layout(layout, pixels)?;
        let video_elapsed = start.elapsed();
        let audio = self.audio.receive(AAC_FRAMES as u64)?;
        Ok(EncodedPair {
            video,
            audio,
            video_elapsed,
        })
    }

    pub fn video(&mut self, nv12: impl AsRef<[u8]> + Send + 'static) -> io::Result<Vec<u8>> {
        self.video_with_layout(Yuv420Layout::Nv12, nv12)
    }

    pub fn layout(&self) -> Yuv420Layout {
        match &self.video {
            VideoEncoder::OpenH264(v) => v.layout,
            VideoEncoder::Hardware(_) => Yuv420Layout::Nv12,
        }
    }

    pub fn video_with_layout(
        &mut self,
        layout: Yuv420Layout,
        pixels: impl AsRef<[u8]> + Send + 'static,
    ) -> io::Result<Vec<u8>> {
        match &mut self.video {
            VideoEncoder::OpenH264(v) => {
                let encoded = v.video_with_layout(layout, pixels)?;
                if let Some(check) = &mut self.slices {
                    check.check(&encoded)?;
                }
                Ok(encoded)
            }
            VideoEncoder::Hardware(_) if layout != Yuv420Layout::Nv12 => Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "hardware encoder requires NV12",
            )),
            VideoEncoder::Hardware(v) => v
                .video(pixels)
                .map_err(|e| hardware::video_failure(v.factory(), e)),
        }
    }

    pub fn video_time(&self) -> Option<VideoTime> {
        match &self.video {
            VideoEncoder::OpenH264(v) => v.video_time(),
            VideoEncoder::Hardware(_) => None,
        }
    }

    /// One complete stereo block to one AAC-LC payload without ADTS.
    /// The caller must compensate for AAC_DELAY before muxing.
    pub fn audio(&mut self, samples: &[Stereo; AAC_FRAMES]) -> io::Result<Vec<u8>> {
        self.audio.encode(Self::pcm(samples)?, AAC_FRAMES as u64)
    }

    fn pcm(samples: &[Stereo; AAC_FRAMES]) -> io::Result<Vec<u8>> {
        let mut pcm = Vec::with_capacity(AAC_FRAMES * 4);
        for &value in samples.as_flattened() {
            if !value.is_finite() {
                return Err(io::Error::new(io::ErrorKind::InvalidInput, "invalid PCM"));
            }
            pcm.extend_from_slice(&((value * 32768.0).round() as i16).to_le_bytes());
        }
        Ok(pcm)
    }

    pub fn finish(self) -> io::Result<()> {
        match self.video {
            VideoEncoder::OpenH264(v) => v.finish()?,
            VideoEncoder::Hardware(v) => {
                let factory = v.factory();
                v.finish()
                    .map_err(|e| hardware::video_failure(factory, e))?;
            }
        }
        self.audio.finish()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use studio_media::avc::AvcStream;

    #[test]
    fn waiting_for_video_spends_the_audio_timeout() {
        assert_eq!(remaining(Duration::ZERO), TIMEOUT);
        assert_eq!(
            remaining(Duration::from_millis(5)),
            gst::ClockTime::from_mseconds(1995)
        );
        assert_eq!(remaining(Duration::from_secs(2)), gst::ClockTime::ZERO);
        assert_eq!(remaining(Duration::MAX), gst::ClockTime::ZERO);
    }

    #[test]
    #[ignore = "requires GStreamer OpenH264 and VisualOn AAC system plugins"]
    fn only_one_pending_input_per_track() {
        let mut codecs = RecordingCodecs::open().unwrap();
        assert!(codecs.audio.pull().is_err());
        let send =
            |encoder: &mut Encoder| encoder.send(vec![0u8; AAC_FRAMES * 4], AAC_FRAMES as u64);
        send(&mut codecs.audio).unwrap();
        assert!(send(&mut codecs.audio).is_err());
        assert!(codecs.finish().is_err());
    }

    #[test]
    #[ignore = "requires GStreamer OpenH264 and VisualOn AAC system plugins"]
    fn paired_access_units_match_serial_encoding_and_drain() {
        let silence = [[0.0; 2]; AAC_FRAMES];
        for profile in RecordingMode::ALL {
            let mut serial = RecordingCodecs::open_for(profile).unwrap();
            let mut paired = RecordingCodecs::open_for(profile).unwrap();
            for index in 0..12 {
                let mut picture = vec![128; profile.nv12_bytes()];
                picture[..profile.width() * 8].fill(16 + index);
                let avc = serial.video(picture.clone()).unwrap();
                let aac = serial.audio(&silence).unwrap();
                let pair = paired.pair(picture, &silence).unwrap();
                assert!(pair.video == avc && pair.audio == aac);
                assert!(paired.video_time().unwrap().elapsed <= pair.video_elapsed);
                if index % 2 == 1 {
                    assert_eq!(
                        serial.audio(&silence).unwrap(),
                        paired.audio(&silence).unwrap()
                    );
                }
                assert!(paired.pair(Vec::new(), &silence).is_err());
                assert!(paired.video_time().is_none());
                assert!(
                    paired
                        .pair(
                            vec![128; profile.nv12_bytes()],
                            &[[f32::NAN; 2]; AAC_FRAMES]
                        )
                        .is_err()
                );
                assert_eq!(paired.audio.ticks, serial.audio.ticks);
                assert!(paired.audio.pending.is_none());
            }
            serial.finish().unwrap();
            paired.finish().unwrap();
        }
    }

    #[test]
    #[ignore = "requires GStreamer OpenH264 and VisualOn AAC"]
    fn planar_and_converted_color_frames_are_byte_identical() {
        use Yuv420Layout::{I420, Nv12};
        for profile in RecordingMode::ALL {
            let mut reference = RecordingCodecs::open_for(profile).unwrap();
            let mut planar = RecordingCodecs::open_with_layout(profile, I420).unwrap();
            assert_eq!(reference.layout(), Nv12);
            assert_eq!(planar.layout(), I420);
            let luma = profile.width() * profile.height();
            let len = profile.nv12_bytes();
            assert!(planar.video(vec![0; len]).is_err());
            assert!(planar.pair(vec![0; len], &[[0.0; 2]; AAC_FRAMES]).is_err());
            let silence = [[0.0; 2]; AAC_FRAMES];
            assert!(
                planar
                    .pair_with_layout(I420, vec![0; len - 1], &silence)
                    .is_err()
            );
            assert!(
                reference
                    .pair_with_layout(I420, vec![0; len], &silence)
                    .is_err()
            );
            for codecs in [&planar, &reference] {
                assert!(codecs.audio.pending.is_none());
                assert_eq!(codecs.audio.ticks, 0);
            }
            assert!(planar.video_with_layout(I420, vec![0; len - 1]).is_err());
            assert!(reference.video_with_layout(I420, vec![0; len]).is_err());
            for index in 0..4 {
                let mut nv12 = vec![16; len];
                let mut i420 = vec![16; len];
                let (y, uv) = nv12.split_at_mut(luma);
                y[luma / 4..luma / 2].fill(64 + index * 12);
                i420[..luma].copy_from_slice(y);
                let (u, v) = i420[luma..].split_at_mut(luma / 4);
                for (i, pair) in uv.as_chunks_mut::<2>().0.iter_mut().enumerate() {
                    u[i] = 50 + (i / 131 % 64) as u8;
                    v[i] = 180 + index;
                    *pair = [u[i], v[i]];
                }
                let expected = reference.video(nv12).unwrap();
                let actual = if index % 2 == 0 {
                    planar.video_with_layout(I420, i420).unwrap()
                } else {
                    let pair = planar.pair_with_layout(I420, i420, &silence).unwrap();
                    assert_eq!(reference.audio(&silence).unwrap(), pair.audio);
                    pair.video
                };
                assert!(
                    actual == expected,
                    "layout mismatch at {profile:?} frame {index}"
                );
                assert!(planar.video_time().is_some());
            }
            planar.finish().unwrap();
            reference.finish().unwrap();
        }
    }

    #[test]
    fn explicit_slices_count_only_vcl_and_reject_silent_fallback() {
        let mut check = SliceCheck {
            expected: 2,
            stream: Default::default(),
        };
        let sei = [0, 0, 1, 6, 2];
        let idr = [0, 0, 1, 0x65, 2];
        let delta = [0, 0, 1, 0x41, 3];
        check.check(&[sei, idr, idr].concat()).unwrap();
        check.check(&[delta, delta].concat()).unwrap();
        for data in [
            sei.to_vec(),
            [sei, delta].concat(),
            [idr, delta].concat(),
            [delta; 4].concat(),
        ] {
            assert_eq!(
                check.check(&data).unwrap_err().kind(),
                io::ErrorKind::InvalidData
            );
        }
    }

    #[test]
    #[ignore = "requires GStreamer OpenH264 and VisualOn AAC system plugins"]
    fn planar_recording_checks_slices_across_a_gop() {
        for profile in RecordingMode::ALL {
            for slices in [VideoSlices::Two, VideoSlices::Four] {
                let mut codecs = RecordingCodecs::open_planar(profile, slices, false).unwrap();
                let mut avc = AvcStream::default();
                let pixels = std::sync::Arc::<[u8]>::from(vec![128; profile.nv12_bytes()]);
                for index in 0..=profile.fps() {
                    let encoded = codecs
                        .video_with_layout(Yuv420Layout::I420, pixels.clone())
                        .unwrap();
                    let picture = avc.convert_owned(encoded).unwrap().unwrap();
                    assert_eq!(picture.slices, slices.count().unwrap() as usize);
                    assert_eq!(picture.idr, index % profile.fps() == 0);
                    assert!(codecs.video_time().is_some());
                }
                codecs.audio(&[[0.0; 2]; AAC_FRAMES]).unwrap();
                codecs.finish().unwrap();
            }
        }
    }

    #[test]
    fn parallel_comparisons_leave_recording_defaults_unset() {
        for profile in RecordingMode::ALL {
            let build = |slices| {
                video_pipeline(
                    profile,
                    Complexity::PluginDefault,
                    VideoUsage::PluginDefault,
                    slices,
                    Yuv420Layout::Nv12,
                )
            };
            let base = build(VideoSlices::PluginDefault);
            assert!(!base.contains("multi-thread") && !base.contains("slice"));
            for (mode, n) in [(VideoSlices::Two, 2), (VideoSlices::Four, 4)] {
                let properties = format!(" multi-thread={n} slice-mode=n-slices num-slices={n}");
                assert_eq!(build(mode).replacen(&properties, "", 1), base);
            }
        }
    }

    #[test]
    #[ignore = "requires GStreamer OpenH264"]
    fn fixed_slices_preserve_one_picture_per_input() {
        for profile in [RecordingMode::Hd60, RecordingMode::FullHd60] {
            for mode in [VideoSlices::Two, VideoSlices::Four] {
                let mut encoder = SoftwareVideo::open_with_slices(profile, mode).unwrap();
                let mut avc = AvcStream::default();
                for index in 0..3 {
                    let data = encoder.video(vec![128; profile.nv12_bytes()]).unwrap();
                    let picture = avc.convert(&data).unwrap().unwrap();
                    assert_eq!(picture.slices, mode.count().unwrap() as usize);
                    assert!(index != 0 || picture.idr);
                    assert!(encoder.video_time().is_some());
                }
                encoder.finish().unwrap();
            }
        }
    }

    #[test]
    fn content_comparison_changes_only_the_input_hint() {
        for profile in RecordingMode::ALL {
            let pipeline = |usage| {
                video_pipeline(
                    profile,
                    Complexity::PluginDefault,
                    usage,
                    VideoSlices::PluginDefault,
                    Yuv420Layout::Nv12,
                )
            };
            let base = pipeline(VideoUsage::PluginDefault);
            assert!(!base.contains("usage-type="));
            for (mode, nick) in [
                (VideoUsage::Camera, "camera"),
                (VideoUsage::Screen, "screen"),
            ] {
                let explicit = pipeline(mode);
                let property = format!(" usage-type={nick}");
                assert_eq!(explicit.matches(&property).count(), 1);
                assert_eq!(explicit.replace(&property, ""), base);
            }
        }
    }

    #[test]
    #[ignore = "requires GStreamer OpenH264"]
    fn both_content_modes_report_their_setting_and_preserve_timed_access_units() {
        let profile = RecordingProfile::FullHd30;
        for usage in [VideoUsage::Camera, VideoUsage::Screen] {
            let mut encoder =
                SoftwareVideo::open_with_usage(profile, Complexity::PluginDefault, usage).unwrap();
            let mut avc = AvcStream::default();
            for index in 0..3 {
                let mut pixels = vec![128; profile.nv12_bytes()];
                pixels[..profile.width() * profile.height()].fill(16 + index);
                let unit = encoder.video(pixels).unwrap();
                let picture = avc.convert(&unit).unwrap().unwrap();
                assert!(index != 0 || picture.idr);
                assert!(encoder.video_time().is_some());
                assert_eq!(encoder.usage(), Some(usage));
            }
            encoder.finish().unwrap();
        }
    }

    #[test]
    fn complexity_only_changes_the_requested_encoder_property() {
        for profile in RecordingMode::ALL {
            let base = video_pipeline(
                profile,
                Complexity::PluginDefault,
                VideoUsage::PluginDefault,
                VideoSlices::PluginDefault,
                Yuv420Layout::Nv12,
            );
            assert!(base.contains(&format!("framerate={}/1,", profile.fps())));
            assert!(base.contains(&format!("gop-size={} ", profile.fps())));
            assert!(base.contains(&format!("bitrate={} ", profile.video_bps())));
            assert!(!base.contains("complexity="));
            for (level, name) in [
                (Complexity::Low, "low"),
                (Complexity::Medium, "medium"),
                (Complexity::High, "high"),
            ] {
                let explicit = video_pipeline(
                    profile,
                    level,
                    VideoUsage::PluginDefault,
                    VideoSlices::PluginDefault,
                    Yuv420Layout::Nv12,
                );
                let property = format!(" complexity={name}");
                assert!(explicit.contains(&property));
                assert_eq!(explicit.replace(&property, ""), base);
            }
        }
    }

    #[test]
    #[ignore = "requires GStreamer OpenH264"]
    fn video_only_modes_return_timed_idrs_and_drain() {
        for level in [Complexity::Low, Complexity::Medium, Complexity::High] {
            let profile = RecordingProfile::Hd30;
            let mut encoder = SoftwareVideo::open(profile, level).unwrap();
            let unit = encoder.video(vec![128; profile.nv12_bytes()]).unwrap();
            assert!(AvcStream::default().convert(&unit).unwrap().unwrap().idr);
            assert!(encoder.video_time().unwrap().elapsed > std::time::Duration::ZERO);
            assert!(encoder.video(Vec::new()).is_err());
            assert!(encoder.video_time().is_none());
            encoder.finish().unwrap();
        }
    }

    #[test]
    #[ignore = "requires GStreamer OpenH264 and VisualOn AAC system plugins"]
    fn full_hd_rejects_small_inputs_and_encodes_a_complete_idr() {
        let profile = RecordingProfile::FullHd30;
        let mut codecs = SoftwareCodecs::open_for(profile).unwrap();
        assert!(
            codecs
                .video(vec![0; RecordingProfile::Hd30.nv12_bytes()])
                .is_err()
        );
        let video = codecs.video(vec![128; profile.nv12_bytes()]).unwrap();
        let mut avc = AvcStream::default();
        assert!(avc.convert(&video).unwrap().unwrap().idr);
        assert!(avc.parameters().is_some());
        codecs.audio(&[[0.0; 2]; AAC_FRAMES]).unwrap();
        codecs.finish().unwrap();
    }

    #[test]
    #[ignore = "requires GStreamer OpenH264 and VisualOn AAC system plugins"]
    fn system_codecs_produce_one_access_unit_per_input_and_drain() {
        let mut codecs = SoftwareCodecs::open().unwrap();
        let description = codecs.runtime_description();
        let (major, minor, patch, _) = gst::version();
        let version = |name| {
            gst::ElementFactory::find(name)
                .unwrap()
                .plugin()
                .unwrap()
                .version()
                .to_string()
        };
        assert_eq!(
            description,
            format!(
                "GStreamer {major}.{minor}.{patch}, openh264enc {}, voaacenc {}",
                version("openh264enc"),
                version("voaacenc")
            )
        );
        assert_eq!(codecs.audio.plugin_version("missing"), "unknown");
        assert!(codecs.video(Vec::new()).is_err());
        assert!(codecs.audio(&[[f32::NAN; 2]; AAC_FRAMES]).is_err());
        let mut stream = AvcStream::default();
        for index in 0..32 {
            let video = codecs.video(vec![128; WIDTH * HEIGHT * 3 / 2]).unwrap();
            let timing = codecs.video_time().expect("paired OpenH264 timestamps");
            assert!(timing.elapsed > std::time::Duration::ZERO);
            let unit = stream.convert(&video).unwrap().unwrap();
            if index == 0 {
                assert!(unit.idr);
                assert!(stream.parameters().is_some());
            }
            let audio = codecs.audio(&[[0.0; 2]; AAC_FRAMES]).unwrap();
            assert!(!audio.is_empty());
        }
        codecs.finish().unwrap();
    }
}
