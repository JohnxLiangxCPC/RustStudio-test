//! Read ScreenCaptureKit audio using Core Media's bounded PCM copy API.
use super::{audio::Packet, handoff::Playback, sample::stamp};
use objc2_core_audio_types::{
    AudioBuffer, AudioBufferList, AudioStreamBasicDescription, kAudioFormatFlagIsBigEndian,
    kAudioFormatFlagIsFloat, kAudioFormatFlagIsNonInterleaved, kAudioFormatFlagIsPacked,
    kAudioFormatFlagIsSignedInteger, kAudioFormatLinearPCM,
};
use objc2_core_media::{
    CMAudioFormatDescriptionGetStreamBasicDescription, CMSampleBuffer, kCMMediaType_Audio,
};
use std::{io, mem::offset_of, ptr::NonNull};
use studio_media::SAMPLE_RATE;

fn invalid(message: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

fn planar(format: &AudioStreamBasicDescription) -> io::Result<bool> {
    let flags = format.mFormatFlags;
    let separate = flags & kAudioFormatFlagIsNonInterleaved != 0;
    let bytes = if separate { 4 } else { 8 };
    let required = kAudioFormatFlagIsFloat | kAudioFormatFlagIsPacked;
    if format.mFormatID != kAudioFormatLinearPCM
        || flags & required != required
        || flags & (kAudioFormatFlagIsBigEndian | kAudioFormatFlagIsSignedInteger) != 0
        || format.mSampleRate != f64::from(SAMPLE_RATE)
        || format.mChannelsPerFrame != 2
        || format.mBitsPerChannel != 32
        || format.mBytesPerFrame != bytes
        || format.mFramesPerPacket != 1
        || format.mBytesPerPacket != bytes
    {
        return Err(invalid("Expected 48 kHz stereo Float32 system audio."));
    }
    Ok(separate)
}

// AudioBufferList ends with a variable-length array. Allocate two slots for
// planar stereo and use only the first slot for interleaved samples.
#[repr(C)]
struct StereoList {
    count: u32,
    buffers: [AudioBuffer; 2],
}

const _: () = assert!(offset_of!(StereoList, buffers) == offset_of!(AudioBufferList, mBuffers));

fn destination(data: &mut [f32], channels: u32) -> AudioBuffer {
    AudioBuffer {
        mNumberChannels: channels,
        mDataByteSize: size_of_val(data) as u32,
        mData: data.as_mut_ptr().cast(),
    }
}

impl Packet {
    /// Read metrics from a ScreenCaptureKit system audio sample.
    ///
    /// # Safety
    /// The sample, its format and data must be valid and immutable throughout
    /// this call, as in a live SCStreamOutput audio callback.
    pub(super) unsafe fn from_audio_buffer(
        buffer: &CMSampleBuffer,
        mut mix: Option<&mut Playback>,
    ) -> io::Result<Self> {
        // SAFETY: The caller holds a live sample. Check the media type before
        // borrowing its ASBD and keep the format description alive until read.
        let (separate, time, frames) = unsafe {
            if !buffer.is_valid() || !buffer.data_is_ready() {
                return Err(invalid("Invalid or unready system audio buffer."));
            }
            let format = buffer
                .format_description()
                .ok_or_else(|| invalid("Missing system audio format."))?;
            if format.media_type() != kCMMediaType_Audio {
                return Err(invalid("Expected an audio sample buffer."));
            }
            let desc = CMAudioFormatDescriptionGetStreamBasicDescription(&format)
                .as_ref()
                .ok_or_else(|| invalid("Missing audio stream description."))?;
            let count = buffer.num_samples();
            if !(1..=SAMPLE_RATE as isize).contains(&count) {
                return Err(invalid("Invalid system audio sample count."));
            }
            (
                planar(desc)?,
                stamp(buffer.presentation_time_stamp())?,
                count as usize,
            )
        };
        const CHUNK: usize = 512;
        let mut data = [0.0f32; CHUNK * 2];
        let mut packet = Self::new(time);
        for offset in (0..frames).step_by(CHUNK) {
            let n = (frames - offset).min(CHUNK);
            let samples = &mut data[..n * 2];
            let mut list = if separate {
                let (l, r) = samples.split_at_mut(n);
                StereoList {
                    count: 2,
                    buffers: [destination(l, 1), destination(r, 1)],
                }
            } else {
                let unused = AudioBuffer {
                    mNumberChannels: 0,
                    mDataByteSize: 0,
                    mData: std::ptr::null_mut(),
                };
                StereoList {
                    count: 1,
                    buffers: [destination(samples, 2), unused],
                }
            };
            // SAFETY: This C-layout list covers exactly n stereo frames in
            // the validated input layout. Each destination is disjoint, live
            // and writable until the synchronous copy returns.
            let status = unsafe {
                buffer.copy_pcm_data_into_audio_buffer_list(
                    offset as i32,
                    n as i32,
                    NonNull::from(&mut list).cast(),
                )
            };
            if status != 0 {
                return Err(io::Error::other(format!(
                    "Core Media audio copy failed (code {status})."
                )));
            }
            if separate {
                packet.planar(&samples[..n], &samples[n..])?;
            } else {
                packet.interleaved(samples)?;
            }
            if let Some(scratch) = mix.as_deref_mut() {
                scratch.append(samples, separate)?;
            }
        }
        Ok(packet)
    }
}

#[test]
fn validate_stereo_layout_before_allocating_destinations() {
    let mut format = AudioStreamBasicDescription {
        mSampleRate: 48000.0,
        mFormatID: kAudioFormatLinearPCM,
        mFormatFlags: kAudioFormatFlagIsFloat | kAudioFormatFlagIsPacked,
        mBytesPerPacket: 8,
        mFramesPerPacket: 1,
        mBytesPerFrame: 8,
        mChannelsPerFrame: 2,
        mBitsPerChannel: 32,
        mReserved: 0,
    };
    assert!(!planar(&format).unwrap());
    format.mFormatFlags |= kAudioFormatFlagIsNonInterleaved;
    assert!(planar(&format).is_err());
    format.mBytesPerPacket = 4;
    format.mBytesPerFrame = 4;
    assert!(planar(&format).unwrap());
    for bad in [
        AudioStreamBasicDescription {
            mSampleRate: 44100.0,
            ..format
        },
        AudioStreamBasicDescription {
            mFormatFlags: format.mFormatFlags | kAudioFormatFlagIsBigEndian,
            ..format
        },
        AudioStreamBasicDescription {
            mChannelsPerFrame: 1,
            ..format
        },
        AudioStreamBasicDescription {
            mBitsPerChannel: 16,
            ..format
        },
    ] {
        assert!(planar(&bad).is_err());
    }
}
