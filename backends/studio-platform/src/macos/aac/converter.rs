//! One synchronous AudioConverter. Its input callback borrows only the
//! encoder's two preallocated PCM blocks and performs no allocation or I/O.
use super::{FRAMES, Input, State, invalid};
use objc2_audio_toolbox::{
    AudioConverterDispose, AudioConverterFillComplexBuffer, AudioConverterGetProperty,
    AudioConverterNew, AudioConverterPrimeInfo, AudioConverterRef, AudioConverterSetProperty,
    kAudioConverterCurrentOutputStreamDescription, kAudioConverterEncodeBitRate,
    kAudioConverterPrimeInfo, kAudioConverterPropertyMaximumOutputPacketSize,
};
use objc2_core_audio_types::{
    AudioBuffer, AudioBufferList, AudioStreamBasicDescription as Format,
    AudioStreamPacketDescription, MPEG4ObjectID, kAudioFormatFlagsNativeFloatPacked,
    kAudioFormatLinearPCM, kAudioFormatMPEG4AAC,
};
use std::{
    ffi::c_void,
    io,
    ptr::{self, NonNull},
};
use studio_media::{
    SAMPLE_RATE,
    codec::{AudioEncoder, Encoder, EncoderOutput},
    frame::AudioBlock,
};

const WAIT: i32 = i32::from_be_bytes(*b"rswt");
const BITRATE: u32 = 128_000;

fn check(status: i32, stage: &str) -> io::Result<()> {
    if status == 0 {
        Ok(())
    } else {
        Err(io::Error::other(format!(
            "AudioToolbox AAC {stage} failed (OSStatus {status})."
        )))
    }
}

// SAFETY: Only passed to AudioConverterFillComplexBuffer below. For our
// interleaved input, the provided list has space for one AudioBuffer.
unsafe extern "C-unwind" fn supply(
    _: AudioConverterRef,
    count: NonNull<u32>,
    list: NonNull<AudioBufferList>,
    descriptions: *mut *mut AudioStreamPacketDescription,
    context: *mut c_void,
) -> i32 {
    // SAFETY: Fill is synchronous and owns exclusive access to Input
    // until it returns. The converter owns the output arguments.
    unsafe {
        let input = &mut *context.cast::<Input>();
        if !descriptions.is_null() {
            descriptions.write(ptr::null_mut());
        }
        let draining = input.draining;
        let Some(samples) = input.pull() else {
            count.as_ptr().write(0);
            list.as_ptr().write(AudioBufferList {
                mNumberBuffers: 1,
                mBuffers: [AudioBuffer {
                    mNumberChannels: 2,
                    mDataByteSize: 0,
                    mData: ptr::null_mut(),
                }],
            });
            return if draining { 0 } else { WAIT };
        };
        count.as_ptr().write((samples.len() / 2) as u32);
        list.as_ptr().write(AudioBufferList {
            mNumberBuffers: 1,
            mBuffers: [AudioBuffer {
                mNumberChannels: 2,
                mDataByteSize: size_of_val(samples) as u32,
                mData: samples.as_mut_ptr().cast(),
            }],
        });
    }
    0
}

struct Converter(AudioConverterRef);

impl Drop for Converter {
    fn drop(&mut self) {
        // SAFETY: The handle is owned exclusively, and no fill can be active.
        unsafe { AudioConverterDispose(self.0) };
    }
}

impl Converter {
    /// # Safety
    /// The supplied property must return a plain C value of exactly type T.
    unsafe fn get<T>(&self, key: u32, mut value: T) -> io::Result<T> {
        let mut size = size_of::<T>() as u32;
        // SAFETY: Caller matches T to the selector. Supply initialized storage.
        check(
            unsafe {
                AudioConverterGetProperty(
                    self.0,
                    key,
                    NonNull::from(&mut size),
                    NonNull::from(&mut value).cast(),
                )
            },
            "property query",
        )?;
        if size as usize != size_of::<T>() {
            return Err(invalid("Unexpected AAC property size."));
        }
        Ok(value)
    }
}

