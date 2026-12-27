//! Explicit software-only Media Foundation transforms for 30 fps H.264 and AAC-LC.
//! No sink writer, implicit codec fallback, device selection or networking.

use super::apartment::Apartment;
use crate::EncodeTiming;
use std::{
    io,
    mem::ManuallyDrop,
    ptr,
    time::{Duration, Instant},
};
use studio_media::{SAMPLE_RATE, Stereo};
use windows::{
    Win32::{
        Media::MediaFoundation::*,
        System::Com::{CLSCTX_INPROC_SERVER, CoCreateInstance},
    },
    core::Result as WinResult,
};

use studio_media::codec::{AacBitrate, RecordingProfile};

// The native minute seek probe is bit-exact at this rate for both profiles.
pub const AAC_BITRATE: AacBitrate = AacBitrate::Kbps192;
pub const WIDTH: usize = RecordingProfile::Hd30.width();
pub const HEIGHT: usize = RecordingProfile::Hd30.height();
pub const FRAME_TICKS: u32 = SAMPLE_RATE / 30;
pub const AAC_FRAMES: usize = 1024;

pub struct Sample {
    pub ticks: i64,
    pub bytes: Vec<u8>,
}

struct Runtime(Apartment);

impl Runtime {
    fn start() -> io::Result<Self> {
        let apartment = Apartment::enter()?;
        // SAFETY: the current worker owns an MTA and this guard brackets all MFTs.
        unsafe { MFStartup(MF_VERSION, MFSTARTUP_NOSOCKET) }.map_err(io::Error::other)?;
        Ok(Self(apartment))
    }
}

impl Drop for Runtime {
    fn drop(&mut self) {
        // SAFETY: all transforms have dropped before the matching shutdown.
        let _ = unsafe { MFShutdown() };
    }
}

fn pair(high: u32, low: u32) -> u64 {
    (u64::from(high) << 32) | u64::from(low)
}

fn video_transform(profile: RecordingProfile) -> WinResult<IMFTransform> {
    // SAFETY: MTA and MF are active. Both media types and GUIDs stay valid
    // for the calls. The synchronous Microsoft encoder uses stream zero.
    unsafe {
        let encoder: IMFTransform =
            CoCreateInstance(&CMSH264EncoderMFT, None, CLSCTX_INPROC_SERVER)?;
        let input = MFCreateMediaType()?;
        let output = MFCreateMediaType()?;
        for ty in [&input, &output] {
            ty.SetGUID(&MF_MT_MAJOR_TYPE, &MFMediaType_Video)?;
            ty.SetUINT64(
                &MF_MT_FRAME_SIZE,
                pair(profile.width() as u32, profile.height() as u32),
            )?;
            ty.SetUINT64(&MF_MT_FRAME_RATE, pair(30, 1))?;
            ty.SetUINT64(&MF_MT_PIXEL_ASPECT_RATIO, pair(1, 1))?;
            ty.SetUINT32(&MF_MT_INTERLACE_MODE, MFVideoInterlace_Progressive.0 as u32)?;
            ty.SetUINT32(&MF_MT_VIDEO_PRIMARIES, MFVideoPrimaries_BT709.0 as u32)?;
            ty.SetUINT32(&MF_MT_YUV_MATRIX, MFVideoTransferMatrix_BT709.0 as u32)?;
            ty.SetUINT32(&MF_MT_VIDEO_NOMINAL_RANGE, MFNominalRange_16_235.0 as u32)?;
        }
        output.SetGUID(&MF_MT_SUBTYPE, &MFVideoFormat_H264)?;
        output.SetUINT32(&MF_MT_AVG_BITRATE, profile.video_bps())?;
        output.SetUINT32(&MF_MT_MPEG2_PROFILE, 66)?; // AVC Baseline, no B pictures.
        encoder.SetOutputType(0, &output, 0)?;
        input.SetGUID(&MF_MT_SUBTYPE, &MFVideoFormat_NV12)?;
        input.SetUINT32(&MF_MT_DEFAULT_STRIDE, profile.width() as u32)?;
        encoder.SetInputType(0, &input, 0)?;
        Ok(encoder)
    }
}

