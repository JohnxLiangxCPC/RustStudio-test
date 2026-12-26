//! Mono microphone diagnostics in the input queue's own sample clock.
use std::{
    fmt, io,
    time::{Duration, Instant},
};
use studio_media::SAMPLE_RATE;

pub(super) const MAX_SAMPLES: usize = SAMPLE_RATE as usize / 100;

fn invalid(reason: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, reason)
}

/// A bounded callback summary. No reference to the queue's PCM survives.
#[derive(Debug)]
pub(super) struct Reading {
    start: f64,
    samples: u64,
    peak: f32,
    energy: f64,
}

impl Reading {
    pub fn measure(start: f64, pcm: &[f32]) -> io::Result<Self> {
        if !start.is_finite() || start.abs() >= (1_u64 << 53) as f64 {
            return Err(invalid("Invalid microphone sample time."));
        }
        if !(1..=MAX_SAMPLES).contains(&pcm.len()) {
            return Err(invalid("Invalid microphone sample count."));
        }
        let mut peak = 0.0_f32;
        let mut energy = 0.0;
        for &value in pcm {
            if !value.is_finite() {
                return Err(invalid("Non-finite microphone sample."));
            }
            peak = peak.max(value.abs());
            energy += f64::from(value).powi(2);
        }
        Ok(Self {
            start,
            samples: pcm.len() as u64,
            peak,
            energy,
        })
    }
}

#[derive(Debug, Default, Clone, Copy)]
pub struct MicrophoneReport {
    pub buffers: u64,
    pub samples: u64,
    pub peak: f32,
    pub rms: f64,
    /// Sample times for the start of the first and last input buffers.
    pub first: f64,
    pub last: f64,
    pub gaps: u64,
    pub overlaps: u64,
}

impl fmt::Display for MicrophoneReport {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(
            f,
            "Microphone: {SAMPLE_RATE} Hz mono, buffers={}, samples={}, peak {:.6}, RMS {:.6}. Buffer start in samples {:.3} to {:.3}. Deviations over 2 ms: {} gaps, {} overlaps.",
            self.buffers,
            self.samples,
            self.peak,
            self.rms,
            self.first,
            self.last,
            self.gaps,
            self.overlaps
        )
    }
}

#[derive(Default)]
pub(super) struct MicrophoneTimeline {
    report: MicrophoneReport,
    energy: f64,
    previous_length: u64,
}

impl MicrophoneTimeline {
    pub fn push(&mut self, reading: Reading) -> io::Result<()> {
        let report = &mut self.report;
        if report.buffers == 0 {
            report.first = reading.start;
        } else {
            let step = reading.start - report.last;
            if step <= 0.0 {
                return Err(invalid(
                    "Microphone sample clock repeated or moved backwards.",
                ));
            }
            let deviation = step - self.previous_length as f64;
            let tolerance = f64::from(SAMPLE_RATE) / 500.0;
            if deviation > tolerance {
                report.gaps += 1;
            } else if deviation < -tolerance {
                report.overlaps += 1;
            }
        }
        report.buffers += 1;
        report.samples += reading.samples;
        report.last = reading.start;
        report.peak = report.peak.max(reading.peak);
        self.energy += reading.energy;
        self.previous_length = reading.samples;
        Ok(())
    }

    pub fn report(&self) -> io::Result<MicrophoneReport> {
        if self.report.samples == 0 {
            return Err(invalid(
                "No microphone samples. Check input and microphone access.",
            ));
        }
        Ok(MicrophoneReport {
            rms: (self.energy / self.report.samples as f64).sqrt(),
            ..self.report
        })
    }
}

pub(super) struct Monitor {
    timeline: MicrophoneTimeline,
    duration: Duration,
    end: Option<Instant>,
    timeout: Instant,
}

impl Monitor {
    pub fn new(now: Instant, duration: Duration) -> Self {
        Self {
            timeline: MicrophoneTimeline::default(),
            duration,
            end: None,
            timeout: now + Duration::from_secs(5),
        }
    }

    pub fn deadline(&self) -> Instant {
        self.end.unwrap_or(self.timeout).min(self.timeout)
    }

