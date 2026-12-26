//! Validate borrowed SCStreamOutput metadata. Only an explicit NV12 consumer
//! requests a read-only mapping of complete, accepted images.
use super::{
    Source,
    timeline::{Sample, SampleTime},
};
use objc2_core_foundation::{CFDictionary, CFNumber, CFType};
use objc2_core_media::{CMSampleBuffer, CMTime, CMTimeFlags};
use objc2_core_video::{
    CVPixelBufferGetHeight, CVPixelBufferGetPixelFormatType, CVPixelBufferGetWidth,
    kCVPixelFormatType_32BGRA,
};
use objc2_screen_capture_kit::{SCFrameStatus, SCStreamFrameInfoStatus};
use std::{io, ptr};

fn invalid(message: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

pub(super) fn stamp(time: CMTime) -> io::Result<SampleTime> {
    if !time.flags.contains(CMTimeFlags::Valid)
        || time.flags.intersects(CMTimeFlags::ImpliedValueFlagsMask)
    {
        return Err(invalid("Non-numeric Core Media timestamp."));
    }
    SampleTime::new(time.value, time.timescale, time.epoch)
}

impl Sample {
    /// Read a single ScreenCaptureKit sample without accessing its pixels.
    ///
    /// # Safety
    /// The buffer must be a live SCStream screen callback argument. Its
    /// attachments and image must remain unmodified during this call.
    pub(super) unsafe fn from_screen_buffer(
        buffer: &CMSampleBuffer,
        source: Source,
    ) -> io::Result<Self> {
        // SAFETY: The callback owns the sample for this scope. Request existing
        // attachments only. Core Media supplies one CFDictionary per sample.
        let attachments = unsafe {
            if !buffer.is_valid() {
                return Err(invalid("Invalid screen sample buffer."));
            }
            buffer.sample_attachments_array(false)
        }
        .ok_or_else(|| invalid("Missing screen frame attachments."))?;
        if attachments.count() != 1 {
            return Err(invalid("Expected one screen frame per sample buffer."));
        }
        // SAFETY: Index zero is in bounds. The dictionary remains alive in
        // attachments. The framework key is a toll-free bridged NSString and
        // its documented status value is an NSNumber. Verify both CF types.
        let status = unsafe {
            let dictionary = attachments
                .value_at_index(0)
                .cast::<CFType>()
                .as_ref()
                .and_then(CFType::downcast_ref::<CFDictionary>)
                .ok_or_else(|| invalid("Invalid screen frame attachments."))?;
            dictionary
                .value(ptr::from_ref(SCStreamFrameInfoStatus).cast())
                .cast::<CFType>()
                .as_ref()
                .and_then(CFType::downcast_ref::<CFNumber>)
                .and_then(CFNumber::as_i64)
                .and_then(|code| isize::try_from(code).ok())
                .ok_or_else(|| invalid("Missing or invalid screen frame status."))?
        };
        match SCFrameStatus(status) {
            SCFrameStatus::Idle => return Ok(Self::Idle),
            SCFrameStatus::Started => return Ok(Self::Started),
            SCFrameStatus::Blank => return Ok(Self::Blank),
            SCFrameStatus::Suspended => return Ok(Self::Suspended),
            SCFrameStatus::Stopped => return Ok(Self::Stopped),
            SCFrameStatus::Complete => {}
            _ => return Err(invalid("Unknown screen frame status.")),
        }
        // SAFETY: This is a complete screen sample. The retained Core Video
        // buffer is released here, before returning to the dispatch queue.
        let (time, image) = unsafe {
            if !buffer.data_is_ready() {
                return Err(invalid("Screen sample data is not ready."));
            }
            (
                stamp(buffer.presentation_time_stamp())?,
                buffer
                    .image_buffer()
                    .ok_or_else(|| invalid("Screen sample has no image."))?,
            )
        };
        if CVPixelBufferGetWidth(&image) != source.width as usize
            || CVPixelBufferGetHeight(&image) != source.height as usize
            || CVPixelBufferGetPixelFormatType(&image) != kCVPixelFormatType_32BGRA
        {
            return Err(invalid(
                "Screen buffer size or format changed. Select the source again.",
            ));
        }
        Ok(Self::Complete(time))
    }
}

#[test]
fn numeric_core_media_time_preserves_rounded_values_and_epochs() {
    let time = CMTime {
        value: -7,
        timescale: 600,
        epoch: 9,
        flags: CMTimeFlags::Valid | CMTimeFlags::HasBeenRounded,
    };
    let valid = stamp(time).unwrap();
    assert_eq!(
        (
            valid.pts.ticks,
            valid.pts.ticks_per_second.get(),
            valid.epoch
        ),
        (-7, 600, 9)
    );
    for flags in [
        CMTimeFlags::empty(),
        CMTimeFlags::Valid | CMTimeFlags::Indefinite,
        CMTimeFlags::Valid | CMTimeFlags::PositiveInfinity,
        CMTimeFlags::Valid | CMTimeFlags::NegativeInfinity,
    ] {
        assert!(stamp(CMTime { flags, ..time }).is_err());
    }
}

/// # Safety
/// The caller must hold the original, validated, immutable screen sample for
/// the entire copy. Core Video controls the lifetime of its locked storage.
pub(super) unsafe fn copy_screen(buffer: &CMSampleBuffer, output: &mut [u8]) -> io::Result<()> {
    // SAFETY: Reborrow the image of the same accepted callback sample.
    let image =
        unsafe { buffer.image_buffer() }.ok_or_else(|| invalid("Screen sample lost its image."))?;
    copy_bgra(&image, output)
}

fn copy_bgra(image: &objc2_core_video::CVPixelBuffer, output: &mut [u8]) -> io::Result<()> {
    use objc2_core_video::{
        CVPixelBufferGetBaseAddress, CVPixelBufferGetBytesPerRow, CVPixelBufferGetDataSize,
        CVPixelBufferIsPlanar, CVPixelBufferLockBaseAddress, CVPixelBufferLockFlags,
        CVPixelBufferUnlockBaseAddress,
    };
    if CVPixelBufferIsPlanar(image)
        || CVPixelBufferGetPixelFormatType(image) != kCVPixelFormatType_32BGRA
    {
        return Err(invalid("Expected packed BGRA pixels."));
    }
    let flags = CVPixelBufferLockFlags::ReadOnly;
    // SAFETY: A retained, immutable image is locked only for this copy.
    let status = unsafe { CVPixelBufferLockBaseAddress(image, flags) };
    if status != 0 {
        return Err(io::Error::other(format!(
            "Core Video read lock failed ({status})."
        )));
    }
    let base = CVPixelBufferGetBaseAddress(image).cast::<u8>();
    let result = if base.is_null() {
        Err(invalid("Screen buffer has no readable address."))
    } else {
        super::pixels::copy_rows(
            output,
            CVPixelBufferGetWidth(image),
            CVPixelBufferGetHeight(image),
            CVPixelBufferGetBytesPerRow(image),
            CVPixelBufferGetDataSize(image),
            |offset, len| {
                // SAFETY: copy_rows checked all visible ranges against the locked
                // allocation. No slice is formed over potentially uninitialized padding.
                unsafe { std::slice::from_raw_parts(base.add(offset), len) }
            },
        )
    };
    // SAFETY: Match the read-only lock on null base and layout errors as well.
    let status = unsafe { CVPixelBufferUnlockBaseAddress(image, flags) };
    result?;
    if status != 0 {
        return Err(io::Error::other(format!(
            "Core Video read unlock failed ({status})."
        )));
    }
    Ok(())
}

#[test]
fn locked_bgra_rows_round_trip_after_rejected_destination() {
    use objc2_core_foundation::CFRetained;
    use objc2_core_video::*;
    use std::ptr::NonNull;
    let mut raw = ptr::null_mut();
    let expected: [u8; 24] = std::array::from_fn(|i| i as u8);
    // SAFETY: Create-rule ownership, write exactly the visible span of
    // each row of this private test image, then release the write lock.
    let image = unsafe {
        assert_eq!(
            CVPixelBufferCreate(
                None,
                3,
                2,
                kCVPixelFormatType_32BGRA,
                None,
                NonNull::from(&mut raw)
            ),
            0
        );
        let image = CFRetained::from_raw(NonNull::new(raw).unwrap());
        let flags = CVPixelBufferLockFlags::empty();
        assert_eq!(CVPixelBufferLockBaseAddress(&image, flags), 0);
        let base = CVPixelBufferGetBaseAddress(&image).cast::<u8>();
        let stride = CVPixelBufferGetBytesPerRow(&image);
        assert!(!base.is_null() && stride >= 12);
        for (i, row) in expected.as_chunks::<12>().0.iter().enumerate() {
            ptr::copy_nonoverlapping(row.as_ptr(), base.add(i * stride), 12);
        }
        assert_eq!(CVPixelBufferUnlockBaseAddress(&image, flags), 0);
        image
    };
    assert!(copy_bgra(&image, &mut [0; 23]).is_err());
    let mut actual = [0; 24];
    copy_bgra(&image, &mut actual).unwrap();
    assert_eq!(actual, expected);
}
