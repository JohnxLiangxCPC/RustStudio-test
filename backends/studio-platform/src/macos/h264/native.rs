//! One frame in flight. Complete it before returning the Annex B picture,
//! so the diagnostic can reject drops, reordering and deferred output.
use super::{EncodeTiming, LIMIT, Sample, Stream, invalid};
use block2::RcBlock;
use objc2_core_foundation::{CFBoolean, CFDictionary, CFNumber, CFRetained, CFString, CFType};
use objc2_core_media::*;
use objc2_core_video::*;
use objc2_video_toolbox::*;
use std::{
    io,
    ptr::{self, NonNull},
    sync::mpsc,
    time::{Duration, Instant},
};
use studio_media::codec::RecordingProfile;

fn check(status: i32, step: &str) -> io::Result<()> {
    if status == 0 {
        Ok(())
    } else {
        Err(io::Error::other(format!(
            "VideoToolbox {step} failed (OSStatus {status})."
        )))
    }
}

fn flag(key: &CFString) -> CFRetained<CFDictionary<CFString, CFBoolean>> {
    CFDictionary::from_slices(&[key], &[CFBoolean::new(true)])
}

struct Session(CFRetained<VTCompressionSession>);

impl Drop for Session {
    fn drop(&mut self) {
        // SAFETY: The session is exclusively owned, callbacks hold no references to it.
        unsafe { self.0.invalidate() }
    }
}

impl Session {
    fn set(&self, key: &CFString, value: &CFType) -> io::Result<()> {
        // SAFETY: Only used below for the documented boolean and number keys.
        check(
            unsafe { VTSessionSetProperty(&self.0, key, Some(value)) },
            &format!("set {key:?}"),
        )
    }

    fn prepare(
        profile: RecordingProfile,
        spec: &CFDictionary<CFString, CFBoolean>,
    ) -> io::Result<Self> {
        let mut raw = ptr::null_mut();
        // SAFETY: Output is a create-rule CF object. Encode calls supply their
        // own output blocks, so the session callback and context are null.
        let session = unsafe {
            let attrs = CFDictionary::<CFString, CFNumber>::from_slices(
                &[
                    kCVPixelBufferWidthKey,
                    kCVPixelBufferHeightKey,
                    kCVPixelBufferPixelFormatTypeKey,
                ],
                &[
                    &CFNumber::new_i32(profile.width() as i32),
                    &CFNumber::new_i32(profile.height() as i32),
                    &CFNumber::new_i32(kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange as i32),
                ],
            );
            check(
                VTCompressionSession::create(
                    None,
                    profile.width() as i32,
                    profile.height() as i32,
                    kCMVideoCodecType_H264,
                    Some(spec.as_opaque()),
                    Some(attrs.as_opaque()),
                    None,
                    None,
                    ptr::null_mut(),
                    NonNull::from(&mut raw),
                ),
                "create H.264 session",
            )?;
            Session(CFRetained::from_raw(
                NonNull::new(raw).ok_or_else(|| invalid("Missing H.264 session."))?,
            ))
        };
        // SAFETY: Apple defines the following properties as CFBoolean or CFNumber.
        unsafe {
            session.set(kVTCompressionPropertyKey_RealTime, CFBoolean::new(true))?;
            session.set(
                kVTCompressionPropertyKey_AllowFrameReordering,
                CFBoolean::new(false),
            )?;
            session.set(
                kVTCompressionPropertyKey_ExpectedFrameRate,
                &CFNumber::new_i32(30),
            )?;
            session.set(
                kVTCompressionPropertyKey_MaxKeyFrameInterval,
                &CFNumber::new_i32(30),
            )?;
            session.set(
                kVTCompressionPropertyKey_AverageBitRate,
                &CFNumber::new_i32(profile.video_bps() as i32),
            )?;
            check(session.0.prepare_to_encode_frames(), "prepare encoder")?;
        }
        Ok(session)
    }

    fn hardware(&self) -> io::Result<Option<bool>> {
        let mut raw: *mut CFType = ptr::null_mut();
        // SAFETY: CopyProperty transfers one retained CF object to the output slot.
        let value = unsafe {
            let status = VTSessionCopyProperty(
                &self.0,
                kVTCompressionPropertyKey_UsingHardwareAcceleratedVideoEncoder,
                None,
                ptr::from_mut(&mut raw).cast(),
            );
            if status == kVTPropertyNotSupportedErr {
                return Ok(None);
            }
            check(status, "query hardware acceleration")?;
            CFRetained::from_raw(
                NonNull::new(raw).ok_or_else(|| invalid("Missing hardware status."))?,
            )
        };
        value
            .downcast_ref::<CFBoolean>()
            .map(|value| Some(value.as_bool()))
            .ok_or_else(|| invalid("Invalid hardware status."))
    }
}

