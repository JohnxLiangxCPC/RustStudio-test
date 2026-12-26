//! Shared Core Audio microphone queue. Audio Queue Services owns all
//! input memory. Copy bounded PCM before returning input buffers.
mod device;
use super::{
    MicrophonePin, check_microphone_access,
    microphone::{MAX_SAMPLES, MicrophoneReport, Monitor, Reading},
    microphone_access::native::require_usage,
    microphone_pin::Route,
};
use block2::RcBlock;
use dispatch2::DispatchQueue;
use objc2_audio_toolbox::{
    AudioQueueAllocateBuffer, AudioQueueBufferRef, AudioQueueDispose, AudioQueueEnqueueBuffer,
    AudioQueueNewInputWithDispatchQueue, AudioQueueRef, AudioQueueStart, AudioQueueStop,
};
use objc2_core_audio_types::{
    AudioStreamBasicDescription, AudioStreamPacketDescription, AudioTimeStamp, AudioTimeStampFlags,
    kAudioFormatFlagIsFloat, kAudioFormatFlagIsPacked, kAudioFormatLinearPCM,
};
use std::{
    io,
    ptr::{self, NonNull},
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
        mpsc::{Receiver, RecvTimeoutError, sync_channel},
    },
    time::{Duration, Instant},
};
use studio_media::SAMPLE_RATE;

const BYTES: u32 = size_of::<f32>() as u32;
const CAPACITY: u32 = MAX_SAMPLES as u32 * BYTES;

fn format() -> AudioStreamBasicDescription {
    AudioStreamBasicDescription {
        mSampleRate: f64::from(SAMPLE_RATE),
        mFormatID: kAudioFormatLinearPCM,
        mFormatFlags: kAudioFormatFlagIsFloat | kAudioFormatFlagIsPacked,
        mBytesPerPacket: BYTES,
        mFramesPerPacket: 1,
        mBytesPerFrame: BYTES,
        mChannelsPerFrame: 1,
        mBitsPerChannel: 32,
        mReserved: 0,
    }
}

fn check(code: i32, action: &str) -> io::Result<()> {
    if code == 0 {
        Ok(())
    } else {
        Err(io::Error::other(format!(
            "Core Audio could not {action} (code {code}). Check the default microphone and 48 kHz input support."
        )))
    }
}

/// # Safety
/// The buffer and its PCM must be live and owned by the input callback until
/// this call returns. The queue format must be the one specified above.
unsafe fn read(
    buffer: AudioQueueBufferRef,
    time: &AudioTimeStamp,
    copy: &mut [f32; MAX_SAMPLES],
) -> io::Result<(Reading, usize)> {
    if !time.mFlags.contains(AudioTimeStampFlags::SampleTimeValid) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "Missing microphone sample time.",
        ));
    }
    // SAFETY: Borrow only for the duration of this callback.
    let buffer =
        unsafe { buffer.as_ref() }.ok_or_else(|| io::Error::other("Missing microphone buffer."))?;
    let size = buffer.mAudioDataByteSize;
    let data = buffer.mAudioData.cast::<f32>().as_ptr();
    if size == 0
        || size > CAPACITY
        || size > buffer.mAudioDataBytesCapacity
        || !size.is_multiple_of(BYTES)
        || !data.is_aligned()
    {
        return Err(io::Error::new(
            io::ErrorKind::InvalidData,
            "Invalid microphone buffer layout.",
        ));
    }
    // SAFETY: Only initialized, aligned whole samples inside the queue's
    // declared allocation. The slice dies before the buffer is re-enqueued.
    let samples = unsafe { std::slice::from_raw_parts(data, (size / BYTES) as usize) };
    let reading = Reading::measure(time.mSampleTime, samples)?;
    copy[..samples.len()].copy_from_slice(samples);
    Ok((reading, samples.len()))
}

