use super::{Binding, HotKeyId, PRESSED, RELEASED, SIGNATURE};
use crate::shortcuts::Event;
use objc2::MainThreadMarker;
use std::{
    cell::{Cell, RefCell},
    ffi::{c_ulong, c_void},
    io,
    panic::{AssertUnwindSafe, catch_unwind},
    ptr::{self, null_mut},
    rc::Rc,
};

type Handle = *mut c_void;
const NOT_HANDLED: i32 = -9874;
const ALREADY_REGISTERED: i32 = -9878;
const F9: u32 = 0x65;
const CONTROL_SHIFT: u32 = (1 << 12) | (1 << 9);
const KEYBOARD: u32 = u32::from_be_bytes(*b"keyb");

#[repr(C, packed(2))]
struct EventType {
    class: u32,
    kind: u32,
}

// CarbonEvents.h and MacTypes.h. ItemCount and ByteCount are unsigned long.
#[link(name = "Carbon", kind = "framework")]
unsafe extern "C" {
    fn GetApplicationEventTarget() -> Handle;
    fn InstallEventHandler(
        target: Handle,
        callback: unsafe extern "C" fn(Handle, Handle, Handle) -> i32,
        count: c_ulong,
        types: *const EventType,
        context: Handle,
        installed: *mut Handle,
    ) -> i32;
    fn RemoveEventHandler(handler: Handle) -> i32;
    fn GetEventKind(event: Handle) -> u32;
    fn GetEventParameter(
        event: Handle,
        name: u32,
        requested: u32,
        actual: *mut u32,
        capacity: c_ulong,
        written: *mut c_ulong,
        data: Handle,
    ) -> i32;
    fn RegisterEventHotKey(
        code: u32,
        modifiers: u32,
        key: HotKeyId,
        target: Handle,
        options: u32,
        registered: *mut Handle,
    ) -> i32;
    fn UnregisterEventHotKey(registered: Handle) -> i32;
}

struct Active {
    binding: Binding,
    publish: Rc<dyn Fn(Event)>,
}

// No borrowed context pointer crosses the ABI. Late notifications have
// their old registration number and cannot toggle a replacement session.
thread_local! {
    static ACTIVE: RefCell<Option<Active>> = const { RefCell::new(None) };
    static LAST: Cell<u32> = const { Cell::new(0) };
}

fn notify(key: HotKeyId, kind: u32) -> i32 {
    let Some(publish) = ACTIVE.with_borrow_mut(|slot| {
        let active = slot.as_mut()?;
        let pressed = active.binding.receive(key, kind)?;
        Some(pressed.then(|| active.publish.clone()))
    }) else {
        return NOT_HANDLED;
    };
    if let Some(publish) = publish {
        publish(Event::Pressed);
    }
    0
}

unsafe extern "C" fn handle(_: Handle, event: Handle, _: Handle) -> i32 {
    let mut key = HotKeyId::default();
    let mut written = 0;
    let size = size_of::<HotKeyId>() as c_ulong;
    // SAFETY: Carbon lends a keyboard event for this call. Request exactly
    // one EventHotKeyID and require the entire structure before using it.
    let result = unsafe {
        GetEventParameter(
            event,
            u32::from_be_bytes(*b"----"),
            u32::from_be_bytes(*b"hkid"),
            null_mut(),
            size,
            &mut written,
            ptr::from_mut(&mut key).cast(),
        )
    };
    if result != 0 || written != size {
        return NOT_HANDLED;
    }
    // SAFETY: The event is still live and never retained.
    let kind = unsafe { GetEventKind(event) };
    catch_unwind(AssertUnwindSafe(|| notify(key, kind))).unwrap_or(NOT_HANDLED)
}

pub struct Listener {
    _main: MainThreadMarker,
    number: u32,
    handler: Handle,
    key: Handle,
}

