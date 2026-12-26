//! All device selection happens on the owning driver before queue start.
use super::{AudioQueueRef, MicrophonePin, Route};
use objc2_audio_toolbox::{
    AudioQueueAddPropertyListener, AudioQueueGetProperty, AudioQueuePropertyID,
    AudioQueueSetProperty, kAudioQueueErr_InvalidDevice,
    kAudioQueueProperty_CurrentDevice as DEVICE,
};
use objc2_core_foundation::{CFRetained, CFString};
use std::{
    ffi::c_void,
    io,
    ptr::{self, NonNull},
    sync::Arc,
};

fn check(status: i32) -> io::Result<()> {
    if status == 0 {
        Ok(())
    } else {
        // kAudioHardwareBadDeviceError from AudioHardware.h is '!dev'.
        let kind =
            if status == kAudioQueueErr_InvalidDevice || status == i32::from_be_bytes(*b"!dev") {
                io::ErrorKind::NotFound
            } else {
                io::ErrorKind::Other
            };
        Err(io::Error::new(
            kind,
            format!(
                "Core Audio cannot verify the fixed microphone (code {status}). Check the original input."
            ),
        ))
    }
}

#[test]
fn only_bad_device_status_is_classified_as_missing() {
    use objc2_audio_toolbox::kAudioQueueErr_Permissions;
    for status in [kAudioQueueErr_InvalidDevice, i32::from_be_bytes(*b"!dev")] {
        let error = check(status).unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::NotFound);
        assert!(error.to_string().contains(&status.to_string()));
    }
    assert_ne!(
        check(kAudioQueueErr_Permissions).unwrap_err().kind(),
        io::ErrorKind::NotFound
    );
}

const UID_SIZE: u32 = size_of::<*const CFString>() as u32;

fn current(queue: AudioQueueRef) -> io::Result<String> {
    let mut uid: *const CFString = ptr::null();
    let mut size = UID_SIZE;
    // SAFETY: The queue is live and CurrentDevice is a CFStringRef. The
    // output slot and byte count are writable throughout this synchronous call.
    check(unsafe {
        AudioQueueGetProperty(
            queue,
            DEVICE,
            NonNull::from(&mut uid).cast(),
            NonNull::from(&mut size),
        )
    })?;
    if size != UID_SIZE || uid.is_null() {
        return Err(io::Error::other("Missing Core Audio microphone identity."));
    }
    // SAFETY: Copy the Get property immediately, before changing the queue.
    // No borrowed Core Foundation reference escapes to a later attempt.
    let uid = unsafe { &*uid };
    let value = uid.to_string();
    if &*CFString::from_str(&value) != uid {
        return Err(io::Error::other("Invalid Core Audio microphone identity."));
    }
    Ok(value)
}

unsafe extern "C-unwind" fn changed(data: *mut c_void, _: AudioQueueRef, _: AudioQueuePropertyID) {
    // SAFETY: The listener holds a strong count until synchronous disposal.
    unsafe { &*data.cast::<Route>() }.invalidate();
}

/// The queue owns the callback registration. Keep its data alive even on an
/// unwinding driver or a failed disposal, when callbacks may still arrive.
pub(super) struct Listener(*const Route);

impl Listener {
    /// SAFETY: The caller owns a live, stopped input queue and will release
    /// this listener only after that same queue is synchronously disposed.
    pub(super) unsafe fn install(
        queue: AudioQueueRef,
        pin: &MicrophonePin,
        route: &Arc<Route>,
        listener: &mut Option<Self>,
    ) -> io::Result<()> {
        pin.apply(
            || current(queue),
            |uid| {
                let value = CFString::from_str(uid);
                let mut raw = CFRetained::as_ptr(&value).as_ptr();
                // SAFETY: Supply a pointer to a CFStringRef, not its string data.
                // Both the slot and the immutable string outlive the property call.
                check(unsafe {
                    AudioQueueSetProperty(queue, DEVICE, NonNull::from(&mut raw).cast(), UID_SIZE)
                })?;
                // Observe changes before reading the effective identity back.
                let data = Arc::into_raw(route.clone());
                // SAFETY: The callback accepts exactly this retained Route pointer.
                let status = unsafe {
                    AudioQueueAddPropertyListener(
                        queue,
                        DEVICE,
                        Some(changed),
                        data.cast_mut().cast(),
                    )
                };
                if status != 0 {
                    // SAFETY: No listener was installed, so reclaim its count now.
                    unsafe { drop(Arc::from_raw(data)) };
                    return check(status);
                }
                *listener = Some(Self(data));
                Ok(())
            },
        )
    }

    /// SAFETY: Synchronous disposal must have removed the registration.
    pub(super) unsafe fn disposed(self) {
        // SAFETY: Reclaim exactly the count installed above.
        unsafe { drop(Arc::from_raw(self.0)) };
    }
}