// Use the encoder's negotiated pool. CoreVideo only recycles a buffer
// after every owner (including an asynchronous encoder) has released it.
struct Inputs {
    pool: CFRetained<CVPixelBufferPool>,
    limits: CFRetained<CFDictionary<CFString, CFNumber>>,
}

impl Inputs {
    const MAX_BUFFERS: i32 = 3;

    fn new(session: &Session) -> io::Result<Self> {
        // SAFETY: The session is prepared and the binding retains its pool.
        let pool = unsafe { session.0.pixel_buffer_pool() }
            .ok_or_else(|| invalid("VideoToolbox did not provide an NV12 source pool."))?;
        // SAFETY: CoreVideo defines this key as a CFNumber of buffers.
        let key = unsafe { kCVPixelBufferPoolAllocationThresholdKey };
        let limits = CFDictionary::<CFString, CFNumber>::from_slices(
            &[key],
            &[&CFNumber::new_i32(Self::MAX_BUFFERS)],
        );
        Ok(Self { pool, limits })
    }

    fn acquire(&self) -> io::Result<CFRetained<CVPixelBuffer>> {
        let mut raw = ptr::null_mut();
        // SAFETY: The dictionary holds a numeric threshold and raw is a valid
        // out slot. Adopt the create-rule retain only after success.
        unsafe {
            let status = CVPixelBufferPool::create_pixel_buffer_with_aux_attributes(
                None,
                &self.pool,
                Some(self.limits.as_opaque()),
                NonNull::from(&mut raw),
            );
            if status == kCVReturnWouldExceedAllocationThreshold {
                return Err(io::Error::new(
                    io::ErrorKind::WouldBlock,
                    "VideoToolbox NV12 source pool is full.",
                ));
            }
            check(status, "acquire pooled NV12")?;
            Ok(CFRetained::from_raw(
                NonNull::new(raw).ok_or_else(|| invalid("Missing pooled pixel buffer."))?,
            ))
        }
    }
}

pub struct H264Encoder {
    session: Session,
    inputs: Inputs,
    profile: RecordingProfile,
    hardware: bool,
    stream: Stream,
    timing: EncodeTiming,
    failed: bool,
}

impl H264Encoder {
    pub fn new(profile: RecordingProfile, require_hardware: bool) -> io::Result<Self> {
        // SAFETY: These are the documented encoder specification keys.
        let enable = unsafe { kVTVideoEncoderSpecification_EnableHardwareAcceleratedVideoEncoder };
        let key = if require_hardware {
            // SAFETY: This key accepts a CFBoolean and implies Enable.
            unsafe { kVTVideoEncoderSpecification_RequireHardwareAcceleratedVideoEncoder }
        } else {
            enable
        };
        let session = Session::prepare(profile, &flag(key))?;
        let status = session.hardware()?;
        let (session, hardware) =
            super::confirm_acceleration(session, require_hardware, status, || {
                let disabled = CFDictionary::from_slices(&[enable], &[CFBoolean::new(false)]);
                Session::prepare(profile, &disabled)
            })?;
        let inputs = Inputs::new(&session)?;
        Ok(Self {
            session,
            inputs,
            profile,
            hardware,
            stream: Stream::default(),
            timing: EncodeTiming::default(),
            failed: false,
        })
    }

    pub fn hardware(&self) -> bool {
        self.hardware
    }

    pub fn timing(&self) -> EncodeTiming {
        self.timing
    }