fn audio_transform() -> WinResult<IMFTransform> {
    // SAFETY: as above. One stereo PCM input and one raw AAC output.
    unsafe {
        let encoder: IMFTransform = CoCreateInstance(&AACMFTEncoder, None, CLSCTX_INPROC_SERVER)?;
        let input = MFCreateMediaType()?;
        let output = MFCreateMediaType()?;
        for ty in [&input, &output] {
            ty.SetGUID(&MF_MT_MAJOR_TYPE, &MFMediaType_Audio)?;
            ty.SetUINT32(&MF_MT_AUDIO_NUM_CHANNELS, 2)?;
            ty.SetUINT32(&MF_MT_AUDIO_SAMPLES_PER_SECOND, SAMPLE_RATE)?;
            ty.SetUINT32(&MF_MT_AUDIO_BITS_PER_SAMPLE, 16)?;
        }
        input.SetGUID(&MF_MT_SUBTYPE, &MFAudioFormat_PCM)?;
        input.SetUINT32(&MF_MT_AUDIO_BLOCK_ALIGNMENT, 4)?;
        input.SetUINT32(&MF_MT_AUDIO_AVG_BYTES_PER_SECOND, SAMPLE_RATE * 4)?;
        encoder.SetInputType(0, &input, 0)?;
        output.SetGUID(&MF_MT_SUBTYPE, &MFAudioFormat_AAC)?;
        output.SetUINT32(&MF_MT_AUDIO_AVG_BYTES_PER_SECOND, AAC_BITRATE.bps() / 8)?;
        output.SetUINT32(&MF_MT_AAC_PAYLOAD_TYPE, 0)?;
        output.SetUINT32(&MF_MT_AAC_AUDIO_PROFILE_LEVEL_INDICATION, 0x29)?;
        encoder.SetOutputType(0, &output, 0)?;
        Ok(encoder)
    }
}

fn sample(size: u32, alignment: u32, input: Option<&[u8]>) -> WinResult<IMFSample> {
    // SAFETY: MF owns the aligned allocation. Input length is checked against
    // its capacity, no buffer pointer escapes the matching Lock/Unlock.
    unsafe {
        let sample = MFCreateSample()?;
        let buffer = MFCreateAlignedMemoryBuffer(size, alignment.max(16).next_power_of_two() - 1)?;
        if let Some(input) = input {
            assert_eq!(input.len(), size as usize);
            let mut data = ptr::null_mut();
            buffer.Lock(&mut data, None, None)?;
            ptr::copy_nonoverlapping(input.as_ptr(), data, input.len());
            buffer.Unlock()?;
            buffer.SetCurrentLength(size)?;
        }
        sample.AddBuffer(&buffer)?;
        Ok(sample)
    }
}

fn read_sample(sample: IMFSample) -> WinResult<Sample> {
    // SAFETY: a contiguous, locked MF buffer remains readable through Unlock.
    unsafe {
        let ticks = (i128::from(sample.GetSampleTime()?) * i128::from(SAMPLE_RATE) + 5_000_000)
            .div_euclid(10_000_000) as i64;
        let buffer = sample.ConvertToContiguousBuffer()?;
        let mut data = ptr::null_mut();
        let mut len = 0;
        buffer.Lock(&mut data, None, Some(&mut len))?;
        let bytes = if len == 0 {
            Vec::new()
        } else {
            std::slice::from_raw_parts(data, len as usize).to_vec()
        };
        buffer.Unlock()?;
        Ok(Sample { ticks, bytes })
    }
}

struct Transform {
    encoder: IMFTransform,
    info: MFT_OUTPUT_STREAM_INFO,
    next: i64,
}

impl Transform {
    fn start(encoder: IMFTransform) -> WinResult<Self> {
        // SAFETY: both stream types have been negotiated on this MTA thread.
        unsafe {
            let info = encoder.GetOutputStreamInfo(0)?;
            encoder.ProcessMessage(MFT_MESSAGE_NOTIFY_BEGIN_STREAMING, 0)?;
            encoder.ProcessMessage(MFT_MESSAGE_NOTIFY_START_OF_STREAM, 0)?;
            Ok(Self {
                encoder,
                info,
                next: 0,
            })
        }
    }

    fn submit(&mut self, input: IMFSample, duration: u32) -> WinResult<Vec<Sample>> {
        let hns = |ticks: i64| ticks * 10_000_000 / i64::from(SAMPLE_RATE);
        let end = self.next + i64::from(duration);
        // SAFETY: sizes and timestamps follow the configured stream and the
        // sample lives through ProcessInput. The transform retains its own reference.
        unsafe {
            input.SetSampleTime(hns(self.next))?;
            input.SetSampleDuration(hns(end) - hns(self.next))?;
            self.encoder.ProcessInput(0, &input, 0)?;
        }
        self.next = end;
        self.collect()
    }

