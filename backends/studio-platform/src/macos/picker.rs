//! Single-source picker. AppKit stays on the main thread. ScreenCaptureKit
//! can reply on another queue. Forward the approved filter through Foundation.
use super::{
    Source, SourceKind, image,
    probe::{Probe, Request},
};
use dispatch2::MainThreadBound;
use objc2::{
    AnyThread, DefinedClass, MainThreadMarker, Message, define_class, msg_send, rc::Retained,
    rc::autoreleasepool, runtime::ProtocolObject, sel,
};
use objc2_app_kit::{NSApplication, NSApplicationActivationPolicy, NSEventMask};
use objc2_foundation::{
    NSDate, NSDefaultRunLoopMode, NSError, NSObject, NSObjectNSThreadPerformAdditions,
    NSObjectProtocol,
};
use objc2_screen_capture_kit::{
    SCContentFilter, SCContentSharingPicker as Picker,
    SCContentSharingPickerConfiguration as Configuration, SCContentSharingPickerMode as Mode,
    SCContentSharingPickerObserver, SCShareableContentStyle as Style, SCStream,
};
use std::{cell::OnceCell, io, sync::Arc, time::Instant};

fn describe(filter: &SCContentFilter) -> io::Result<Source> {
    // SAFETY: A live filter supplied by the picker on macOS 14 or newer.
    let (style, size, scale) = unsafe {
        (
            filter.style(),
            filter.contentRect().size,
            filter.pointPixelScale(),
        )
    };
    let kind = match style {
        Style::Display => SourceKind::Display,
        Style::Window => SourceKind::Window,
        _ => {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "Select a single display or window.",
            ));
        }
    };
    Source::from_points(kind, size.width, size.height, scale)
}

struct ObserverState {
    probe: Arc<Probe>,
    filter: Option<MainThreadBound<OnceCell<Retained<SCContentFilter>>>>,
}

define_class!(
    // SAFETY: NSObject permits subclassing. The only ivar is thread safe.
    #[unsafe(super = NSObject)]
    #[ivars = ObserverState]
    struct RustStudioPickerObserver;

    unsafe impl NSObjectProtocol for RustStudioPickerObserver {}

    impl RustStudioPickerObserver {
        #[unsafe(method(rustStudioAcceptFilter:))]
        fn accept_filter(&self, filter: &SCContentFilter) {
            let Some(main) = MainThreadMarker::new() else { return };
            let state = self.ivars();
            let Some(slot) = &state.filter else { return };
            if slot.get(main).set(filter.retain()).is_err() {
                return;
            }
            if let Some((source, cursor)) = state.probe.selection(Instant::now(), describe(filter).map(Some)) {
                image::capture(filter, source, cursor, state.probe.clone());
            }
        }
    }

    // SAFETY: The signatures match SCContentSharingPickerObserver. Ignore
    // updates to existing streams. Foundation retains queued selector arguments.
    unsafe impl SCContentSharingPickerObserver for RustStudioPickerObserver {
        #[unsafe(method(contentSharingPicker:didCancelForStream:))]
        fn cancelled(&self, _picker: &Picker, stream: Option<&SCStream>) {
            if stream.is_none() {
                let _ = self.ivars().probe.selection(Instant::now(), Ok(None));
            }
        }

        #[unsafe(method(contentSharingPicker:didUpdateWithFilter:forStream:))]
        fn selected(&self, _picker: &Picker, filter: &SCContentFilter, stream: Option<&SCStream>) {
            if stream.is_none() {
                // SAFETY: This observer implements the selector above, whose
                // sole argument is precisely the granted filter. Never wait
                // for the main thread from a framework callback.
                unsafe {
                    self.performSelectorOnMainThread_withObject_waitUntilDone(
                        sel!(rustStudioAcceptFilter:), Some(filter), false
                    );
                }
            }
        }

        #[unsafe(method(contentSharingPickerStartDidFailWithError:))]
        fn failed(&self, error: &NSError) {
            let _ = self.ivars().probe.selection(Instant::now(), Err(io::Error::other(format!(
                "ScreenCaptureKit could not open the picker (code {}). Check the desktop session and retry.", error.code()
            ))));
        }
    }
);

impl RustStudioPickerObserver {
    fn new(probe: Arc<Probe>) -> Retained<Self> {
        let observer = Self::alloc().set_ivars(ObserverState {
            probe,
            filter: MainThreadMarker::new().map(|main| MainThreadBound::new(OnceCell::new(), main)),
        });
        // SAFETY: NSObject's designated initializer, with Rust ivars installed.
        unsafe { msg_send![super(observer), init] }
    }
}

/// Run once in a standalone CLI process. Cancellation returns no source.
/// This probe never enumerates titles or requests broad recording access.
pub fn pick_source() -> io::Result<Option<Source>> {
    Ok(choose(Request::Describe, false)?.map(|selection| selection.source))
}

/// Select one source and verify its first image. Only report metadata.
pub fn first_frame(cursor: bool) -> io::Result<Option<Source>> {
    Ok(choose(Request::Frame { cursor }, false)?.map(|selection| selection.source))
}

