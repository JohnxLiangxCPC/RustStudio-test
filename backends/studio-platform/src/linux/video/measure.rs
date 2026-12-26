//! Bounded software conversion measurement. Keep one destination and no history.
use super::{FrameInfo, FrameTiming, RecordingMode, Selection, receive};
use rustix::time::{ClockId, clock_gettime};
use std::{
    io,
    num::NonZeroU32,
    os::fd::BorrowedFd,
    time::{Duration, Instant},
};

#[derive(Clone, Copy, Debug)]
pub struct VideoReport {
    pub source: FrameInfo,
    pub frames: u64,
    /// Time between the first and last usable arrivals, excluding portal setup.
    pub elapsed: Duration,
    pub conversion: ConversionStats,
    pub missing_pts: u64,
    pub non_increasing_pts: u64,
    pub discontinuities: u64,
}

/// Wall time measures the scaler. The thread CPU clock also covers the
/// mapping and layout lookup immediately around that call.
#[derive(Default, Clone, Copy, Debug)]
pub struct ConversionStats {
    pub wall_total: Duration,
    pub wall_max: Duration,
    pub cpu_total: Duration,
    pub cpu_max: Duration,
    pub cpu_at_wall_max: Duration,
    pub over_30fps_budget: u64,
    pub over_60fps_budget: u64,
}

impl ConversionStats {
    pub(super) fn add(&mut self, wall: Duration, cpu: Duration) {
        self.wall_total += wall;
        self.cpu_total += cpu;
        self.cpu_max = self.cpu_max.max(cpu);
        if wall > self.wall_max {
            self.wall_max = wall;
            self.cpu_at_wall_max = cpu;
        }
        self.over_60fps_budget += u64::from(wall.as_nanos() * 60 > 1_000_000_000);
        self.over_30fps_budget += u64::from(wall.as_nanos() * 30 > 1_000_000_000);
    }
}

pub(super) fn timed_conversion(
    frame: super::MappedFrame<'_>,
    profile: RecordingMode,
    layout: crate::Yuv420Layout,
    output: &mut [u8],
) -> io::Result<(Duration, Duration)> {
    let start = clock_gettime(ClockId::ThreadCPUTime);
    let wall = frame.convert_into(profile, layout, output)?;
    let cpu = clock_gettime(ClockId::ThreadCPUTime)
        .checked_sub(start)
        .and_then(|delta| Duration::try_from(delta).ok())
        .ok_or_else(|| io::Error::other("invalid thread CPU clock interval"))?;
    Ok((wall, cpu))
}

#[derive(Default)]
struct Continuity {
    previous: Option<i64>,
    missing: u64,
    non_increasing: u64,
    discontinuities: u64,
}

impl Continuity {
    fn observe(&mut self, header: Option<FrameTiming>) {
        if header.is_some_and(|h| h.discontinuity) {
            self.discontinuities += 1;
            self.previous = None;
        }
        if let Some(pts) = header.and_then(|h| h.pts) {
            if self.previous.is_some_and(|last| pts.ticks <= last) {
                self.non_increasing += 1;
            }
            self.previous = Some(pts.ticks);
        } else {
            self.missing += 1;
        }
    }
}

/// Convert the selected stream for at least the requested interval, ending
/// with the first frame on or after the deadline. No pixels leave this call.
pub fn measure_software(
    selection: &Selection,
    remote: BorrowedFd<'_>,
    seconds: NonZeroU32,
) -> io::Result<VideoReport> {
    let interval = Duration::from_secs(u64::from(seconds.get()));
    let mut output = vec![0; RecordingMode::Hd30.nv12_bytes()];
    let mut first = None;
    let mut continuity = Continuity::default();
    let mut frames = 0;
    let mut conversion = ConversionStats::default();
    receive(selection, remote, move |frame| {
        let now = Instant::now();
        let (start, source) = *first.get_or_insert((now, frame.info));
        if source.width != frame.info.width
            || source.height != frame.info.height
            || source.format != frame.info.format
        {
            return Err(io::Error::other(
                "PipeWire video format changed during measurement",
            ));
        }
        continuity.observe(frame.info.timing);
        let (wall, cpu) = timed_conversion(
            frame,
            RecordingMode::Hd30,
            crate::Yuv420Layout::Nv12,
            &mut output,
        )?;
        conversion.add(wall, cpu);
        frames += 1;
        let elapsed = now.duration_since(start);
        Ok((elapsed >= interval).then_some(VideoReport {
            source,
            frames,
            elapsed,
            conversion,
            missing_pts: continuity.missing,
            non_increasing_pts: continuity.non_increasing,
            discontinuities: continuity.discontinuities,
        }))
    })
}

#[test]
fn clock_diagnostics_do_not_compare_across_discontinuities() {
    use super::{MetaHeaderFlags, timing};
    let mut stats = Continuity::default();
    let flags = MetaHeaderFlags::empty();
    for stamp in [
        timing(10, 1, flags),
        None,
        timing(10, 3, flags),
        timing(9, 4, flags),
        timing(0, 5, MetaHeaderFlags::DISCONT),
        timing(1, 6, flags),
        timing(pipewire::spa::sys::SPA_TIME_INVALID, 7, flags),
    ] {
        stats.observe(stamp);
    }
    assert_eq!(stats.missing, 2);
    assert_eq!(stats.non_increasing, 2);
    assert_eq!(stats.discontinuities, 1);
}

#[test]
fn wall_peak_keeps_its_own_cpu_sample_and_exact_frame_budget() {
    let mut stats = ConversionStats::default();
    stats.add(Duration::from_nanos(33_333_333), Duration::from_millis(20));
    stats.add(Duration::from_nanos(33_333_334), Duration::from_millis(10));
    stats.add(Duration::from_millis(80), Duration::from_millis(3));
    stats.add(Duration::from_millis(30), Duration::from_millis(25));
    assert_eq!(stats.wall_max, Duration::from_millis(80));
    assert_eq!(stats.cpu_at_wall_max, Duration::from_millis(3));
    assert_eq!(stats.cpu_max, Duration::from_millis(25));
    assert_eq!(stats.cpu_total, Duration::from_millis(58));
    assert_eq!(stats.over_30fps_budget, 2);
}

#[test]
fn sixty_fps_budget_uses_the_first_nanosecond_over_the_exact_period() {
    let mut stats = ConversionStats::default();
    stats.add(Duration::from_nanos(16_666_666), Duration::ZERO);
    stats.add(Duration::from_nanos(16_666_667), Duration::ZERO);
    assert_eq!(stats.over_60fps_budget, 1);
    assert_eq!(stats.over_30fps_budget, 0);
}
