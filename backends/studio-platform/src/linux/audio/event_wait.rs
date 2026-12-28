//! Observe the event wait inside an opt-in audio dispatch trace.
//! This loop is owned and iterated only by the audio worker.
use pipewire::{main_loop::MainLoopRc, spa::sys};
use std::{
    cell::{Cell, UnsafeCell},
    ffi::c_void,
    rc::Rc,
    time::{Duration, Instant},
};

/// Elapsed and calling-thread CPU nanoseconds before, inside and after
/// the SPA wait, ending at the first audio callback on either input or
/// the post-poll reading when neither input entered a callback.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct NativePollPhases {
    pub wall_ns: [u32; 3],
    pub cpu_ns: Option<[u32; 3]>,
    /// CPU between the two SPA hooks even if a short outer phase is
    /// too close to clock resolution to report a complete partition.
    pub wait_cpu_ns: Option<u32>,
}

#[derive(Clone, Copy)]
struct Stamp {
    at: Instant,
    cpu: Option<Duration>,
}

impl Stamp {
    fn now() -> Self {
        let cpu = crate::schedstat::thread_cpu();
        Self {
            at: Instant::now(),
            cpu,
        }
    }
}

#[derive(Clone, Copy)]
enum Wait {
    Empty,
    Waiting(Stamp),
    Returned(Stamp, Stamp),
    Ambiguous,
}

impl Wait {
    fn phases(self, start: Stamp, callback: Stamp) -> Option<NativePollPhases> {
        let Self::Returned(before, after) = self else {
            return None;
        };
        // Keep the per-packet trace small. Never clamp long intervals.
        let ns = |elapsed: Duration| u32::try_from(elapsed.as_nanos()).ok();
        let wall_ns = [
            ns(before.at.checked_duration_since(start.at)?)?,
            ns(after.at.checked_duration_since(before.at)?)?,
            ns(callback.at.checked_duration_since(after.at)?)?,
        ];
        // CPU and wall clocks are sampled separately. Even a tiny phase
        // can straddle a clock read. Preserve the wall split in that case.
        let wait_cpu_ns = (|| {
            let (left, right) = (before.cpu?, after.cpu?);
            if start.cpu.is_some_and(|t| left < t) || callback.cpu.is_some_and(|t| right > t) {
                return None;
            }
            ns(right.checked_sub(left)?).filter(|&cost| cost <= wall_ns[1])
        })();
        let cpu_ns = (|| {
            let cpu = [
                ns(before.cpu?.checked_sub(start.cpu?)?)?,
                wait_cpu_ns?,
                ns(callback.cpu?.checked_sub(after.cpu?)?)?,
            ];
            cpu.iter().zip(wall_ns).all(|(&c, w)| c <= w).then_some(cpu)
        })();
        Some(NativePollPhases {
            wall_ns,
            cpu_ns,
            wait_cpu_ns,
        })
    }
}

unsafe extern "C" fn before_wait(data: *mut c_void) {
    // SAFETY: register passes a live Cell on this single-threaded loop.
    let state = unsafe { &*data.cast::<Cell<Wait>>() };
    state.set(match state.get() {
        Wait::Empty => Wait::Waiting(Stamp::now()),
        _ => Wait::Ambiguous,
    });
}

unsafe extern "C" fn after_wait(data: *mut c_void) {
    // SAFETY: same registration and lifetime as before_wait.
    let state = unsafe { &*data.cast::<Cell<Wait>>() };
    state.set(match state.get() {
        Wait::Waiting(start) => Wait::Returned(start, Stamp::now()),
        _ => Wait::Ambiguous,
    });
}

static HOOKS: sys::spa_loop_control_hooks = sys::spa_loop_control_hooks {
    version: 0,
    before: Some(before_wait),
    after: Some(after_wait),
};

pub(super) struct WaitHook {
    _owner: MainLoopRc,
    link: Box<UnsafeCell<sys::spa_hook>>,
    state: Rc<Cell<Wait>>,
}

impl WaitHook {
    fn register(main: &MainLoopRc) -> Option<Self> {
        // SAFETY: the active PipeWire loop exposes the SPA control vtable.
        // add_hook is a version 0 method. Both allocations have fixed
        // addresses, the C list may mutate link, and Drop unlinks it before
        // either allocation or the owned loop reference can be freed.
        unsafe {
            let control = main.loop_().as_raw().control.as_ref()?;
            // Read only the v0 prefix even when compiled with newer headers.
            let methods = control
                .iface
                .cb
                .funcs
                .cast::<sys::spa_loop_control_methods>();
            if methods.is_null() {
                return None;
            }
            let add = (*methods).add_hook?;
            let this = Self {
                _owner: main.clone(),
                link: Box::new(UnsafeCell::new(std::mem::zeroed())),
                state: Rc::new(Cell::new(Wait::Empty)),
            };
            add(
                control.iface.cb.data,
                this.link.get(),
                &HOOKS,
                Rc::as_ptr(&this.state).cast_mut().cast(),
            );
            Some(this)
        }
    }