fn collect(
    duration: Duration,
    rx: &Receiver<io::Result<Reading>>,
    overflow: &AtomicBool,
) -> io::Result<MicrophoneReport> {
    let mut meter = Monitor::new(Instant::now(), duration);
    loop {
        let input =
            match rx.recv_timeout(meter.deadline().saturating_duration_since(Instant::now())) {
                Ok(result) => Some(result),
                Err(RecvTimeoutError::Timeout) => None,
                Err(RecvTimeoutError::Disconnected) => {
                    return Err(io::Error::other("Microphone callback disconnected."));
                }
            };
        if overflow.load(Ordering::Acquire) {
            return Err(io::Error::other(
                "Microphone measurements exceeded the bounded queue.",
            ));
        }
        if let Some(report) = meter.observe(Instant::now(), input)? {
            return Ok(report);
        }
    }
}

/// Check the default input only after the user granted microphone access.
/// No screen, playback capture, permission prompt or file output.
pub fn probe_microphone(seconds: u32) -> io::Result<MicrophoneReport> {
    if !(1..=28_800).contains(&seconds) {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "Expected 1 to 28800 seconds.",
        ));
    }
    let (tx, rx) = sync_channel(8);
    let overflow = Arc::new(AtomicBool::new(false));
    let failed = overflow.clone();
    with_input(
        None,
        move |result, _, _| {
            if tx.try_send(result).is_err() {
                failed.store(true, Ordering::Release);
            }
        },
        || collect(Duration::from_secs(u64::from(seconds)), &rx, &overflow),
    )
}

/// Run an observation with the selected microphone open. Host ticks are
/// optional and carry a different origin from the local sample counter.
pub(super) fn with_input<T>(
    pin: Option<&MicrophonePin>,
    receive: impl Fn(io::Result<Reading>, Option<u64>, &[f32]) + Send + Sync + 'static,
    observe: impl FnOnce() -> io::Result<T>,
) -> io::Result<T> {
    check_microphone_access(false)?;
    objc2::rc::autoreleasepool(|_| require_usage())?;
    let queue = DispatchQueue::new("RustStudio.microphone", None);
    let closing = Arc::new(AtomicBool::new(false));
    let closed = closing.clone();
    let route = pin.map(|_| Arc::new(Route::default()));
    let observed = route.clone();
    let callback = RcBlock::new(
        move |aq: AudioQueueRef,
              buffer: AudioQueueBufferRef,
              time: NonNull<AudioTimeStamp>,
              _: u32,
              _: *const AudioStreamPacketDescription| {
            if closed.load(Ordering::Acquire) {
                return;
            }
            // SAFETY: This block is used only on the serial queue below. Core Audio
            // lends the timestamp and filled buffer until re-enqueue or return.
            let time = unsafe { time.as_ref() };
            let host = time
                .mFlags
                .contains(AudioTimeStampFlags::HostTimeValid)
                .then_some(time.mHostTime);
            let mut pcm = [0.0; MAX_SAMPLES];
            // SAFETY: Read the borrowed buffer before returning it to this queue.
            let result = unsafe { read(buffer, time, &mut pcm) }.and_then(|reading| {
                // SAFETY: Same queue and buffer, constant-size PCM needs no packet descriptions.
                check(
                    unsafe { AudioQueueEnqueueBuffer(aq, buffer, 0, ptr::null()) },
                    "return a microphone buffer",
                )?;
                Ok(reading)
            });
            // Reject the whole buffer if a route change was reported
            // during the copy. Never read device properties on this queue.
            if let Some(route) = &observed
                && let Err(error) = route.check()
            {
                receive(Err(error), host, &[]);
                return;
            }
            match result {
                Ok((reading, len)) => receive(Ok(reading), host, &pcm[..len]),
                Err(error) => receive(Err(error), host, &[]),
            }
        },
    );

    let mut input = ptr::null_mut();
    let mut config = format();
    // SAFETY: Output storage and format are live. Keep the block and serial
    // queue alive until synchronous disposal on this non-callback thread.
    check(
        unsafe {
            AudioQueueNewInputWithDispatchQueue(
                NonNull::from(&mut input),
                NonNull::from(&mut config),
                0,
                &queue,
                RcBlock::as_ptr(&callback),
            )
        },
        "create microphone input",
    )?;
    if input.is_null() {
        return Err(io::Error::other("Missing Core Audio input queue."));
    }

    // All exits after creation dispose the queue, including partial setup.
    let mut started = false;
    let mut listener = None;
    let result = (|| {
        if let (Some(pin), Some(route)) = (pin, &route) {
            // SAFETY: This queue has not started. The listener remains live
            // through disposal, including after failed selection or readback.
            unsafe { device::Listener::install(input, pin, route, &mut listener) }?;
            route.check()?;
        }
        for _ in 0..3 {
            let mut buffer = ptr::null_mut();
            // SAFETY: The queue owns each successful allocation until disposal.
            check(
                unsafe { AudioQueueAllocateBuffer(input, CAPACITY, NonNull::from(&mut buffer)) },
                "allocate a microphone buffer",
            )?;
            if buffer.is_null() {
                return Err(io::Error::other("Missing allocated microphone buffer."));
            }
            // SAFETY: This new buffer belongs to input. No packet descriptions for PCM.
            check(
                unsafe { AudioQueueEnqueueBuffer(input, buffer, 0, ptr::null()) },
                "prime microphone input",
            )?;
        }
        // SAFETY: Valid primed queue, null timestamp requests immediate start.
        check(
            unsafe { AudioQueueStart(input, ptr::null()) },
            "start microphone input",
        )?;
        started = true;
        observe()
    })();
    // Serialize the last possible re-enqueue before starting shutdown.
    // Callbacks issued by stop or disposal will leave their buffers alone.
    queue.exec_sync(move || closing.store(true, Ordering::Release));
    // A route loss without another buffer must also veto automatic recovery.
    let unchanged = route
        .as_deref()
        .map_or(Ok(()), |route| route.final_check(&result));
    // SAFETY: Stop and dispose synchronously, outside the callback. Attempt
    // disposal even on stop failure and propagate the earliest error.
    let stop = if started {
        check(
            unsafe { AudioQueueStop(input, true) },
            "stop microphone input",
        )
    } else {
        Ok(())
    };
    let disposed = check(
        unsafe { AudioQueueDispose(input, true) },
        "dispose microphone input",
    );
    if disposed.is_ok()
        && let Some(listener) = listener
    {
        // SAFETY: Immediate synchronous disposal has completed.
        unsafe { listener.disposed() };
    }
    crate::after_capture_cleanup(
        result,
        [unchanged, stop, disposed, check_microphone_access(false)],
    )
}

