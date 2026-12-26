//! Synchronous application-fed H.264. Buffered or reordered encoders fail
//! this contract even if they pass the paced videotestsrc inventory probe.
use super::{
    super::{Encoder, RecordingMode},
    Backend, Groups, Profile, Registration, SECOND_LIMIT, check_time, device, gst, io,
};
use gst::prelude::*;
use studio_media::avc::AvcStream;

pub struct Video {
    encoder: Encoder,
    profile: RecordingMode,
    origin: Option<u64>,
    groups: Groups,
    stream: AvcStream,
    second_bytes: usize,
}

fn pipeline(profile: RecordingMode, codec: &str) -> String {
    let width = profile.width();
    let height = profile.height();
    let fps = profile.fps();
    format!("appsrc name=input format=time is-live=true !
        video/x-raw,format=NV12,width={width},height={height},framerate={fps}/1,colorimetry=bt709 !
        {codec} !
        video/x-h264,stream-format=byte-stream,alignment=au,width={width},height={height},framerate={fps}/1 !
        appsink name=output sync=false max-buffers=1")
}

impl Video {
    pub fn open(profile: RecordingMode, backend: Backend) -> io::Result<Self> {
        if !matches!(backend.registration()?, Registration::Registered(_)) {
            return Err(io::Error::new(
                io::ErrorKind::NotFound,
                format!(
                    "{} is not registered by {}",
                    backend.factory(),
                    backend.plugin()
                ),
            ));
        }
        let mode = Profile::from_mode(profile);
        Self::start(profile, backend.factory(), &backend.settings(mode))
    }

    fn start(profile: RecordingMode, name: &'static str, codec: &str) -> io::Result<Self> {
        Ok(Self {
            encoder: Encoder::open(name, &pipeline(profile, codec))?,
            profile,
            origin: None,
            groups: Groups::default(),
            stream: AvcStream::default(),
            second_bytes: 0,
        })
    }

    /// Query the selected element after the first picture to allow device negotiation.
    pub fn device(&self) -> Option<String> {
        device(&self.encoder.pipeline.by_name("codec")?)
    }

    pub(in crate::linux_codecs) fn profile(&self) -> RecordingMode {
        self.profile
    }

    pub fn factory(&self) -> &'static str {
        self.encoder.name
    }

    pub fn version(&self) -> String {
        self.encoder.plugin_version("codec")
    }

    pub fn video(&mut self, nv12: impl AsRef<[u8]> + Send + 'static) -> io::Result<Vec<u8>> {
        if nv12.as_ref().len() != self.profile.nv12_bytes() {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "NV12 size does not match hardware profile",
            ));
        }
        let step = u64::from(self.profile.ticks_per_frame());
        let fps = self.profile.fps();
        let index = u32::try_from(self.encoder.ticks / step).map_err(io::Error::other)?;
        self.encoder.send(nv12, step)?;
        let sample = self.encoder.pull()?;
        let buffer = sample
            .buffer()
            .ok_or_else(|| self.encoder.failure("missing hardware output"))?;
        let pts = buffer
            .pts()
            .ok_or_else(|| self.encoder.failure("missing hardware PTS"))?
            .nseconds();
        check_time(
            *self.origin.get_or_insert(pts),
            index,
            fps,
            pts,
            buffer.dts().map(|d| d.nseconds()),
        )?;
        if index.is_multiple_of(fps) {
            self.second_bytes = 0;
        }
        if buffer.size() > SECOND_LIMIT - self.second_bytes {
            return Err(self.encoder.failure("H.264 exceeded 16 MiB per second"));
        }
        let data = buffer.map_readable().map_err(io::Error::other)?;
        let picture = self
            .stream
            .inspect(&data)?
            .ok_or_else(|| self.encoder.failure("missing H.264 picture"))?;
        if self.stream.parameters().is_none() {
            return Err(self.encoder.failure("missing H.264 configuration"));
        }
        self.groups.picture(picture.idr, fps)?;
        self.second_bytes += data.len();
        self.encoder.ticks += step;
        Ok(data.as_slice().to_vec())
    }

    pub fn finish(self) -> io::Result<()> {
        self.encoder.finish()
    }
}

#[test]
#[ignore = "requires GStreamer OpenH264"]
fn bounded_appsrc_accepts_a_software_control_and_rejects_wrong_input_size() {
    gst::init().unwrap();
    for profile in RecordingMode::ALL {
        let fps = profile.fps();
        let mut video = Video::start(profile, "openh264enc",
            &format!("videoconvert ! video/x-raw,format=I420 ! openh264enc name=codec gop-size={fps} enable-frame-skip=false")).unwrap();
        assert_eq!(video.factory(), "openh264enc");
        assert_eq!(video.device(), None);
        assert_ne!(video.version(), "unknown");
        assert_eq!(
            video.video(Vec::new()).unwrap_err().kind(),
            io::ErrorKind::InvalidInput
        );
        for _ in 0..fps + 2 {
            assert!(
                !video
                    .video(vec![128; profile.nv12_bytes()])
                    .unwrap()
                    .is_empty()
            );
        }
        assert_eq!(
            video.encoder.ticks,
            u64::from((fps + 2) * profile.ticks_per_frame())
        );
        assert!(video.groups.count >= 2);
        video.finish().unwrap();
    }
}

#[test]
#[ignore = "requires GStreamer OpenH264 and VisualOn AAC"]
fn exercise_the_explicit_codec_pair_with_a_software_control() {
    use super::super::{AAC_FRAMES, AUDIO, RecordingCodecs, VideoEncoder};
    gst::init().unwrap();
    let profile = RecordingMode::Hd30;
    let control = Video::start(profile, "openh264enc",
        "videoconvert ! video/x-raw,format=I420 ! openh264enc name=codec gop-size=30 enable-frame-skip=false").unwrap();
    let mut pair = RecordingCodecs {
        slices: None,
        video: VideoEncoder::Hardware(control),
        audio: Encoder::open("voaacenc", AUDIO).unwrap(),
    };
    for _ in 0..32 {
        assert!(
            !pair
                .video(vec![128; profile.nv12_bytes()])
                .unwrap()
                .is_empty()
        );
        assert_eq!(pair.video_time(), None);
    }
    for _ in 0..50 {
        assert!(!pair.audio(&[[0.0; 2]; AAC_FRAMES]).unwrap().is_empty());
    }
    let report = pair.runtime_description();
    assert!(report.contains("openh264enc ") && report.contains("device unreported, voaacenc "));
    pair.finish().unwrap();
}
