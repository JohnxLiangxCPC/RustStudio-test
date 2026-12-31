//! Optional scheduling counters for the calling Linux thread.
use std::{fs::File, os::unix::fs::FileExt};

pub(crate) struct Reader(File);

impl Reader {
    pub(crate) fn current() -> Option<Self> {
        File::open("/proc/thread-self/schedstat").ok().map(Self)
    }

    /// CPU runtime, runnable wait (nanoseconds), and number of timeslices.
    pub(crate) fn sample(&self) -> Option<[u64; 3]> {
        let mut bytes = [0; 128];
        let size = self.0.read_at(&mut bytes, 0).ok()?;
        parse(
            std::str::from_utf8(&bytes[..size])
                .ok()?
                .strip_suffix('\n')?,
        )
    }
}

fn parse(row: &str) -> Option<[u64; 3]> {
    let mut fields = row.split_ascii_whitespace();
    let mut values = [0; 3];
    for counter in &mut values {
        *counter = fields.next()?.parse().ok()?;
    }
    fields.next().is_none().then_some(values)
}

#[test]
fn counters_preserve_zero_and_reject_malformed_rows() {
    assert_eq!(parse("123 0 42"), Some([123, 0, 42]));
    assert_eq!(parse("123 5000000001 42"), Some([123, 5_000_000_001, 42]));
    for row in [
        "",
        "1 2",
        "1 2 3 4",
        "x 2 3",
        "1 -1 3",
        "1 2 x",
        "1 18446744073709551616 3",
    ] {
        assert_eq!(parse(row), None);
    }
}

/// Relative costs for synchronous work on the calling thread. Linux can
/// disable schedstats or hide procfs independently of the thread CPU clock.
#[cfg(feature = "linux-pipewire")]
#[derive(Debug, Clone, Copy, Default)]
pub struct ThreadCost {
    pub cpu: Option<std::time::Duration>,
    pub runnable_wait: Option<std::time::Duration>,
}

#[cfg(feature = "linux-pipewire")]
pub fn current_thread_counters() -> ThreadCost {
    ThreadCost {
        cpu: thread_cpu(),
        runnable_wait: Reader::current()
            .and_then(|reader| reader.sample())
            .map(|row| std::time::Duration::from_nanos(row[1])),
    }
}

#[cfg(feature = "linux-pipewire")]
pub fn measure_thread<T>(work: impl FnOnce() -> T) -> (T, ThreadCost) {
    ThreadMeter::current().measure(work)
}

#[cfg(feature = "linux-pipewire")]
pub(crate) fn thread_cpu() -> Option<std::time::Duration> {
    use rustix::time::{ClockId, clock_gettime};
    std::time::Duration::try_from(clock_gettime(ClockId::ThreadCPUTime)).ok()
}

/// Reuse a procfs descriptor across calls on the thread that opened it.
/// The descriptor refers to that task even if read from another thread.
#[cfg(feature = "linux-pipewire")]
pub struct ThreadMeter {
    reader: Option<Reader>,
    local: std::marker::PhantomData<std::rc::Rc<()>>,
}

#[cfg(feature = "linux-pipewire")]
impl ThreadMeter {
    pub fn current() -> Self {
        Self {
            reader: Reader::current(),
            local: std::marker::PhantomData,
        }
    }

    pub fn measure<T>(&self, work: impl FnOnce() -> T) -> (T, ThreadCost) {
        use std::time::Duration;
        let start = thread_cpu();
        let wait = || {
            self.reader
                .as_ref()?
                .sample()
                .map(|row| Duration::from_nanos(row[1]))
        };
        let before = wait();
        let value = work();
        let runnable_wait = wait()
            .zip(before)
            .and_then(|(end, start)| end.checked_sub(start));
        let cpu = thread_cpu()
            .zip(start)
            .and_then(|(end, start)| end.checked_sub(start));
        (value, ThreadCost { cpu, runnable_wait })
    }
}

#[cfg(all(test, feature = "linux-pipewire"))]
#[test]
fn repeated_thread_measurements_still_run_without_procfs() {
    let meter = ThreadMeter {
        reader: None,
        local: std::marker::PhantomData,
    };
    let mut calls = 0;
    for expected in 1..=2 {
        let (result, cost) = meter.measure(|| {
            calls += 1;
            calls
        });
        assert_eq!(result, expected);
        assert_eq!(cost.runnable_wait, None);
    }
}
