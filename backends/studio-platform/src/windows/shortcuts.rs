//! Thread-scoped Win32 hotkey. The worker waits for just its message queue
//! and a stop event, independent of the picker and the UI event loop.
use std::{
    io,
    os::windows::io::{AsRawHandle, FromRawHandle, OwnedHandle},
    sync::Arc,
    thread,
};
use windows::Win32::{
    Foundation::{ERROR_HOTKEY_ALREADY_REGISTERED, HANDLE, WAIT_OBJECT_0},
    System::Threading::{CreateEventW, INFINITE, SetEvent},
    UI::{
        Input::KeyboardAndMouse::{
            MOD_CONTROL, MOD_NOREPEAT, MOD_SHIFT, RegisterHotKey, UnregisterHotKey, VK_F9,
        },
        WindowsAndMessaging::{
            MSG, MWMO_INPUTAVAILABLE, MsgWaitForMultipleObjectsEx, PM_REMOVE, PeekMessageW,
            QS_HOTKEY, QS_POSTMESSAGE, WM_HOTKEY, WM_QUIT,
        },
    },
};

pub use crate::shortcuts::Event;

const ID: i32 = 1;
const LABEL: &str = "Ctrl+Shift+F9";

pub struct Listener {
    stop: Arc<OwnedHandle>,
}

impl Listener {
    fn new() -> io::Result<Self> {
        // SAFETY: An unnamed, initially clear manual-reset event. Transfer
        // ownership of the returned handle exactly once and share its lifetime.
        let stop = unsafe {
            let handle = CreateEventW(None, true, false, None).map_err(io::Error::other)?;
            Arc::new(OwnedHandle::from_raw_handle(handle.0))
        };
        Ok(Self { stop })
    }

    pub fn listen(mut publish: impl FnMut(Event) + Send + 'static) -> io::Result<Self> {
        let listener = Self::new()?;
        let worker_stop = listener.stop.clone();
        thread::Builder::new()
            .name("recording-shortcut".into())
            .spawn(move || {
                if let Some(event) = run(&worker_stop, &mut publish) {
                    publish(event);
                }
            })?;
        Ok(listener)
    }
}

impl Drop for Listener {
    fn drop(&mut self) {
        // SAFETY: Our Arc and the worker's keep the handle open through the
        // wakeup. No thread ID can be reused and no UI thread join is needed.
        let _ = unsafe { SetEvent(HANDLE(self.stop.as_raw_handle())) };
    }
}

struct Registration;

impl Drop for Registration {
    fn drop(&mut self) {
        // SAFETY: This local guard is created only on the registering thread
        // after success and never leaves run(), including on callback panic.
        let _ = unsafe { UnregisterHotKey(None, ID) };
    }
}

fn run(stop: &OwnedHandle, publish: &mut impl FnMut(Event)) -> Option<Event> {
    // SAFETY: None binds this ID to the dedicated worker's message queue.
    // MOD_NOREPEAT suppresses repeated WM_HOTKEY messages while the key is held.
    if let Err(error) = unsafe {
        RegisterHotKey(
            None,
            ID,
            MOD_CONTROL | MOD_SHIFT | MOD_NOREPEAT,
            VK_F9.0.into(),
        )
    } {
        return Some(
            if error.code() == ERROR_HOTKEY_ALREADY_REGISTERED.to_hresult() {
                Event::InUse
            } else {
                Event::Unavailable
            },
        );
    }
    let _registration = Registration;
    publish(Event::Bound(LABEL.into()));
    wait(stop, publish)
}

fn wait(stop: &OwnedHandle, publish: &mut impl FnMut(Event)) -> Option<Event> {
    let handles = [HANDLE(stop.as_raw_handle())];
    loop {
        // SAFETY: The borrowed stop event outlives this wait. With one handle,
        // index zero signals shutdown, index one signals queued input.
        let ready = unsafe {
            MsgWaitForMultipleObjectsEx(
                Some(&handles),
                INFINITE,
                QS_HOTKEY | QS_POSTMESSAGE,
                MWMO_INPUTAVAILABLE,
            )
        };
        if ready == WAIT_OBJECT_0 {
            return None;
        }
        if ready.0 != WAIT_OBJECT_0.0 + 1 {
            return Some(Event::Unavailable);
        }
        let mut message = MSG::default();
        // SAFETY: The worker owns this queue and the output MSG. A wakeup
        // need not carry a message. Check shutdown again after each message.
        if unsafe { PeekMessageW(&mut message, None, 0, 0, PM_REMOVE) }.as_bool() {
            if message.message == WM_QUIT {
                return Some(Event::Closed);
            }
            if is_press(&message) {
                publish(Event::Pressed);
            }
        }
    }
}

