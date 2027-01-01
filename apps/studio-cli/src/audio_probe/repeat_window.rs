//! Coverage at rejection time, independent of any later mixed silence.
//! Raw timestamps can disagree with the end of a resampled packet.
use studio_core::audio::{ClockedInput, FRAMES};

#[derive(Default, Debug, PartialEq, Eq)]
pub(super) struct Windows {
    pub open: u64,
    pub occupied: u64,
    pub unavailable: u64,
    pub intact: u64,
}

impl Windows {
    /// Called only for an unmarked rejection matching the preceding
    /// accepted return after one equal-sized raw gap.
    pub(super) fn observe(&mut self, input: &ClockedInput, first: u64, size: u64, readable: u64) {
        let start = first - size;
        let mut open = 0;
        for at in (start..first).step_by(FRAMES) {
            let block = input.peek_coverage(at);
            let (oldest, latest) = block.retention_bounds();
            let len = (first - at).min(FRAMES as u64);
            // Unread holes and already-consumed samples both look missing
            // to the mixer. Only count holes inside retained history.
            let low = oldest.saturating_sub(at).min(len);
            let high = latest.saturating_sub(at).min(len).max(low);
            let holes = block
                .missing_ranges()
                .map(|r| {
                    let left = low.max(r.start as u64);
                    high.min(r.end as u64).saturating_sub(left)
                })
                .sum::<u64>();
            open += holes;
            self.occupied += high - low - holes;
            self.unavailable += len - (high - low);
        }
        self.open += open;
        // Count complete pairs per event, never by matching aggregate totals.
        self.intact += u64::from(open == size && readable == size);
    }

    pub(super) fn write(&self, out: &mut impl std::io::Write, name: &str) -> std::io::Result<()> {
        writeln!(
            out,
            "{name} rejected repeat windows: {} open, {} occupied, {} unavailable, {} intact pairs",
            self.open, self.occupied, self.unavailable, self.intact
        )
    }
}

#[cfg(test)]
mod tests {
    use super::super::EndpointStats;
    use super::*;

    #[test]
    fn full_return_can_follow_a_partly_consumed_hole() {
        let pcm = [[0.25; 2]; 128];
        let mut stats = EndpointStats::default();
        stats.dispatch.rejected = Some(Default::default());
        let mut input = ClockedInput::default();
        let mut out = [[0.0; 2]; FRAMES];
        for (first, consumed) in [(448, 32), (1100, 0)] {
            stats.observe(&mut input, first - 128, &pcm, false);
            stats.observe(&mut input, first + 128, &pcm, false);
            if consumed > 0 {
                assert_eq!(input.read(0, &mut out), 128);
            }
            stats.observe(&mut input, first + 128, &pcm, false);
        }
        assert_eq!(stats.dispatch.repeat_positions, Some([256, 0, 0]));
        assert_eq!(
            stats.dispatch.repeat_windows,
            Windows {
                open: 224,
                occupied: 0,
                unavailable: 32,
                intact: 1
            }
        );
        let mut report = Vec::new();
        stats.write_dequeue(&mut report, "system").unwrap();
        assert!(String::from_utf8(report).unwrap().contains(
            "system rejected repeat windows: 224 open, 0 occupied, 32 unavailable, 1 intact pairs\n"
        ));
    }

    #[test]
    fn multi_block_retention_wrap_and_occupied_positions_are_distinct() {
        let mut input = ClockedInput::default();
        // A 1024-frame candidate spanning the ring boundary. The first
        // 24 frames already have audio, the other 1000 are still holes.
        input.push(8500, &[[0.25; 2]; 1024], false).unwrap();
        input.push(10524, &[[0.5; 2]; 1024], false).unwrap();
        let mut windows = Windows::default();
        windows.observe(&input, 10524, 1024, 1024);
        assert_eq!(
            windows,
            Windows {
                open: 1000,
                occupied: 24,
                unavailable: 0,
                intact: 0
            }
        );
        windows.observe(&input, 10524, 1000, 999);
        assert_eq!(windows.intact, 0);
        let mut out = [[0.0; 2]; FRAMES];
        assert_eq!(input.read(9500, &mut out), 24);
        assert_eq!(out[..24], [[0.25; 2]; 24]);
    }

    #[test]
    fn expiration_and_absent_tail_do_not_create_open_positions() {
        let mut input = ClockedInput::default();
        input.push(0, &[[1.0; 2]; 128], false).unwrap();
        input.push(9600, &[[0.5; 2]; 128], false).unwrap();
        let mut windows = Windows::default();
        windows.observe(&input, 256, 256, 256);
        windows.observe(&input, 9856, 256, 256);
        assert_eq!(
            windows,
            Windows {
                open: 128,
                occupied: 128,
                unavailable: 256,
                intact: 0
            }
        );
    }
}