    /// Submit one tightly packed video-range NV12 frame in presentation order.
    pub fn encode(&mut self, nv12: &[u8], force_idr: bool) -> io::Result<Vec<u8>> {
        if self.failed || self.timing.frames == u32::MAX {
            return Err(invalid("H.264 session unavailable."));
        }
        let start = Instant::now();
        let image = image(self.profile, nv12, &self.inputs)?;
        let prepared = Instant::now();
        let index = self.timing.frames;
        let profile = self.profile;
        let (tx, rx) = mpsc::sync_channel(1);
        let handler = RcBlock::new(
            move |status: i32, flags: VTEncodeInfoFlags, sample: *mut CMSampleBuffer| {
                let result = check(status, "output callback").and_then(|()| {
                    if flags.contains(VTEncodeInfoFlags::FrameDropped) {
                        return Err(invalid("VideoToolbox dropped a frame."));
                    }
                    // SAFETY: VideoToolbox guarantees a live sample for the duration
                    // of a successful callback. Only owned bytes leave the block.
                    let buffer = unsafe { sample.as_ref() }
                        .ok_or_else(|| invalid("Missing encoded sample."))?;
                    read(buffer, profile, index)
                });
                let _ = tx.try_send(result);
            },
        );
        self.failed = true;
        // SAFETY: The block captures only thread-safe owned values. VideoToolbox
        // retains the input and copies the block if the call is asynchronous.
        unsafe {
            let options = force_idr.then(|| flag(kVTEncodeFrameOptionKey_ForceKeyFrame));
            let mut flags = VTEncodeInfoFlags::empty();
            check(
                self.session.0.encode_frame_with_output_handler(
                    &image,
                    CMTime::new(i64::from(index), 30),
                    CMTime::new(1, 30),
                    options.as_ref().map(|d| d.as_opaque()),
                    &mut flags,
                    RcBlock::as_ptr(&handler),
                ),
                "encode frame",
            )?;
            if flags.contains(VTEncodeInfoFlags::FrameDropped) {
                return Err(invalid("H.264 submission dropped."));
            }
            check(
                self.session.0.complete_frames(kCMTimeInvalid),
                "complete frame",
            )?;
        }
        let sample = rx.recv_timeout(Duration::from_secs(3)).map_err(|_| {
            io::Error::new(io::ErrorKind::TimedOut, "Missing VideoToolbox output.")
        })??;
        let frame = self.stream.annex_b(sample, force_idr)?;
        self.timing.complete(
            nv12.len(),
            prepared.duration_since(start),
            prepared.elapsed(),
        );
        self.failed = false;
        Ok(frame)
    }

    pub fn finish(self) -> io::Result<u32> {
        if self.failed || self.timing.frames == 0 {
            return Err(invalid("Incomplete H.264 stream."));
        }
        // SAFETY: Invalid CMTime requests completion of every pending frame.
        check(
            unsafe { self.session.0.complete_frames(kCMTimeInvalid) },
            "drain encoder",
        )?;
        Ok(self.timing.frames)
    }
}

fn planes(profile: RecordingProfile, data: &[u8]) -> io::Result<(&[u8], &[u8])> {
    if data.len() != profile.nv12_bytes() {
        return Err(invalid("Incorrect NV12 frame size."));
    }
    Ok(data.split_at(profile.width() * profile.height()))
}

fn image(
    profile: RecordingProfile,
    data: &[u8],
    inputs: &Inputs,
) -> io::Result<CFRetained<CVPixelBuffer>> {
    let (luma, chroma) = planes(profile, data)?;
    let image = inputs.acquire()?;
    let (width, height) = (profile.width(), profile.height());
    if CVPixelBufferGetPixelFormatType(&image) != kCVPixelFormatType_420YpCbCr8BiPlanarVideoRange
        || CVPixelBufferGetWidth(&image) != width
        || CVPixelBufferGetHeight(&image) != height
        || CVPixelBufferGetPlaneCount(&image) != 2
    {
        return Err(invalid("Unexpected pooled NV12 format or dimensions."));
    }
    let flags = CVPixelBufferLockFlags::empty();
    // SAFETY: The pool handed out this writable buffer exclusively.
    check(
        unsafe { CVPixelBufferLockBaseAddress(&image, flags) },
        "lock NV12",
    )?;
    let result = (|| {
        for (plane, src) in [luma, chroma].into_iter().enumerate() {
            let base = CVPixelBufferGetBaseAddressOfPlane(&image, plane).cast::<u8>();
            let stride = CVPixelBufferGetBytesPerRowOfPlane(&image, plane);
            if base.is_null()
                || stride < width
                || CVPixelBufferGetWidthOfPlane(&image, plane) != width >> plane
                || CVPixelBufferGetHeightOfPlane(&image, plane) != src.len() / width
            {
                return Err(invalid("Invalid NV12 plane layout."));
            }
            for (i, row) in src.chunks_exact(width).enumerate() {
                // SAFETY: Exclusively locked plane, checked stride and row count.
                // The separate input slice never aliases the pixel buffer.
                unsafe { ptr::copy_nonoverlapping(row.as_ptr(), base.add(i * stride), width) }
            }
        }
        Ok(())
    })();
    // SAFETY: Match the successful lock, including on layout errors.
    check(
        unsafe { CVPixelBufferUnlockBaseAddress(&image, flags) },
        "unlock NV12",
    )?;
    result?;
    Ok(image)
}

