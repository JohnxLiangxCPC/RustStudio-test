//! A bounded summary of one ScreenCaptureKit screen stream. No image leases.
use std::{io, num::NonZeroU32, time::Duration};
use studio_media::frame::Timestamp;

#[derive(Clone, Copy, Debug)]
pub struct SampleTime {
    pub pts: Timestamp,
    pub epoch: i64,
}

impl SampleTime {
    pub fn new(ticks: i64, scale: i32, epoch: i64) -> io::Result<Self> {
        let rate = u32::try_from(scale)
            .ok()
            .and_then(NonZeroU32::new)
            .ok_or_else(|| invalid("Invalid Core Media timestamp scale."))?;
        Ok(Self {
            pts: Timestamp {
                ticks,
                ticks_per_second: rate,
            },
            epoch,
        })
    }

    pub(super) fn difference(self, previous: Self) -> io::Result<(i128, i128)> {
        if self.epoch != previous.epoch {
            return Err(invalid("Core Media timestamp epoch changed."));
        }
        // Compare before rounding, even when Core Media changes timescale.
        let a = i128::from(self.pts.ticks_per_second.get());
        let b = i128::from(previous.pts.ticks_per_second.get());
        let delta = i128::from(self.pts.ticks) * b - i128::from(previous.pts.ticks) * a;
        Ok((delta, a * b))
    }

    fn since(self, previous: Self) -> io::Result<Duration> {
        let (delta, divisor) = self.difference(previous)?;
        if delta <= 0 {
            return Err(invalid("Screen timestamps repeated or moved backwards."));
        }
        let seconds = u64::try_from(delta / divisor)
            .map_err(|_| invalid("Screen timestamp interval overflow."))?;
        Ok(Duration::new(
            seconds,
            ((delta % divisor) * 1_000_000_000 / divisor) as u32,
        ))
    }
}

fn invalid(message: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

#[derive(Clone, Copy, Debug)]
pub enum Sample {
    Started,
    Idle,
    Complete(SampleTime),
    Blank,
    Suspended,
    Stopped,
}

#[derive(Clone, Copy, Debug)]
pub struct Report {
    pub complete: u64,
    pub idle: u64,
    pub started: u64,
    pub first: SampleTime,
    pub last: SampleTime,
    pub span: Duration,
    pub widest_interval: Duration,
}

impl std::fmt::Display for Report {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(
            f,
            "Screen frames: {} complete, {} idle, {} started. PTS {}/{} to {}/{}, epoch {}, span {:.3} ms, widest interval {:.3} ms.",
            self.complete,
            self.idle,
            self.started,
            self.first.pts.ticks,
            self.first.pts.ticks_per_second,
            self.last.pts.ticks,
            self.last.pts.ticks_per_second,
            self.first.epoch,
            self.span.as_secs_f64() * 1000.0,
            self.widest_interval.as_secs_f64() * 1000.0
        )
    }
}

#[derive(Default)]
pub struct Timeline {
    complete: u64,
    idle: u64,
    started: u64,
    bounds: Option<(SampleTime, SampleTime)>,
    widest: Duration,
}

impl Timeline {
    pub(super) fn received(&self) -> bool {
        self.bounds.is_some()
    }

    pub fn push(&mut self, sample: Sample) -> io::Result<()> {
        match sample {
            Sample::Idle => self.idle += 1,
            Sample::Started => self.started += 1,
            Sample::Blank => {
                return Err(io::Error::other(
                    "Screen capture went blank. Check the selected source.",
                ));
            }
            Sample::Suspended => {
                return Err(io::Error::other(
                    "Screen capture was suspended. Check screen access.",
                ));
            }
            Sample::Stopped => {
                return Err(io::Error::other(
                    "Screen capture stopped before the requested duration.",
                ));
            }
            Sample::Complete(stamp) => {
                if let Some((_, last)) = &mut self.bounds {
                    self.widest = self.widest.max(stamp.since(*last)?);
                    *last = stamp;
                } else {
                    self.bounds = Some((stamp, stamp));
                }
                self.complete += 1;
            }
        }
        Ok(())
    }

    pub fn report(&self) -> io::Result<Report> {
        let (first, last) = self
            .bounds
            .ok_or_else(|| invalid("No complete screen image."))?;
        Ok(Report {
            complete: self.complete,
            idle: self.idle,
            started: self.started,
            first,
            last,
            span: if self.complete == 1 {
                Duration::ZERO
            } else {
                last.since(first)?
            },
            widest_interval: self.widest,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn frame(ticks: i64, scale: i32) -> Sample {
        Sample::Complete(SampleTime::new(ticks, scale, 3).unwrap())
    }

    #[test]
    fn idle_and_started_do_not_advance_the_image_clock() {
        let mut t = Timeline::default();
        t.push(Sample::Started).unwrap();
        t.push(Sample::Idle).unwrap();
        assert!(t.report().is_err());
        t.push(frame(-1, 30)).unwrap();
        t.push(Sample::Idle).unwrap();
        assert_eq!(t.report().unwrap().span, Duration::ZERO);
        t.push(frame(0, 600)).unwrap();
        t.push(frame(3, 30)).unwrap();
        let r = t.report().unwrap();
        assert_eq!((r.complete, r.idle, r.started), (3, 2, 1));
        assert_eq!((r.first.pts.ticks, r.last.pts.ticks), (-1, 3));
        assert_eq!(r.span, Duration::from_nanos(133_333_333));
        assert_eq!(r.widest_interval, Duration::from_millis(100));
    }

    #[test]
    fn summary_uses_native_pts_rates_and_not_the_requested_duration() {
        let mut t = Timeline::default();
        t.push(Sample::Started).unwrap();
        t.push(frame(-1, 30)).unwrap();
        t.push(Sample::Idle).unwrap();
        t.push(frame(20, 600)).unwrap();
        assert_eq!(
            t.report().unwrap().to_string(),
            "Screen frames: 2 complete, 1 idle, 1 started. PTS -1/30 to 20/600, epoch 3, span 66.667 ms, widest interval 66.667 ms."
        );
    }

    #[test]
    fn reject_nonadvancing_times_without_mutating_the_timeline() {
        let mut t = Timeline::default();
        t.push(frame(1, 30)).unwrap();
        for invalid in [
            frame(2, 60),
            frame(1, 31),
            Sample::Complete(SampleTime::new(2, 30, 4).unwrap()),
        ] {
            assert!(t.push(invalid).is_err());
        }
        assert_eq!(t.report().unwrap().complete, 1);
        assert!(SampleTime::new(0, 0, 0).is_err());
        assert!(SampleTime::new(0, -1, 0).is_err());
    }

    #[test]
    fn preserve_extreme_timestamps_and_subnanosecond_progress() {
        let mut t = Timeline::default();
        t.push(frame(i64::MIN, 1)).unwrap();
        t.push(frame(i64::MAX, 1)).unwrap();
        assert_eq!(t.report().unwrap().span, Duration::from_secs(u64::MAX));
        let mut t = Timeline::default();
        t.push(frame(i64::MAX - 1, i32::MAX)).unwrap();
        t.push(frame(i64::MAX, i32::MAX)).unwrap();
        assert_eq!(t.report().unwrap().complete, 2);
    }

    #[test]
    fn source_interruptions_are_not_idle_samples() {
        for status in [Sample::Blank, Sample::Suspended, Sample::Stopped] {
            assert!(Timeline::default().push(status).is_err());
        }
    }
}
