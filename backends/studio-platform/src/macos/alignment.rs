//! Compare starts of delivered buffers on a shared Core Media host clock.
use super::{audio::difference, timeline::SampleTime};
use std::{fmt, io};
use studio_media::SAMPLE_RATE;

/// Signed offsets in 48 kHz frames. These describe capture boundaries, not
/// drift or playout synchronization. The endpoints omit final packet lengths.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct InputAlignment {
    pub microphone_minus_picture: i64,
    pub microphone_minus_playback: i64,
    pub last_microphone_minus_playback: i64,
    pub common_span: u64,
}

impl InputAlignment {
    /// All times must already be mapped to the host clock. Use the exact
    /// fractions to intersect spans before rounding to a 48 kHz frame.
    pub fn from_host_times(
        first_picture: SampleTime,
        (first_system, last_system): (SampleTime, SampleTime),
        (first_mic, last_mic): (SampleTime, SampleTime),
    ) -> io::Result<Self> {
        let start = if first_mic.difference(first_system)?.0 > 0 {
            first_mic
        } else {
            first_system
        };
        let end = if last_mic.difference(last_system)?.0 < 0 {
            last_mic
        } else {
            last_system
        };
        let span = difference(end, start)?;
        if span <= 0 {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                "No measurable overlap between playback and microphone buffer starts on the host clock.",
            ));
        }
        Ok(Self {
            microphone_minus_picture: difference(first_mic, first_picture)?,
            microphone_minus_playback: difference(first_mic, first_system)?,
            last_microphone_minus_playback: difference(last_mic, last_system)?,
            common_span: span as u64,
        })
    }
}

impl fmt::Display for InputAlignment {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(
            f,
            "Host clock ({SAMPLE_RATE} Hz frames): first microphone minus first picture {:+}, microphone minus playback buffer starts (first {:+}, last {:+}), common span {} frames.",
            self.microphone_minus_picture,
            self.microphone_minus_playback,
            self.last_microphone_minus_playback,
            self.common_span
        )
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn t(value: i64, scale: i32) -> SampleTime {
        SampleTime::new(value, scale, 0).unwrap()
    }

    #[test]
    fn signed_offsets_compare_different_rates_and_intersect_nested_spans() {
        let system = (t(0, 1), t(2, 1));
        let mic = (t(10, 1000), t(72000, 48000));
        let first = t(1, 30);
        let report = InputAlignment::from_host_times(first, system, mic).unwrap();
        assert_eq!(
            report,
            InputAlignment {
                microphone_minus_picture: -1120,
                microphone_minus_playback: 480,
                last_microphone_minus_playback: -24000,
                common_span: 71520,
            }
        );
        let text = report.to_string();
        assert!(text.contains("48000 Hz frames"));
        assert!(text.contains("first +480, last -24000"));
        assert!(text.contains("common span 71520 frames"));
        let reversed = InputAlignment::from_host_times(first, mic, system).unwrap();
        assert_eq!(reversed.common_span, report.common_span);
        assert_eq!(reversed.microphone_minus_playback, -480);
        assert_eq!(reversed.last_microphone_minus_playback, 24000);
    }

    #[test]
    fn round_once_after_intersection_even_at_large_clock_origins() {
        let t0 = i64::MAX - 200_000;
        let time = |tick| t(t0 + tick, 96_000);
        let report = InputAlignment::from_host_times(
            time(7),
            (time(3), time(96002)),
            (time(0), time(48004)),
        )
        .unwrap();
        assert_eq!(report.microphone_minus_picture, -4);
        assert_eq!(report.microphone_minus_playback, -2);
        assert_eq!(report.common_span, 24001);
    }

    #[test]
    fn missing_overlap_reversed_intervals_and_unrelated_epochs_fail() {
        let time = |tick| t(tick, 48000);
        let range = (time(0), time(100));
        for mic in [(100, 200), (120, 200), (-20, -1), (99, 99), (91, 10)] {
            assert!(
                InputAlignment::from_host_times(time(0), range, (time(mic.0), time(mic.1)))
                    .is_err()
            );
        }
        let other = SampleTime::new(30, 48000, 1).unwrap();
        for (video, mic) in [
            (other, range),
            (time(0), (other, time(100))),
            (time(0), (time(1), other)),
        ] {
            assert!(InputAlignment::from_host_times(video, range, mic).is_err());
        }
        assert!(InputAlignment::from_host_times(t(i64::MIN, 1), range, range).is_err());
    }
}