    fn collect(&mut self) -> WinResult<Vec<Sample>> {
        let mut packets = Vec::new();
        // A synchronous software transform should drain within a few
        // samples. Bound faulty transforms that report success without output.
        for _ in 0..128 {
            let provided = self.info.dwFlags & MFT_OUTPUT_STREAM_PROVIDES_SAMPLES.0 as u32 != 0;
            let target = if provided {
                None
            } else {
                Some(sample(self.info.cbSize, self.info.cbAlignment, None)?)
            };
            let mut output = MFT_OUTPUT_DATA_BUFFER {
                pSample: ManuallyDrop::new(target),
                ..Default::default()
            };
            // SAFETY: stream zero is the sole output. Reclaim both COM
            // references exactly once, including on the NEED_MORE_INPUT path.
            let result = unsafe {
                self.encoder
                    .ProcessOutput(0, std::slice::from_mut(&mut output), &mut 0)
            };
            let produced = ManuallyDrop::into_inner(output.pSample);
            drop(ManuallyDrop::into_inner(output.pEvents));
            match result {
                Err(e) if e.code() == MF_E_TRANSFORM_NEED_MORE_INPUT => return Ok(packets),
                Err(e) => return Err(e),
                Ok(()) => {
                    if let Some(data) = produced
                        && output.dwStatus & MFT_OUTPUT_DATA_BUFFER_NO_SAMPLE.0 as u32 == 0
                    {
                        let unit = read_sample(data)?;
                        if !unit.bytes.is_empty() {
                            packets.push(unit);
                        }
                    }
                }
            }
        }
        Err(windows::core::Error::new(
            windows::Win32::Foundation::E_FAIL,
            "transform failed to reach NEED_MORE_INPUT",
        ))
    }

    fn finish(mut self) -> WinResult<Vec<Sample>> {
        // SAFETY: no further input after end of stream. Drain before shutdown.
        unsafe {
            self.encoder
                .ProcessMessage(MFT_MESSAGE_NOTIFY_END_OF_STREAM, 0)?;
            self.encoder.ProcessMessage(MFT_MESSAGE_COMMAND_DRAIN, 0)?;
        }
        let output = self.collect()?;
        unsafe {
            self.encoder
                .ProcessMessage(MFT_MESSAGE_NOTIFY_END_STREAMING, 0)?
        };
        Ok(output)
    }
}

/// The final transform drain may deliver pictures for earlier inputs.
pub struct Drained {
    pub video: Vec<Sample>,
    pub audio: Vec<Sample>,
    pub video_time: Duration,
    pub timing: EncodeTiming,
}

pub struct SoftwareCodecs {
    timing: EncodeTiming,
    profile: RecordingProfile,
    video: Transform,
    audio: Transform,
    _runtime: Runtime,
}

impl SoftwareCodecs {
    pub fn open() -> io::Result<Self> {
        Self::open_for(RecordingProfile::default())
    }

    pub fn open_for(profile: RecordingProfile) -> io::Result<Self> {
        let runtime = Runtime::start()?;
        let video = video_transform(profile)
            .and_then(Transform::start)
            .map_err(|e| io::Error::other(format!("H.264 initialization: {e}")))?;
        let audio = audio_transform()
            .and_then(Transform::start)
            .map_err(|e| io::Error::other(format!("AAC initialization: {e}")))?;
        Ok(Self {
            video,
            audio,
            profile,
            timing: EncodeTiming::default(),
            _runtime: runtime,
        })
    }

    pub fn sequence_header(&self) -> io::Result<Vec<u8>> {
        // SAFETY: the type is queried after negotiation. GetBlob receives
        // the same capacity that GetBlobSize reported for the sequence header.
        unsafe {
            let ty = self
                .video
                .encoder
                .GetOutputCurrentType(0)
                .map_err(io::Error::other)?;
            let size = match ty.GetBlobSize(&MF_MT_MPEG_SEQUENCE_HEADER) {
                Err(e) if e.code() == MF_E_ATTRIBUTENOTFOUND => return Ok(Vec::new()),
                other => other.map_err(io::Error::other)?,
            };
            let mut bytes = vec![0; size as usize];
            if size > 0 {
                ty.GetBlob(&MF_MT_MPEG_SEQUENCE_HEADER, &mut bytes, None)
                    .map_err(io::Error::other)?;
            }
            Ok(bytes)
        }
    }

    /// Ask the synchronous encoder for a key picture on its next input.
    /// The muxer still checks the actual AVC access unit before rotating.
    pub fn request_keyframe(&self) -> io::Result<()> {
        use windows::{Win32::System::Variant::VARIANT, core::Interface};
        let api = self
            .video
            .encoder
            .cast::<ICodecAPI>()
            .map_err(io::Error::other)?;
        let value = VARIANT::from(1u32);
        // SAFETY: the encoder and its ICodecAPI are on this worker's MTA.
        // The property accepts VT_UI4 and both arguments live through SetValue.
        unsafe { api.SetValue(&CODECAPI_AVEncVideoForceKeyFrame, &value) }.map_err(io::Error::other)
    }

