//! System playback diagnostics. Keep aggregate measurements, never PCM.
use super::timeline::SampleTime;
use std::io;
use studio_media::SAMPLE_RATE;

fn invalid(message: &'static str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidData, message)
}

#[derive(Clone, Copy, Default)]
struct Levels {
    peak: [f32; 2],
    energy: [f64; 2],
    frames: u64,
}

impl Levels {
    fn frame(&mut self, left: f32, right: f32) -> io::Result<()> {
        for (channel, sample) in [left, right].into_iter().enumerate() {
            if !sample.is_finite() {
                return Err(invalid("Non-finite system audio sample."));
            }
            self.peak[channel] = self.peak[channel].max(sample.abs());
            self.energy[channel] += f64::from(sample).powi(2);
        }
        self.frames += 1;
        Ok(())
    }
}

/// Measurements for one audio callback, possibly read in smaller chunks.
pub struct Packet {
    pub(super) time: SampleTime,
    levels: Levels,
}

impl Packet {
    pub fn new(time: SampleTime) -> Self {
        Self {
            time,
            levels: Levels::default(),
        }
    }

    pub fn planar(&mut self, left: &[f32], right: &[f32]) -> io::Result<()> {
        if left.len() != right.len() {
            return Err(invalid("System audio channel lengths differ."));
        }
        let mut levels = self.levels;
        for (&l, &r) in left.iter().zip(right) {
            levels.frame(l, r)?;
        }
        self.levels = levels;
        Ok(())
    }

    pub fn interleaved(&mut self, samples: &[f32]) -> io::Result<()> {
        let (frames, tail) = samples.as_chunks::<2>();
        if !tail.is_empty() {
            return Err(invalid("Incomplete stereo sample."));
        }
        let mut levels = self.levels;
        for &[l, r] in frames {
            levels.frame(l, r)?;
        }
        self.levels = levels;
        Ok(())
    }
}

#[derive(Clone, Copy, Debug)]
pub struct AudioReport {
    pub packets: u64,
    pub frames: u64,
    pub peak: [f32; 2],
    pub rms: [f64; 2],
    pub first: SampleTime,
    pub last: SampleTime,
    /// First system audio start minus first complete picture in 48 kHz frames.
    pub offset: i64,
    pub gaps: u64,
    pub overlaps: u64,
    pub widest_gap: u64,
    pub widest_overlap: u64,
}

impl std::fmt::Display for AudioReport {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        writeln!(
            f,
            "System audio: {} Hz stereo, packets={}, frames={}, peak L/R {:.6}/{:.6}, RMS L/R {:.6}/{:.6}.",
            SAMPLE_RATE,
            self.packets,
            self.frames,
            self.peak[0],
            self.peak[1],
            self.rms[0],
            self.rms[1]
        )?;
        writeln!(
            f,
            "Audio packet PTS {}/{} to {}/{}, epoch {}, first audio minus first picture {:+} frames at {} Hz.",
            self.first.pts.ticks,
            self.first.pts.ticks_per_second,
            self.last.pts.ticks,
            self.last.pts.ticks_per_second,
            self.first.epoch,
            self.offset,
            SAMPLE_RATE,
        )?;
        write!(
            f,
            "Audio PTS deviations over 2 ms: {} gaps (widest {} frames), {} overlaps (widest {} frames).",
            self.gaps, self.widest_gap, self.overlaps, self.widest_overlap
        )
    }
}

#[derive(Default)]
pub struct AudioTimeline {
    levels: Levels,
    packets: u64,
    first: Option<SampleTime>,
    last: Option<(SampleTime, u64)>,
    gaps: u64,
    overlaps: u64,
    widest_gap: u64,
    widest_overlap: u64,
}

/// Convert the difference, not two rounded absolute times, to the nearest
/// stereo frame. A signed CMTime value times a 32-bit rate fits in i128.
pub(super) fn difference(time: SampleTime, base: SampleTime) -> io::Result<i64> {
    let (delta, divisor) = time.difference(base)?;
    let frames = (delta.abs() * i128::from(SAMPLE_RATE) + divisor / 2) / divisor;
    i64::try_from(frames * delta.signum())
        .map_err(|_| invalid("System audio timestamp difference overflow."))
}

impl AudioTimeline {
    pub(super) fn received(&self) -> bool {
        self.first.is_some()
    }

    pub fn push(&mut self, packet: Packet) -> io::Result<()> {
        let Packet { time, levels } = packet;
        if !(1..=u64::from(SAMPLE_RATE)).contains(&levels.frames) {
            return Err(invalid(
                "Expected up to one second of PCM per system audio packet.",
            ));
        }
        if let Some((last, length)) = self.last {
            let step = difference(time, last)?;
            if step <= 0 {
                return Err(invalid(
                    "System audio timestamps repeated or moved backwards.",
                ));
            }
            let deviation = step - length as i64;
            const TOLERANCE: i64 = SAMPLE_RATE as i64 / 500;
            if deviation > TOLERANCE {
                self.gaps += 1;
                self.widest_gap = self.widest_gap.max(deviation as u64);
            } else if deviation < -TOLERANCE {
                self.overlaps += 1;
                self.widest_overlap = self.widest_overlap.max(deviation.unsigned_abs());
            }
        }
        self.first.get_or_insert(time);
        self.last = Some((time, levels.frames));
        self.packets += 1;
        for i in 0..2 {
            self.levels.peak[i] = self.levels.peak[i].max(levels.peak[i]);
            self.levels.energy[i] += levels.energy[i];
        }
        self.levels.frames += levels.frames;
        Ok(())
    }

