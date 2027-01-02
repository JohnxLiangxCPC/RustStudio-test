//! Optional Linux 6.12+ normal-policy time slice for the current capture worker.
use libc::sched_attr;
use std::io;

const SHORT_NS: u64 = 500_000;

fn current() -> io::Result<sched_attr> {
    // SAFETY: the Linux ABI struct contains only integer fields. Pass its
    // actual capacity (v0) so newer kernels omit the utilization clamp fields.
    let mut attr: sched_attr = unsafe { std::mem::zeroed() };
    // SAFETY: tid zero selects only this thread. The writable buffer lives
    // through the call and the kernel never retains the pointer.
    let result = unsafe {
        libc::syscall(
            libc::SYS_sched_getattr,
            0 as libc::c_long,
            &raw mut attr,
            size_of::<sched_attr>() as libc::c_ulong,
            0 as libc::c_ulong,
        )
    };
    if result < 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(attr)
}

fn request(mut attr: sched_attr) -> io::Result<sched_attr> {
    if attr.sched_policy != libc::SCHED_OTHER as u32
        || attr.sched_nice != 0
        || attr.sched_priority != 0
        || attr.sched_flags != 0
        || attr.sched_runtime < SHORT_NS
    {
        return Err(io::Error::new(
            io::ErrorKind::Unsupported,
            "expected normal nice 0 scheduling with a configurable slice of at least 500 us",
        ));
    }
    attr.size = size_of::<sched_attr>() as u32;
    attr.sched_runtime = SHORT_NS;
    Ok(attr)
}

fn configure() -> io::Result<()> {
    let attr = request(current()?)?;
    // SAFETY: the v0 attributes have exactly the advertised size, the
    // read-only pointer is valid for this call and tid zero is this worker.
    let result = unsafe {
        libc::syscall(
            libc::SYS_sched_setattr,
            0 as libc::c_long,
            &raw const attr,
            0 as libc::c_ulong,
        )
    };
    if result < 0 {
        return Err(io::Error::last_os_error());
    }
    let actual = current()?;
    request(actual)?;
    if actual.sched_runtime != SHORT_NS {
        return Err(io::Error::new(
            io::ErrorKind::Unsupported,
            "kernel did not apply the 500 us slice",
        ));
    }
    Ok(())
}

pub(super) fn apply() -> io::Result<()> {
    configure().map_err(|error| super::AudioFailure::ShortSlice(error).into())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_shorten_normal_unmodified_scheduling() {
        // SAFETY: all fields are integers.
        let mut normal: sched_attr = unsafe { std::mem::zeroed() };
        assert!(request(normal).is_err());
        normal.sched_runtime = 2_100_000;
        let short = request(normal).unwrap();
        assert_eq!(short.sched_runtime, SHORT_NS);
        assert_eq!(request(short).unwrap().sched_runtime, SHORT_NS);
        for other in [
            sched_attr {
                sched_runtime: SHORT_NS - 1,
                ..normal
            },
            sched_attr {
                sched_policy: libc::SCHED_FIFO as u32,
                ..normal
            },
            sched_attr {
                sched_nice: 1,
                ..normal
            },
            sched_attr {
                sched_flags: 1,
                ..normal
            },
            sched_attr {
                sched_priority: 1,
                ..normal
            },
        ] {
            assert!(request(other).is_err());
        }
    }

    #[test]
    #[ignore = "run with nice -n 5 on a Linux worker"]
    fn decline_nonzero_nice_without_adjusting_the_worker() {
        let before = current().unwrap();
        assert!(before.sched_nice > 0);
        let error = apply().unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::Unsupported);
        assert!(matches!(
            super::super::AudioFailure::from_error(&error),
            Some(super::super::AudioFailure::ShortSlice(_))
        ));
        assert!(
            error
                .to_string()
                .contains("retry without --short-audio-slice")
        );
        let after = current().unwrap();
        assert_eq!(after.sched_runtime, before.sched_runtime);
        assert_eq!(after.sched_nice, before.sched_nice);
        assert_eq!(after.sched_policy, before.sched_policy);
    }

    #[test]
    #[ignore = "requires Linux 6.12+ with a normal nice 0 slice above 500 us"]
    fn short_audio_slice_is_thread_local() {
        let before = current().unwrap().sched_runtime;
        assert!(before > SHORT_NS, "unexpected inherited slice {before} ns");
        std::thread::spawn(|| {
            apply().unwrap();
            assert_eq!(current().unwrap().sched_runtime, SHORT_NS);
        })
        .join()
        .unwrap();
        assert_eq!(current().unwrap().sched_runtime, before);
    }
}
