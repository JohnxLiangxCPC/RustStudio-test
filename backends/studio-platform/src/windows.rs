//! User-selected Windows Graphics Capture. The picker and its WinRT guard
//! stay on the calling thread for the entire lifetime of the session.

mod apartment;
pub mod audio;
pub mod encoder;
pub(crate) mod folder;
pub mod readback;
pub mod shortcuts;

use std::io;
use std::sync::{
    Arc,
    atomic::{AtomicBool, Ordering},
    mpsc::{self, Receiver},
};
use std::time::{Duration, Instant};
use windows::Foundation::TypedEventHandler;
use windows::Graphics::{
    Capture::{Direct3D11CaptureFrame, Direct3D11CaptureFramePool, GraphicsCaptureSession},
    DirectX::{Direct3D11::IDirect3DSurface, DirectXPixelFormat},
    SizeInt32,
};
use windows_capture::{
    d3d11::{create_d3d_device, create_direct3d_device},
    graphics_capture_picker::{
        Error as PickerError, GraphicsCapturePicker, PickedGraphicsCaptureItem,
    },
};

/// Display a failure when no GUI surface is available to render an error panel.
pub fn show_window_error(message: &str) {
    use windows::Win32::UI::WindowsAndMessaging::{MB_ICONERROR, MB_OK, MessageBoxW};
    use windows::core::{HSTRING, w};

    let text = HSTRING::from(message);
    // SAFETY: both strings are terminated and live through the synchronous call.
    // There may be no main window, so this message has no owner.
    unsafe {
        let _ = MessageBoxW(None, &text, w!("RustStudio Lite"), MB_OK | MB_ICONERROR);
    }
}

/// Return the texture to the pool on every path, including a full queue.
struct Lease(Direct3D11CaptureFrame, Instant);

impl Drop for Lease {
    fn drop(&mut self) {
        let _ = self.0.Close();
    }
}

pub struct Source {
    stopped: bool,
    session: GraphicsCaptureSession,
    pool: Direct3D11CaptureFramePool,
    size: SizeInt32,
    arrived: Option<i64>,
    closed: Option<i64>,
    lost: Arc<AtomicBool>,
    frames: Receiver<io::Result<Lease>>,
    selection: PickedGraphicsCaptureItem,
}

pub struct FrameInfo {
    /// Local receipt before the callback hands the texture to the worker.
    pub received: Instant,
    pub width: i32,
    pub height: i32,
    /// Monotonic system-relative timestamp in 100 ns units.
    pub ticks: i64,
}

impl Source {
    /// Cancellation returns None. Never fall back to a different window.
    pub fn pick(cursor: bool) -> io::Result<Option<Self>> {
        let selection = match GraphicsCapturePicker::pick_item() {
            Ok(Some(item)) => item,
            Ok(None) | Err(PickerError::Canceled) => return Ok(None),
            Err(error) => return Err(io::Error::other(error)),
        };
        if !GraphicsCaptureSession::IsSupported().map_err(io::Error::other)? {
            return Err(io::Error::new(
                io::ErrorKind::Unsupported,
                "Windows Graphics Capture unavailable",
            ));
        }
        let size = selection.item.Size().map_err(io::Error::other)?;
        if size.Width <= 0 || size.Height <= 0 {
            return Err(io::Error::other("the selected source has no drawable area"));
        }
        let (device, _) = create_d3d_device().map_err(io::Error::other)?;
        let device = create_direct3d_device(&device).map_err(io::Error::other)?;
        let pool = Direct3D11CaptureFramePool::CreateFreeThreaded(
            &device,
            DirectXPixelFormat::B8G8R8A8UIntNormalized,
            3,
            size,
        )
        .map_err(io::Error::other)?;
        let session = pool
            .CreateCaptureSession(&selection.item)
            .map_err(io::Error::other)?;
        let (sender, frames) = mpsc::sync_channel(1);
        let lost = Arc::new(AtomicBool::new(false));
        let mut source = Self {
            stopped: false,
            session,
            pool,
            size,
            arrived: None,
            closed: None,
            lost: lost.clone(),
            frames,
            selection,
        };
        source
            .session
            .SetIsCursorCaptureEnabled(cursor)
            .map_err(io::Error::other)?;
        let notify = sender.clone();
        source.closed = Some(
            source
                .selection
                .item
                .Closed(&TypedEventHandler::new(move |_, _| {
                    lost.store(true, Ordering::Release);
                    let _ = notify.try_send(Err(io::Error::other("selected source closed")));
                    Ok(())
                }))
                .map_err(io::Error::other)?,
        );
        source.arrived = Some(
            source
                .pool
                .FrameArrived(&TypedEventHandler::<Direct3D11CaptureFramePool, _>::new(
                    move |pool, _| {
                        if let Some(pool) = pool.as_ref() {
                            let frame = pool
                                .TryGetNextFrame()
                                .map(|frame| Lease(frame, Instant::now()))
                                .map_err(io::Error::other);
                            let _ = sender.try_send(frame);
                        }
                        Ok(())
                    },
                ))
                .map_err(io::Error::other)?,
        );
        source.session.StartCapture().map_err(io::Error::other)?;
        Ok(Some(source))
    }