    /// Check deadlines before consuming the next callback. Late arrivals
    /// cannot extend observation or rescue a stalled queue.
    pub fn observe(
        &mut self,
        now: Instant,
        input: Option<io::Result<Reading>>,
    ) -> io::Result<Option<MicrophoneReport>> {
        if now >= self.deadline() {
            if self.end.is_some_and(|end| end < self.timeout) {
                return self.timeline.report().map(Some);
            }
            let message = if self.end.is_none() {
                "No microphone input within five seconds. Check the default input and access."
            } else {
                "Microphone input stalled for one second. Check the device and access."
            };
            return Err(io::Error::new(io::ErrorKind::TimedOut, message));
        }
        let Some(input) = input else { return Ok(None) };
        let reading = input?;
        self.timeline.push(reading)?;
        self.end.get_or_insert(now + self.duration);
        self.timeout = now + Duration::from_secs(1);
        Ok(None)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn input(start: f64) -> Option<io::Result<Reading>> {
        Some(Reading::measure(start, &[0.0; MAX_SAMPLES]))
    }

    #[test]
    fn snapshots_require_samples_and_do_not_reset_the_meter() {
        let mut timeline = MicrophoneTimeline::default();
        assert!(timeline.report().is_err());
        timeline
            .push(Reading::measure(0.0, &[1.0]).unwrap())
            .unwrap();
        assert_eq!(timeline.report().unwrap().rms, 1.0);
        assert!(
            timeline
                .push(Reading::measure(0.0, &[0.75]).unwrap())
                .is_err()
        );
        timeline
            .push(Reading::measure(1.0, &[0.0; 3]).unwrap())
            .unwrap();
        let report = timeline.report().unwrap();
        assert_eq!((report.samples, report.buffers, report.rms), (4, 2, 0.5));
    }

    #[test]
    fn partial_buffers_weight_each_sample_and_exclude_end_boundary() {
        let now = Instant::now();
        let duration = Duration::from_secs(1);
        let mut meter = Monitor::new(now, duration);
        let first = now + Duration::from_secs(3);
        assert!(
            meter
                .observe(first, Some(Reading::measure(-0.5, &[-1.0])))
                .unwrap()
                .is_none()
        );
        let next = first + Duration::from_millis(50);
        meter
            .observe(next, Some(Reading::measure(0.5, &[0.0; 3])))
            .unwrap();
        let report = meter
            .observe(first + duration, input(4.0))
            .unwrap()
            .unwrap();
        assert_eq!((report.samples, report.buffers), (4, 2));
        assert_eq!((report.peak, report.rms), (1.0, 0.5));
        assert_eq!((report.first, report.last), (-0.5, 0.5));
        assert!(report.to_string().contains("48000 Hz mono"));
        assert!(report.to_string().contains("peak 1.000000, RMS 0.500000"));
    }

    #[test]
    fn silence_keeps_delivery_alive_and_two_ms_is_inclusive() {
        let now = Instant::now();
        let mut meter = Monitor::new(now, Duration::from_secs(1));
        for (i, tick) in [0, 576, 960, 1537, 1920].into_iter().enumerate() {
            meter
                .observe(
                    now + Duration::from_millis(i as u64 * 200),
                    input(f64::from(tick)),
                )
                .unwrap();
        }
        let report = meter
            .observe(now + Duration::from_secs(2), None)
            .unwrap()
            .unwrap();
        assert_eq!((report.samples, report.buffers), (2400, 5));
        assert_eq!((report.gaps, report.overlaps), (1, 1));
        assert_eq!((report.peak, report.rms), (0.0, 0.0));
    }

    #[test]
    fn missing_or_interrupted_microphone_times_out_even_with_a_late_buffer() {
        let now = Instant::now();
        for started in [false, true] {
            let mut meter = Monitor::new(now, Duration::from_secs(2));
            if started {
                meter.observe(now, input(0.0)).unwrap();
            }
            let deadline = now + Duration::from_secs(if started { 1 } else { 5 });
            assert_eq!(meter.deadline(), deadline);
            assert_eq!(
                meter.observe(deadline, input(480.0)).unwrap_err().kind(),
                io::ErrorKind::TimedOut
            );
        }
    }

    #[test]
    fn malformed_pcm_and_invalid_or_repeated_times_fail() {
        for invalid in [
            &[][..],
            &[f32::NAN],
            &[f32::INFINITY],
            &[0.0; MAX_SAMPLES + 1],
        ] {
            assert!(Reading::measure(0.0, invalid).is_err());
        }
        for tick in [f64::NAN, f64::INFINITY, f64::MAX, 0.0, -1.0] {
            let now = Instant::now();
            let mut meter = Monitor::new(now, Duration::from_secs(1));
            meter.observe(now, input(0.0)).unwrap();
            assert_eq!(
                meter.observe(now, input(tick)).unwrap_err().kind(),
                io::ErrorKind::InvalidData
            );
        }
    }
}