/// Only a standalone CLI owns AppKit event delivery. The Lite worker
/// yields to its own application's event loop without taking any events.
pub(super) fn wait() {
    let Some(main) = MainThreadMarker::new() else {
        std::thread::sleep(std::time::Duration::from_millis(10));
        return;
    };
    autoreleasepool(|_| {
        let app = NSApplication::sharedApplication(main);
        let until = NSDate::dateWithTimeIntervalSinceNow(0.02);
        // SAFETY: Foundation exports this immutable mode on all supported systems.
        let mode = unsafe { NSDefaultRunLoopMode };
        if let Some(event) = app.nextEventMatchingMask_untilDate_inMode_dequeue(
            NSEventMask::Any,
            Some(&until),
            mode,
            true,
        ) {
            app.sendEvent(&event);
        }
    });
}

struct Registration {
    picker: Retained<Picker>,
    original: Retained<Configuration>,
    observer: Retained<RustStudioPickerObserver>,
}

impl Drop for Registration {
    fn drop(&mut self) {
        // SAFETY: Registration is owned by MainThreadBound. Restore the
        // singleton even on cancellation, callback failure or timeout.
        unsafe {
            self.picker
                .removeObserver(ProtocolObject::from_ref(&*self.observer));
            self.picker.setActive(false);
            self.picker.setDefaultConfiguration(&self.original);
        }
    }
}

pub(super) struct Selection {
    pub source: Source,
    registration: MainThreadBound<Registration>,
}

impl Selection {
    pub fn filter(&self, main: MainThreadMarker) -> io::Result<&SCContentFilter> {
        self.registration
            .get(main)
            .observer
            .ivars()
            .filter
            .as_ref()
            .and_then(|slot| slot.get(main).get())
            .map(|filter| &**filter)
            .ok_or_else(|| io::Error::other("No approved screen filter."))
    }
}

/// Desktop callers need a running AppKit event loop. Do not wait for the
/// capture worker on that loop. The CLI owns the main thread itself.
pub(super) fn choose(request: Request, desktop: bool) -> io::Result<Option<Selection>> {
    if !objc2::available!(macos = 14.0) {
        return Err(io::Error::new(
            io::ErrorKind::Unsupported,
            "The system picker requires macOS 14 or newer.",
        ));
    }
    if desktop == MainThreadMarker::new().is_some() {
        return Err(io::Error::other(if desktop {
            "Start Lite source selection from the recording worker."
        } else {
            "Run the system picker on the main thread."
        }));
    }
    let probe = Arc::new(Probe::new(request, Instant::now()));
    let registration = dispatch2::run_on_main(|main| {
        autoreleasepool(|_| {
            if !desktop {
                let app = NSApplication::sharedApplication(main);
                app.setActivationPolicy(NSApplicationActivationPolicy::Accessory);
                app.finishLaunching();
                app.activate();
            }
            let observer = RustStudioPickerObserver::new(probe.clone());
            // SAFETY: Main thread, macOS 14+, one new stream. The singleton
            // copies the configuration and the registration owns its observer.
            unsafe {
                let picker = Picker::sharedPicker();
                if picker.isActive() {
                    return Err(io::Error::other("A content picker is already active."));
                }
                let original = picker.defaultConfiguration();
                let config = Configuration::new();
                config.setAllowedPickerModes(Mode::SingleDisplay | Mode::SingleWindow);
                config.setAllowsChangingSelectedContent(false);
                picker.setDefaultConfiguration(&config);
                picker.addObserver(ProtocolObject::from_ref(&*observer));
                picker.setActive(true);
                picker.present();
                Ok(MainThreadBound::new(
                    Registration {
                        picker,
                        original,
                        observer,
                    },
                    main,
                ))
            }
        })
    })?;
    loop {
        if let Some(reply) = probe.take(Instant::now()) {
            return reply.map(|source| {
                source.map(|source| Selection {
                    source,
                    registration,
                })
            });
        }
        wait();
    }
}

#[test]
fn objective_c_failure_callback_closes_the_probe_without_opening_a_picker() {
    if !objc2::available!(macos = 14.0) {
        return;
    }
    autoreleasepool(|_| {
        let probe = Arc::new(Probe::new(Request::Describe, Instant::now()));
        let observer = RustStudioPickerObserver::new(probe.clone());
        let listener: &ProtocolObject<dyn SCContentSharingPickerObserver> =
            ProtocolObject::from_ref(&*observer);
        // SAFETY: An empty userInfo dictionary and a synthetic error. Dispatch
        // through the Objective-C protocol rather than calling the Rust method.
        unsafe {
            let error = NSError::errorWithDomain_code_userInfo(
                objc2_foundation::ns_string!("RustStudioTest"),
                -123,
                None,
            );
            listener.contentSharingPickerStartDidFailWithError(&error);
        }
        let error = probe.take(Instant::now()).unwrap().unwrap_err();
        assert!(error.to_string().contains("code -123"));
        assert!(!error.to_string().contains("RustStudioTest"));
    });
}