fn matches_time(t: CMTime, index: u32) -> bool {
    t.flags.contains(CMTimeFlags::Valid)
        && !t.flags.intersects(CMTimeFlags::ImpliedValueFlagsMask)
        && t.epoch == 0
        && t.timescale > 0
        && i128::from(t.value) * 30 == i128::from(index) * i128::from(t.timescale)
}

fn read(buffer: &CMSampleBuffer, profile: RecordingProfile, index: u32) -> io::Result<Sample> {
    // SAFETY: A live callback sample. The retained format description keeps
    // parameter pointers valid until we copy them. Block data may be fragmented.
    unsafe {
        let dts = buffer.decode_time_stamp();
        if buffer.num_samples() != 1
            || !matches_time(buffer.presentation_time_stamp(), index)
            || (dts.flags.contains(CMTimeFlags::Valid) && !matches_time(dts, index))
            || !matches_time(buffer.duration(), 1)
        {
            return Err(invalid("Unexpected H.264 sample count or timing."));
        }
        let format = buffer
            .format_description()
            .ok_or_else(|| invalid("Missing H.264 format."))?;
        if format.media_sub_type() != kCMVideoCodecType_H264 {
            return Err(invalid("Expected H.264."));
        }
        let size = CMVideoFormatDescriptionGetDimensions(&format);
        if size.width != profile.width() as i32 || size.height != profile.height() as i32 {
            return Err(invalid("Unexpected H.264 dimensions."));
        }
        let mut length_size = 0;
        let mut sets = [Vec::new(), Vec::new()];
        for (i, set) in sets.iter_mut().enumerate() {
            let mut p = ptr::null();
            let (mut len, mut count) = (0, 0);
            check(
                CMVideoFormatDescriptionGetH264ParameterSetAtIndex(
                    &format,
                    i,
                    &mut p,
                    &mut len,
                    &mut count,
                    &mut length_size,
                ),
                "read SPS/PPS",
            )?;
            if count != 2 || p.is_null() || !(1..=65535).contains(&len) {
                return Err(invalid("Invalid SPS/PPS."));
            }
            *set = std::slice::from_raw_parts(p, len).to_vec();
        }
        let [sps, pps] = sets;
        let block = buffer
            .data_buffer()
            .ok_or_else(|| invalid("Missing AVC data."))?;
        let len = block.data_length();
        if !(1..=LIMIT).contains(&len) {
            return Err(invalid("Invalid AVC length."));
        }
        let mut data = vec![0u8; len];
        check(
            block.copy_data_bytes(0, len, NonNull::from(&mut data[0]).cast()),
            "copy AVC data",
        )?;
        Ok(Sample {
            sps,
            pps,
            length_size: length_size as usize,
            data,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn timestamps_are_exact_rationals_in_the_original_epoch() {
        let t = CMTime {
            value: 1600,
            timescale: 48000,
            flags: CMTimeFlags::Valid,
            epoch: 0,
        };
        assert!(matches_time(t, 1));
        assert!(!matches_time(t, 2));
        assert!(!matches_time(CMTime { value: 1599, ..t }, 1));
        assert!(!matches_time(CMTime { epoch: 1, ..t }, 1));
        assert!(!matches_time(
            CMTime {
                flags: CMTimeFlags::empty(),
                ..t
            },
            1
        ));
        assert!(!matches_time(
            CMTime {
                flags: t.flags | CMTimeFlags::Indefinite,
                ..t
            },
            1
        ));
    }

    #[test]
    fn rejects_mismatched_input_before_allocation() {
        let frame = vec![128; RecordingProfile::Hd30.nv12_bytes()];
        assert!(planes(RecordingProfile::FullHd30, &frame).is_err());
        assert!(planes(RecordingProfile::Hd30, &frame[1..]).is_err());
    }

    #[test]
    #[ignore = "requires native macOS VideoToolbox"]
    fn source_pool_stops_at_the_limit_and_recovers_on_release() {
        for profile in [RecordingProfile::Hd30, RecordingProfile::FullHd30] {
            let encoder = H264Encoder::new(profile, false).unwrap();
            let data = vec![128; profile.nv12_bytes()];
            let mut held: Vec<_> = (0..Inputs::MAX_BUFFERS)
                .map(|_| image(profile, &data, &encoder.inputs).unwrap())
                .collect();
            let error = encoder.inputs.acquire().expect_err("unbounded source pool");
            assert_eq!(error.kind(), io::ErrorKind::WouldBlock);
            held.pop();
            let again = image(profile, &data, &encoder.inputs).unwrap();
            assert!(held.iter().all(|other| !ptr::eq(&**other, &*again)));
        }
    }
}