#[test]
fn input_buffer_requires_a_valid_clock_and_bounded_whole_samples() {
    use objc2_audio_toolbox::AudioQueueBuffer;
    let mut pcm = [0.25_f32, -0.5];
    let mut buffer = AudioQueueBuffer {
        mAudioDataBytesCapacity: size_of_val(&pcm) as u32,
        mAudioData: NonNull::from(&mut pcm).cast(),
        mAudioDataByteSize: size_of_val(&pcm) as u32,
        mUserData: ptr::null_mut(),
        mPacketDescriptionCapacity: 0,
        mPacketDescriptions: ptr::null(),
        mPacketDescriptionCount: 0,
    };
    // SAFETY: All timestamp fields are numeric or transparent numeric wrappers.
    let mut time: AudioTimeStamp = unsafe { std::mem::zeroed() };
    let mut copy = [0.0; MAX_SAMPLES];
    // SAFETY: Test storage stays live. Invalid byte sizes must fail before slicing.
    unsafe {
        assert!(read(&mut buffer, &time, &mut copy).is_err());
        time.mFlags = AudioTimeStampFlags::SampleTimeValid;
        let (_, len) = read(&mut buffer, &time, &mut copy).unwrap();
        assert_eq!(&copy[..len], &[0.25, -0.5]);
        for size in [0, 3, 12, CAPACITY + 4] {
            buffer.mAudioDataByteSize = size;
            assert!(read(&mut buffer, &time, &mut copy).is_err());
        }
    }
}

#[test]
fn queue_failure_does_not_report_a_successful_measurement() {
    let (tx, rx) = sync_channel(1);
    tx.try_send(Reading::measure(0.0, &[0.0])).unwrap();
    assert!(collect(Duration::from_secs(1), &rx, &AtomicBool::new(true)).is_err());
    drop(tx);
    assert!(collect(Duration::from_secs(1), &rx, &AtomicBool::new(false)).is_err());
}