    /// The consumer must finish GPU access within the callback. The pool
    /// texture is not a persistent copy and is never mapped into CPU memory.
    pub fn with_frame<T>(
        &mut self,
        timeout: Duration,
        consume: impl FnOnce(FrameInfo, &IDirect3DSurface) -> io::Result<T>,
    ) -> io::Result<T> {
        self.poll_frame(timeout, consume)?
            .ok_or_else(|| io::Error::new(io::ErrorKind::TimedOut, "no frame received"))
    }

    /// Only an empty wait returns None. Propagate native and consumer errors,
    /// including a timeout from a readback operation.
    pub fn poll_frame<T>(
        &mut self,
        timeout: Duration,
        consume: impl FnOnce(FrameInfo, &IDirect3DSurface) -> io::Result<T>,
    ) -> io::Result<Option<T>> {
        let Some(frame) = receive(&self.frames, timeout, &self.lost)? else {
            return Ok(None);
        };
        let size = frame.0.ContentSize().map_err(io::Error::other)?;
        if size != self.size {
            return Err(io::Error::other(
                "source size changed, rebuild capture pool",
            ));
        }
        let info = FrameInfo {
            received: frame.1,
            width: size.Width,
            height: size.Height,
            ticks: frame
                .0
                .SystemRelativeTime()
                .map_err(io::Error::other)?
                .Duration,
        };
        let surface = frame.0.Surface().map_err(io::Error::other)?;
        consume(info, &surface).map(Some)
    }

    /// Detach both handlers and close the pool even if session shutdown
    /// fails. A failed teardown cannot authorize another selection.
    pub fn shutdown(mut self) -> io::Result<()> {
        self.close()
    }

    fn close(&mut self) -> io::Result<()> {
        if std::mem::replace(&mut self.stopped, true) {
            return Ok(());
        }
        let arrived = self
            .arrived
            .take()
            .map_or(Ok(()), |token| self.pool.RemoveFrameArrived(token));
        let closed = self
            .closed
            .take()
            .map_or(Ok(()), |token| self.selection.item.RemoveClosed(token));
        let session = self.session.Close();
        // Discard late pictures, but do not hide a queued native fault.
        let pending = self.frames.try_iter().try_for_each(|frame| frame.map(drop));
        let pool = self.pool.Close();
        let checked = |operation: &str, result: windows::core::Result<()>| {
            result.map_err(|error| {
                io::Error::other(format!("Windows capture {operation} failed: {error}"))
            })
        };
        crate::after_capture_cleanup(
            Ok(()),
            [
                checked("frame handler removal", arrived),
                checked("close handler removal", closed),
                checked("session close", session),
                pending,
                checked("frame pool close", pool),
            ],
        )
    }
}

impl Drop for Source {
    fn drop(&mut self) {
        let _ = self.close();
    }
}

fn receive<T>(
    frames: &Receiver<io::Result<T>>,
    timeout: Duration,
    lost: &AtomicBool,
) -> io::Result<Option<T>> {
    let result = frames.recv_timeout(timeout);
    if lost.load(Ordering::Acquire) {
        return Err(io::Error::other("selected source closed"));
    }
    match result {
        Ok(frame) => frame.map(Some),
        Err(mpsc::RecvTimeoutError::Timeout) => Ok(None),
        Err(mpsc::RecvTimeoutError::Disconnected) => Err(io::Error::other("capture disconnected")),
    }
}

#[test]
fn capture_poll_only_skips_an_empty_live_channel() {
    let (tx, rx) = mpsc::sync_channel(1);
    let lost = AtomicBool::new(false);
    let poll = || receive(&rx, Duration::ZERO, &lost);
    assert_eq!(poll().unwrap(), None);
    tx.send(Ok(1)).unwrap();
    assert_eq!(poll().unwrap(), Some(1));
    tx.send(Err(io::ErrorKind::TimedOut.into())).unwrap();
    assert_eq!(poll().unwrap_err().kind(), io::ErrorKind::TimedOut);
    tx.send(Ok(2)).unwrap();
    lost.store(true, Ordering::Release);
    assert!(poll().unwrap_err().to_string().contains("closed"));
    assert!(poll().unwrap_err().to_string().contains("closed"));
    lost.store(false, Ordering::Release);
    drop(tx);
    assert!(poll().unwrap_err().to_string().contains("disconnected"));
}

/// Writable bytes for this user, respecting the volume's per-user quota.
pub fn available_space(directory: &std::path::Path) -> io::Result<u64> {
    use std::os::windows::ffi::OsStrExt;
    use windows::{Win32::Storage::FileSystem::GetDiskFreeSpaceExW, core::PCWSTR};

    let mut path: Vec<u16> = directory
        .canonicalize()?
        .as_os_str()
        .encode_wide()
        .collect();
    path.push(0);
    let mut available = 0;
    // SAFETY: the canonical directory is NUL-terminated and remains alive
    // with the output counter throughout the synchronous call.
    unsafe { GetDiskFreeSpaceExW(PCWSTR(path.as_ptr()), Some(&mut available), None, None) }
        .map_err(io::Error::other)?;
    Ok(available)
}