    pub fn video(&mut self, nv12: &[u8]) -> io::Result<Vec<Sample>> {
        if nv12.len() != self.profile.nv12_bytes() {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "NV12 frame does not match the selected encoder profile",
            ));
        }
        let start = Instant::now();
        let input = sample(nv12.len() as u32, 16, Some(nv12)).map_err(io::Error::other)?;
        let prepared = Instant::now();
        let output = self
            .video
            .submit(input, FRAME_TICKS)
            .map_err(io::Error::other)?;
        self.timing.complete(
            nv12.len(),
            prepared.duration_since(start),
            prepared.elapsed(),
        );
        Ok(output)
    }

    pub fn audio(&mut self, frames: &[Stereo; AAC_FRAMES]) -> io::Result<Vec<Sample>> {
        let mut pcm = [0; AAC_FRAMES * 4];
        for (bytes, sample) in pcm
            .as_chunks_mut::<2>()
            .0
            .iter_mut()
            .zip(frames.as_flattened())
        {
            let value = (sample.clamp(-1.0, 1.0) * 32767.0).round() as i16;
            bytes.copy_from_slice(&value.to_le_bytes());
        }
        let input = sample(pcm.len() as u32, 16, Some(&pcm)).map_err(io::Error::other)?;
        self.audio
            .submit(input, AAC_FRAMES as u32)
            .map_err(io::Error::other)
    }

    pub fn finish(self) -> io::Result<(Vec<Sample>, Vec<Sample>)> {
        let drained = self.finish_timed()?;
        Ok((drained.video, drained.audio))
    }

    pub fn finish_timed(self) -> io::Result<Drained> {
        let start = Instant::now();
        let video = self.video.finish().map_err(io::Error::other)?;
        let video_time = start.elapsed();
        let audio = self.audio.finish().map_err(io::Error::other)?;
        Ok(Drained {
            video,
            audio,
            video_time,
            timing: self.timing,
        })
    }
}

#[test]
#[ignore = "requires Windows Media Foundation software H.264 and AAC encoders"]
fn software_encoders_drain_synthetic_media() -> io::Result<()> {
    for profile in [RecordingProfile::Hd30, RecordingProfile::FullHd30] {
        check_software_profile(profile)?;
    }
    Ok(())
}

#[cfg(test)]
fn check_software_profile(profile: RecordingProfile) -> io::Result<()> {
    let mut codecs = SoftwareCodecs::open_for(profile)?;
    // SAFETY: the stream has a negotiated type and its transform is still live.
    let bytes_per_second = unsafe {
        codecs
            .audio
            .encoder
            .GetOutputCurrentType(0)
            .and_then(|ty| ty.GetUINT32(&MF_MT_AUDIO_AVG_BYTES_PER_SECOND))
            .map_err(io::Error::other)?
    };
    assert_eq!(bytes_per_second, 24_000);
    let other = match profile {
        RecordingProfile::Hd30 => RecordingProfile::FullHd30,
        RecordingProfile::FullHd30 => RecordingProfile::Hd30,
    };
    assert!(matches!(
        codecs.video(&vec![128; other.nv12_bytes()]),
        Err(error) if error.kind() == io::ErrorKind::InvalidInput
    ));
    let mut avc = studio_media::avc::AvcStream::default();
    let header = codecs.sequence_header()?;
    if !header.is_empty() {
        avc.convert(&header)?;
    }
    let mut frame = vec![128; profile.nv12_bytes()];
    let mut video = Vec::new();
    let mut audio = Vec::new();
    for i in 0..32 {
        if i == 30 {
            codecs.request_keyframe()?;
        }
        frame[..profile.width() * profile.height()].fill(if i == 0 { 235 } else { 16 });
        video.extend(codecs.video(&frame)?);
    }
    for _ in 0..50 {
        audio.extend(codecs.audio(&[[0.0; 2]; AAC_FRAMES])?);
    }
    let drained = codecs.finish_timed()?;
    assert_eq!(drained.timing.frames, 32);
    assert_eq!(
        drained.timing.copied_bytes,
        32 * profile.nv12_bytes() as u64
    );
    assert!(drained.timing.peak <= drained.timing.prepare + drained.timing.encode);
    assert!(drained.timing.over_budget <= 32);
    video.extend(drained.video);
    audio.extend(drained.audio);
    let mut pictures = 0;
    for sample in video {
        if let Some(frame) = avc.convert(&sample.bytes)? {
            if pictures == 0 || pictures == 30 {
                assert!(frame.idr);
            }
            assert_eq!(sample.ticks, pictures * i64::from(FRAME_TICKS));
            pictures += 1;
        }
    }
    assert_eq!(pictures, 32);
    assert!(avc.parameters().is_some());
    assert!(audio.len() >= 50);
    assert!(audio.windows(2).all(|pair| pair[0].ticks < pair[1].ticks));
    Ok(())
}