    pub(super) fn begin(slot: &mut Option<Self>, main: &MainLoopRc, enabled: bool) {
        if !enabled {
            *slot = None;
        } else if let Some(hook) = slot {
            hook.state.set(Wait::Empty);
        } else {
            *slot = Self::register(main);
        }
    }

    pub(super) fn phases(
        &self,
        start: Instant,
        cpu: Option<Duration>,
        end: Instant,
        end_cpu: Option<Duration>,
    ) -> Option<NativePollPhases> {
        self.state.get().phases(
            Stamp { at: start, cpu },
            Stamp {
                at: end,
                cpu: end_cpu,
            },
        )
    }
}

impl Drop for WaitHook {
    fn drop(&mut self) {
        // SAFETY: this worker only alters the list outside iterate(), never
        // in a callback. The owning loop and original link are still alive.
        unsafe { sys::spa_hook_remove(self.link.get()) };
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use pipewire::loop_::Timeout;

    #[test]
    fn only_one_complete_wait_splits_wall_and_valid_cpu() {
        let start = Instant::now();
        let stamp = |wall, cpu| Stamp {
            at: start + Duration::from_nanos(wall),
            cpu: Some(Duration::from_nanos(cpu)),
        };
        let a = stamp(0, 100);
        let b = stamp(10, 104);
        let c = stamp(50, 104);
        let d = stamp(60, 110);
        let wait = Wait::Returned(b, c);
        let parts = wait.phases(a, d).unwrap();
        assert_eq!(parts.wall_ns, [10, 40, 10]);
        assert_eq!(parts.cpu_ns, Some([4, 0, 6]));
        for invalid in [
            Wait::Empty,
            Wait::Waiting(b),
            Wait::Ambiguous,
            Wait::Returned(c, b),
        ] {
            assert_eq!(invalid.phases(a, d), None);
        }
        assert_eq!(wait.phases(c, d), None);
        assert_eq!(wait.phases(a, b), None);
        assert_eq!(wait.phases(a, stamp(1 << 33, 104)), None);
        for bad in [stamp(60, 103), stamp(60, 115), Stamp { cpu: None, ..d }] {
            assert_eq!(wait.phases(a, bad).unwrap().cpu_ns, None);
        }
    }

    #[test]
    fn wait_cpu_survives_short_outer_phases_but_never_an_invalid_wait() {
        let start = Instant::now();
        let stamp = |ns, cpu: Option<u64>| Stamp {
            at: start + Duration::from_nanos(ns),
            cpu: cpu.map(Duration::from_nanos),
        };
        let a = stamp(0, Some(10));
        let b = stamp(2, Some(13));
        let c = stamp(102, Some(18));
        let d = stamp(105, Some(19));
        let wait = Wait::Returned(b, c);
        for first in [a, stamp(0, None)] {
            let parts = wait.phases(first, d).unwrap();
            assert_eq!(parts.wall_ns, [2, 100, 3]);
            assert_eq!(parts.cpu_ns, None);
            assert_eq!(parts.wait_cpu_ns, Some(5));
        }
        for (left, right) in [
            (Some(13), None),
            (None, Some(18)),
            (Some(13), Some(12)),
            (Some(13), Some(114)),
            (Some(9), Some(18)),
        ] {
            let parts = Wait::Returned(stamp(2, left), stamp(102, right))
                .phases(a, stamp(105, None))
                .unwrap();
            assert_eq!(parts.wait_cpu_ns, None);
        }
        assert_eq!(
            wait.phases(a, stamp(105, Some(17))).unwrap().wait_cpu_ns,
            None
        );
        assert_eq!(
            Wait::Returned(b, stamp(102, Some(13)))
                .phases(a, d)
                .unwrap()
                .wait_cpu_ns,
            Some(0)
        );
    }

    #[test]
    fn private_loop_reports_one_wait_and_unlinks_on_trace_stop() {
        let main = MainLoopRc::new(None).unwrap();
        let mut hook = None;
        for enabled in [false, true, true, false, true, false] {
            WaitHook::begin(&mut hook, &main, enabled);
            assert_eq!(hook.is_some(), enabled);
            if let Some(active) = &hook {
                assert!(matches!(active.state.get(), Wait::Empty));
            }
            let start = Instant::now();
            main.loop_()
                .iterate(Timeout::Finite(Duration::from_millis(1)));
            let end = Instant::now();
            if let Some(active) = &hook {
                let Wait::Returned(before, after) = active.state.get() else {
                    panic!("missing SPA wait hooks");
                };
                assert!(start <= before.at && before.at <= after.at && after.at <= end);
                let phases = active.phases(start, None, end, None).unwrap();
                assert_eq!(phases.wall_ns[1] as u128, (after.at - before.at).as_nanos());
                assert_eq!(phases.cpu_ns, None);
                main.loop_()
                    .iterate(Timeout::Finite(Duration::from_millis(1)));
                assert!(matches!(active.state.get(), Wait::Ambiguous));
            }
        }
    }
}