pub struct AacEncoder {
    // Dispose before releasing the active PCM allocation.
    converter: Converter,
    state: State,
    bytes: Vec<u8>,
    leading: u32,
    failed: bool,
}

impl AacEncoder {
    pub fn new() -> io::Result<Self> {
        let mut source = Format {
            mSampleRate: f64::from(SAMPLE_RATE),
            mFormatID: kAudioFormatLinearPCM,
            mFormatFlags: kAudioFormatFlagsNativeFloatPacked,
            mBytesPerPacket: 8,
            mFramesPerPacket: 1,
            mBytesPerFrame: 8,
            mChannelsPerFrame: 2,
            mBitsPerChannel: 32,
            mReserved: 0,
        };
        let mut destination = Format {
            mFormatID: kAudioFormatMPEG4AAC,
            mFormatFlags: MPEG4ObjectID::AAC_LC.0 as u32,
            mBytesPerPacket: 0,
            mFramesPerPacket: FRAMES,
            mBytesPerFrame: 0,
            mBitsPerChannel: 0,
            ..source
        };
        let mut handle = ptr::null_mut();
        // SAFETY: Both descriptions and the output slot are valid during creation.
        check(
            unsafe {
                AudioConverterNew(
                    NonNull::from(&mut source),
                    NonNull::from(&mut destination),
                    NonNull::from(&mut handle),
                )
            },
            "creation",
        )?;
        if handle.is_null() {
            return Err(invalid("AudioToolbox returned no AAC converter."));
        }
        let converter = Converter(handle);
        let mut bitrate = BITRATE;
        // SAFETY: The bit rate and maximum packet size are UInt32 properties.
        // The other selectors return an ASBD and AudioConverterPrimeInfo.
        let (actual, capacity, prime) = unsafe {
            check(
                AudioConverterSetProperty(
                    handle,
                    kAudioConverterEncodeBitRate,
                    size_of::<u32>() as u32,
                    NonNull::from(&mut bitrate).cast(),
                ),
                "bit rate setup",
            )?;
            (
                converter.get(kAudioConverterCurrentOutputStreamDescription, destination)?,
                converter.get(kAudioConverterPropertyMaximumOutputPacketSize, 0u32)?,
                converter.get(
                    kAudioConverterPrimeInfo,
                    AudioConverterPrimeInfo {
                        leadingFrames: 0,
                        trailingFrames: 0,
                    },
                )?,
            )
        };
        if actual.mFormatID != kAudioFormatMPEG4AAC
            || !matches!(actual.mFormatFlags, 0 | 2)
            || actual.mSampleRate != f64::from(SAMPLE_RATE)
            || actual.mChannelsPerFrame != 2
            || actual.mFramesPerPacket != FRAMES
            || !(1..=65_536).contains(&capacity)
        {
            return Err(invalid(
                "AudioToolbox did not negotiate 48 kHz stereo AAC-LC.",
            ));
        }
        Ok(Self {
            converter,
            state: State::new(prime.leadingFrames)?,
            bytes: vec![0; capacity as usize],
            leading: prime.leadingFrames,
            failed: false,
        })
    }

    pub fn leading_frames(&self) -> u32 {
        self.leading
    }

    pub fn padding_frames(&self) -> Option<u32> {
        self.state
            .drained
            .then(|| (self.state.next_pts - self.state.submitted) as u32)
    }