fn is_press(message: &MSG) -> bool {
    let payload = message.lParam.0 as u32;
    message.message == WM_HOTKEY
        && message.hwnd.0.is_null()
        && message.wParam.0 == ID as usize
        && (payload >> 16) == u32::from(VK_F9.0)
        && (payload & 0xffff & !MOD_NOREPEAT.0) == (MOD_CONTROL | MOD_SHIFT).0
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{sync::mpsc, time::Duration};
    use windows::Win32::{
        Foundation::{HWND, LPARAM, WPARAM},
        System::Threading::GetCurrentThreadId,
        UI::WindowsAndMessaging::{PM_NOREMOVE, PostThreadMessageW},
    };

    const TIMEOUT: Duration = Duration::from_secs(5);
    const PAYLOAD: LPARAM = LPARAM((0x78 << 16) | 0x0006); // F9, Ctrl and Shift

    #[test]
    fn only_our_thread_hotkey_and_chord_match() {
        let msg = MSG {
            message: WM_HOTKEY,
            wParam: WPARAM(ID as usize),
            lParam: PAYLOAD,
            ..Default::default()
        };
        assert!(is_press(&msg));
        assert!(is_press(&MSG {
            lParam: LPARAM(PAYLOAD.0 | 0x4000),
            ..msg
        }));
        assert!(!is_press(&MSG {
            wParam: WPARAM(2),
            ..msg
        }));
        assert!(!is_press(&MSG {
            hwnd: HWND(std::ptr::dangling_mut()),
            ..msg
        }));
        assert!(!is_press(&MSG {
            message: WM_QUIT,
            ..msg
        }));
        for wrong in [0x00780002, 0x00780007, 0x00790006] {
            assert!(!is_press(&MSG {
                lParam: LPARAM(wrong),
                ..msg
            }));
        }
    }

    #[test]
    fn private_messages_and_stop_event_need_no_global_registration() {
        let listener = Listener::new().unwrap();
        let stop = listener.stop.clone();
        let (send, recv) = mpsc::channel();
        let worker = thread::spawn(move || {
            // SAFETY: Create only this test thread's queue and post plain values
            // to it. No global registration, keyboard input or external window.
            unsafe {
                let _ = PeekMessageW(&mut MSG::default(), None, 0, 0, PM_NOREMOVE);
                for id in [2, ID] {
                    PostThreadMessageW(
                        GetCurrentThreadId(),
                        WM_HOTKEY,
                        WPARAM(id as usize),
                        PAYLOAD,
                    )
                    .unwrap();
                }
            }
            let outcome = wait(&stop, &mut |event| send.send(Some(event)).unwrap());
            send.send(outcome).unwrap();
        });
        assert_eq!(recv.recv_timeout(TIMEOUT).unwrap(), Some(Event::Pressed));
        drop(listener);
        assert_eq!(recv.recv_timeout(TIMEOUT).unwrap(), None);
        worker.join().unwrap();
    }

    #[test]
    #[ignore = "Temporarily reserves Ctrl+Shift+F9 on an interactive Windows desktop"]
    fn register_conflict_and_release() {
        let listen = || {
            let (send, recv) = mpsc::channel();
            let listener = Listener::listen(move |event| {
                let _ = send.send(event);
            })
            .unwrap();
            let first = recv.recv_timeout(TIMEOUT).unwrap();
            (listener, recv, first)
        };
        let (owner, events, event) = listen();
        assert_eq!(event, Event::Bound(LABEL.into()));
        let (_other, _, event) = listen();
        assert_eq!(event, Event::InUse);
        drop(owner);
        assert_eq!(
            events.recv_timeout(TIMEOUT),
            Err(mpsc::RecvTimeoutError::Disconnected)
        );
        let (_next, _, event) = listen();
        assert_eq!(event, Event::Bound(LABEL.into()));
    }
}
