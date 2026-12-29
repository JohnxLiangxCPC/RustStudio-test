//! Optional, per-second mixer observations for matching an external Linux
//! profiler. Use a caller-supplied monotonic epoch and never print absolute time.
use super::Levels;
use std::io;
use studio_core::audio::InterruptionStats;
use studio_platform::linux::audio::GraphTime;

const RATE: u64 = studio_media::SAMPLE_RATE as u64;

#[derive(Default)]
struct Snapshot {
    missing: [u64; 3],
    returns: InterruptionStats,
}

pub(super) struct Series {
    reference: i128,
    rows: Vec<Snapshot>,
}

impl Series {
    pub(super) fn requested(seconds: u32) -> io::Result<Option<Self>> {
        let Some(raw) = std::env::var_os("RUSTSTUDIO_MIX_EPOCH_NS") else {
            return Ok(None);
        };
        let epoch = raw.to_str().and_then(|v| v.parse().ok()).unwrap_or(0);
        Self::new(seconds, epoch, GraphTime::monotonic_ns()).map(Some)
    }

    fn new(seconds: u32, epoch: u64, now: u64) -> io::Result<Self> {
        if epoch == 0 || epoch > now || !(1..=28_800).contains(&seconds) {
            return Err(io::Error::other(
                "invalid mixer trace reference or duration",
            ));
        }
        Ok(Self {
            reference: (i128::from(epoch) * i128::from(RATE) + 500_000_000) / 1_000_000_000,
            rows: Vec::with_capacity(seconds as usize),
        })
    }

    pub(super) fn observe(&mut self, levels: &Levels) {
        let end = (self.rows.len() as u64 + 1) * RATE;
        let [system, mic] = levels.received;
        self.rows.push(Snapshot {
            missing: [
                end - system,
                end - mic,
                levels.control.both_missing_frames(),
            ],
            returns: levels.shared.interruptions(),
        });
    }

    pub(super) fn write(&self, first: u64, mut out: impl io::Write) -> io::Result<()> {
        let origin = i128::from(first) - self.reference;
        writeln!(
            out,
            "Mix series: {} seconds, origin {origin} frames from reference",
            self.rows.len()
        )?;
        let zero = Snapshot::default();
        let mut previous = &zero;
        for (i, row) in self.rows.iter().enumerate() {
            // A return belongs to the second that confirmed it. Its wait can
            // include earlier seconds, so never split it at a bucket edge.
            let [system, mic, both] = std::array::from_fn(|j| row.missing[j] - previous.missing[j]);
            writeln!(
                out,
                "Mix second {i}: {system} system, {mic} microphone, {both} both missing, {} starts, {} confirmed, {} wait frames",
                row.returns.episodes - previous.returns.episodes,
                row.returns.confirmed - previous.returns.confirmed,
                row.returns.total_wait_frames - previous.returns.total_wait_frames
            )?;
            previous = row;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn use_graph_rounding_and_preserve_signed_offsets() {
        let trace = Series::new(1, 31_250, 31_250).unwrap();
        let mut output = Vec::new();
        trace.write(1, &mut output).unwrap();
        assert_eq!(
            output,
            b"Mix series: 0 seconds, origin -1 frames from reference\n"
        );
        assert!(Series::new(1, 0, 1).is_err());
        assert!(Series::new(1, 2, 1).is_err());
        assert!(Series::new(28_801, 1, 1).is_err());
    }

    #[test]
    fn charge_the_entire_wait_to_the_confirmation_second() {
        let mut trace = Series::new(2, 1, 1).unwrap();
        let levels = Levels {
            received: [RATE - 5, RATE],
            ..Levels::default()
        };
        trace.observe(&levels);
        trace.rows[0].returns.episodes = 1;
        trace.rows.push(Snapshot {
            missing: [5, 1, 0],
            returns: InterruptionStats {
                episodes: 1,
                confirmed: 1,
                total_wait_frames: 7,
                max_wait_frames: 7,
                brief_return_frames: 1,
            },
        });
        let mut output = Vec::new();
        trace.write(0, &mut output).unwrap();
        assert_eq!(
            String::from_utf8(output).unwrap(),
            "Mix series: 2 seconds, origin 0 frames from reference\n\
             Mix second 0: 5 system, 0 microphone, 0 both missing, 1 starts, 0 confirmed, 0 wait frames\n\
             Mix second 1: 0 system, 1 microphone, 0 both missing, 0 starts, 1 confirmed, 7 wait frames\n"
        );
    }
}