impl Listener {
    pub fn listen(publish: impl Fn(Event) + 'static) -> io::Result<Self> {
        let main = MainThreadMarker::new()
            .ok_or_else(|| io::Error::other("Register shortcuts on the AppKit thread."))?;
        let number = LAST
            .get()
            .checked_add(1)
            .ok_or_else(|| io::Error::other("Shortcut IDs exhausted."))?;
        LAST.set(number);
        let mut listener = Self {
            _main: main,
            number,
            handler: null_mut(),
            key: null_mut(),
        };
        if ACTIVE.with_borrow(Option::is_some) {
            publish(Event::InUse);
            return Ok(listener);
        }
        let types = [PRESSED, RELEASED].map(|kind| EventType {
            class: KEYBOARD,
            kind,
        });
        let mut handler = null_mut();
        // SAFETY: AppKit is running on this thread. The callback is static,
        // the event list is copied and the context is deliberately empty.
        let target = unsafe { GetApplicationEventTarget() };
        if target.is_null()
            || unsafe {
                InstallEventHandler(
                    target,
                    handle,
                    types.len() as c_ulong,
                    types.as_ptr(),
                    null_mut(),
                    &mut handler,
                )
            } != 0
            || handler.is_null()
        {
            return Err(io::Error::other("Could not install the hotkey handler."));
        }
        listener.handler = handler;
        let mut key = null_mut();
        // SAFETY: Same live application target. Ask for exclusive delivery
        // of this chord and retain only the successful registration handle.
        let result = unsafe {
            RegisterEventHotKey(
                F9,
                CONTROL_SHIFT,
                HotKeyId {
                    signature: SIGNATURE,
                    number,
                },
                target,
                1,
                &mut key,
            )
        };
        if result == ALREADY_REGISTERED {
            listener.release();
            publish(Event::InUse);
            return Ok(listener);
        }
        if result != 0 || key.is_null() {
            return Err(io::Error::other("Could not register Control+Shift+F9."));
        }
        listener.key = key;
        let publish: Rc<dyn Fn(Event)> = Rc::new(publish);
        ACTIVE.set(Some(Active {
            binding: Binding {
                number,
                held: false,
            },
            publish: publish.clone(),
        }));
        publish(Event::Bound("Ctrl+Shift+F9".into()));
        Ok(listener)
    }

    fn release(&mut self) {
        if ACTIVE.with_borrow(|a| a.as_ref().is_some_and(|v| v.binding.number == self.number)) {
            ACTIVE.set(None);
        }
        // SAFETY: Main-thread owned handles are removed once, in reverse
        // order. The callback cannot access a dropped listener.
        unsafe {
            if !self.key.is_null() {
                UnregisterEventHotKey(self.key);
                self.key = null_mut();
            }
            if !self.handler.is_null() {
                RemoveEventHandler(self.handler);
                self.handler = null_mut();
            }
        }
    }
}

impl Drop for Listener {
    fn drop(&mut self) {
        self.release();
    }
}

#[test]
fn synthetic_notifications_do_not_require_keyboard_access() {
    let count = Rc::new(Cell::new(0));
    let key = HotKeyId {
        signature: SIGNATURE,
        number: 17,
    };
    for number in [17, 18] {
        let calls = count.clone();
        ACTIVE.set(Some(Active {
            binding: Binding {
                number,
                held: false,
            },
            publish: Rc::new(move |event| {
                assert_eq!(event, Event::Pressed);
                assert!(ACTIVE.with_borrow(Option::is_some));
                calls.set(calls.get() + 1);
            }),
        }));
        for kind in [PRESSED, PRESSED, RELEASED, PRESSED] {
            assert_eq!(
                notify(key, kind),
                if number == 17 { 0 } else { NOT_HANDLED }
            );
        }
        ACTIVE.set(None);
        assert_eq!(notify(key, PRESSED), NOT_HANDLED);
        assert_eq!(count.get(), 2);
    }
}