    fn fill(&mut self) -> io::Result<EncoderOutput> {
        if self.state.drained {
            return Ok(EncoderOutput::Drained);
        }
        let mut count = 1u32;
        let mut desc = AudioStreamPacketDescription {
            mStartOffset: 0,
            mVariableFramesInPacket: 0,
            mDataByteSize: 0,
        };
        let mut list = AudioBufferList {
            mNumberBuffers: 1,
            mBuffers: [AudioBuffer {
                mNumberChannels: 2,
                mDataByteSize: self.bytes.len() as u32,
                mData: self.bytes.as_mut_ptr().cast(),
            }],
        };
        // SAFETY: Request exactly one variable-size AAC unit. The buffer has
        // the negotiated maximum capacity. Input remains live for all calls.
        let status = unsafe {
            AudioConverterFillComplexBuffer(
                self.converter.0,
                Some(supply),
                ptr::from_mut(&mut self.state.input).cast(),
                NonNull::from(&mut count),
                NonNull::from(&mut list),
                &mut desc,
            )
        };
        if status != WAIT {
            check(status, "conversion")?;
        }
        if count == 0 {
            if status == WAIT && !self.state.input.draining && self.state.input.frames == 0 {
                return Ok(EncoderOutput::Pending);
            }
            self.state.complete()?;
            return Ok(EncoderOutput::Drained);
        }
        let used = list.mBuffers[0].mDataByteSize;
        if count != 1
            || list.mNumberBuffers != 1
            || desc.mStartOffset != 0
            || !matches!(desc.mVariableFramesInPacket, 0 | FRAMES)
            || desc.mDataByteSize != used
            || used as usize > self.bytes.len()
        {
            return Err(invalid("Malformed AudioToolbox AAC packet description."));
        }
        self.state
            .packet(&self.bytes[..used as usize])
            .map(EncoderOutput::Packet)
    }

    fn ready(&self) -> io::Result<()> {
        if self.failed {
            Err(invalid("AAC conversion already failed."))
        } else {
            Ok(())
        }
    }
}

impl Encoder for AacEncoder {
    type Error = io::Error;

    fn begin_drain(&mut self) -> io::Result<()> {
        self.ready()?;
        self.state.begin_drain()
    }

    fn poll_output(&mut self) -> io::Result<EncoderOutput> {
        self.ready()?;
        self.fill().inspect_err(|_| self.failed = true)
    }
}

impl AudioEncoder for AacEncoder {
    fn submit(&mut self, block: AudioBlock<'_>) -> io::Result<()> {
        self.ready()?;
        self.state.submit(block)
    }
}

#[test]
fn encode_unaligned_silent_blocks_and_drain_without_device_access() {
    use std::num::NonZeroU32;
    use studio_media::frame::{Layout, Timestamp};
    let mut encoder = AacEncoder::new().unwrap();
    let rate = NonZeroU32::new(SAMPLE_RATE).unwrap();
    let mut next = -i64::from(encoder.leading_frames());
    let mut input = 0;
    for i in 0..101 {
        let count = if i == 100 { 7 } else { 480 };
        let samples = [0.0; 960];
        encoder
            .submit(
                AudioBlock::new(
                    input,
                    Timestamp {
                        ticks: input as i64,
                        ticks_per_second: rate,
                    },
                    rate,
                    Layout::Stereo,
                    &samples[..count * 2],
                )
                .unwrap(),
            )
            .unwrap();
        input += count as u64;
        loop {
            match encoder.poll_output().unwrap() {
                EncoderOutput::Pending => break,
                EncoderOutput::Drained => panic!("unexpected end of input"),
                EncoderOutput::Packet(p) => {
                    assert_eq!(p.pts.ticks, next);
                    assert!(!p.payload.is_empty());
                    next += i64::from(FRAMES);
                }
            }
        }
    }
    encoder.begin_drain().unwrap();
    loop {
        match encoder.poll_output().unwrap() {
            EncoderOutput::Pending => panic!("unexpected shortage while draining"),
            EncoderOutput::Drained => break,
            EncoderOutput::Packet(p) => {
                assert_eq!(p.pts.ticks, next);
                next += i64::from(FRAMES);
            }
        }
    }
    assert_eq!(next, 48_007 + i64::from(encoder.padding_frames().unwrap()));
    assert!(matches!(
        encoder.poll_output().unwrap(),
        EncoderOutput::Drained
    ));
}