    pub fn report(&self, video: SampleTime) -> io::Result<AudioReport> {
        let (Some(first), Some((last, _))) = (self.first, self.last) else {
            return Err(invalid(
                "No system audio packets. Check the selected source and audio access.",
            ));
        };
        Ok(AudioReport {
            packets: self.packets,
            frames: self.levels.frames,
            peak: self.levels.peak,
            rms: self
                .levels
                .energy
                .map(|sum| (sum / self.levels.frames as f64).sqrt()),
            first,
            last,
            offset: difference(first, video)?,
            gaps: self.gaps,
            overlaps: self.overlaps,
            widest_gap: self.widest_gap,
            widest_overlap: self.widest_overlap,
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn time(tick: i64) -> SampleTime {
        SampleTime::new(tick, 48000, 0).unwrap()
    }

    fn silence(tick: i64, length: usize) -> Packet {
        let mut packet = Packet::new(time(tick));
        packet.interleaved(&vec![0.0; 2 * length]).unwrap();
        packet
    }

    #[test]
    fn planar_and_interleaved_chunks_contribute_per_channel_levels() {
        let mut audio = AudioTimeline::default();
        let mut packet = Packet::new(time(-2));
        packet.planar(&[-1.0, 0.0], &[0.0, 0.5]).unwrap();
        packet.interleaved(&[0.0, -0.5, 1.0, 0.0]).unwrap();
        audio.push(packet).unwrap();
        audio.push(silence(2, 4)).unwrap();
        let report = audio.report(time(0)).unwrap();
        assert_eq!((report.frames, report.packets, report.offset), (8, 2, -2));
        assert_eq!(report.peak, [1.0, 0.5]);
        assert_eq!(report.rms, [0.5, 0.25]);
    }

    #[test]
    fn report_identifies_units_channels_and_offset_direction() {
        let mut audio = AudioTimeline::default();
        let mut packet = Packet::new(time(120));
        packet.interleaved(&[0.75, -0.5]).unwrap();
        audio.push(packet).unwrap();
        let report = audio.report(time(0)).unwrap().to_string();
        assert!(report.contains("48000 Hz stereo, packets=1, frames=1"));
        assert!(report.contains("peak L/R 0.750000/0.500000, RMS L/R 0.750000/0.500000"));
        assert!(report.contains("120/48000 to 120/48000, epoch 0"));
        assert!(report.contains("first audio minus first picture +120 frames at 48000 Hz"));
        assert!(report.contains("0 gaps (widest 0 frames), 0 overlaps (widest 0 frames)"));
        assert!(
            audio
                .report(time(240))
                .unwrap()
                .to_string()
                .contains("-120 frames")
        );
    }

    #[test]
    fn variable_packets_compare_against_previous_length_with_two_ms_tolerance() {
        let mut audio = AudioTimeline::default();
        for (start, length) in [(0, 480), (576, 512), (992, 512), (1601, 480), (1984, 128)] {
            audio.push(silence(start, length)).unwrap();
        }
        let report = audio.report(time(-480)).unwrap();
        assert_eq!((report.gaps, report.overlaps), (1, 1));
        assert_eq!((report.widest_gap, report.widest_overlap), (97, 97));
        assert_eq!(report.offset, 480);
        assert_eq!(report.rms, [0.0; 2]);
    }

    #[test]
    fn reject_invalid_packet_data_and_clocks_without_reporting_new_samples() {
        let mut audio = AudioTimeline::default();
        assert!(audio.report(time(0)).is_err());
        assert!(audio.push(silence(0, 0)).is_err());
        assert!(audio.push(silence(0, 48001)).is_err());
        assert!(Packet::new(time(0)).planar(&[1.0], &[]).is_err());
        assert!(Packet::new(time(0)).interleaved(&[1.0]).is_err());
        for bad in [f32::NAN, f32::INFINITY, f32::NEG_INFINITY] {
            assert!(Packet::new(time(0)).planar(&[0.0], &[bad]).is_err());
        }
        let mut valid = silence(0, 480);
        assert!(valid.interleaved(&[1.0, 0.5, 0.0, f32::NAN]).is_err());
        audio.push(valid).unwrap();
        assert_eq!(audio.report(time(0)).unwrap().peak, [0.0; 2]);
        for tick in [-1, 0] {
            assert!(audio.push(silence(tick, 480)).is_err());
        }
        let mut other = silence(480, 480);
        other.time.epoch = 1;
        assert!(audio.report(other.time).is_err());
        assert!(audio.push(other).is_err());
        assert_eq!(audio.report(time(0)).unwrap().frames, 480);
    }

    #[test]
    fn subtract_media_times_before_rounding_and_reject_unrepresentable_offsets() {
        let max = SampleTime::new(i64::MAX, 1, 0).unwrap();
        let min = SampleTime::new(i64::MIN, 1, 0).unwrap();
        assert!(difference(max, min).is_err());
        let a = SampleTime::new(1, 96000, 0).unwrap();
        assert_eq!(difference(a, time(0)).unwrap(), 1);
        assert_eq!(difference(time(0), a).unwrap(), -1);
        let b = SampleTime::new(1, 600, 0).unwrap();
        assert_eq!(difference(b, time(79)).unwrap(), 1);
        assert_eq!(difference(time(i64::MAX), time(i64::MAX - 1)).unwrap(), 1);
    }
}
