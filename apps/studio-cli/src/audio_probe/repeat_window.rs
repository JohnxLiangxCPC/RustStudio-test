//! Coverage at rejection time, independent of any later mixed silence.
//! Raw timestamps can disagree with the end of a resampled packet.
use studio_core::audio::{ClockedInput, FRAMES, RejectionStats};

const LIMIT: usize = 64;

#[derive(Default, Debug, PartialEq, Eq)]
struct Snapshot {
    packet: u64,
    size: u64,
    alignment: (i128, bool),
    cursor_lead: Option<i128>,
    open: u64,
    occupied: u64,
    passed: u64,
    expired: u64,
    equal: u64,
    // Mutually exclusive differences against already-buffered stereo PCM.
    left_only: u64,
    right_only: u64,
    both: u64,
    consumed: u64,
    stale: u64,
    holes: u64,
    beyond: u64,
}

#[derive(Default, Debug, PartialEq, Eq)]
pub(super) struct Windows {
    pub open: u64,
    pub occupied: u64,
    pub unavailable: u64,
    pub intact: u64,
    // Gap start minus the preceding corrected end, and the return's restart flag.
    alignment: (i128, bool),
    rows: Option<Vec<Snapshot>>,
    omitted: u64,
}

impl Windows {
    pub(super) fn enable_trace(&mut self) {
        self.rows.get_or_insert_with(|| Vec::with_capacity(LIMIT));
    }

    /// Observe before a rejection can obscure the prior interpolation boundary.
    pub(super) fn observe_return(&mut self, gap: u64, end: u64, marked: bool) {
        if self.rows.is_some() {
            self.alignment = (i128::from(gap) - i128::from(end), marked);
        }
    }

    pub(super) fn confirms(&self, packet: u64, size: u64, total: u64) -> bool {
        self.omitted == 0
            && self.rows.as_ref().is_some_and(|rows| {
                rows.len() as u64 == total
                    && rows.iter().any(|r| r.packet == packet && r.size == size)
            })
    }

    pub(super) fn record(
        &mut self,
        input: &ClockedInput,
        packet: u64,
        first: u64,
        size: u64,
        before: RejectionStats,
        after: RejectionStats,
    ) -> [u64; 3] {
        let equal = after.equal - before.equal;
        let left_only = after.left_differs - before.left_differs;
        let right_only = after.right_differs - before.right_differs;
        let both = after.both_differ - before.both_differ;
        let different = left_only + right_only + both;
        let gap = self.observe(input, first, size, equal + different);
        if let Some(rows) = &mut self.rows {
            if rows.len() == LIMIT {
                self.omitted += 1;
            } else {
                let cursor = input.consumed_until();
                rows.push(Snapshot {
                    packet,
                    alignment: self.alignment,
                    cursor_lead: (cursor != 0).then(|| i128::from(first - size) - i128::from(cursor)),
                    equal,
                    left_only,
                    right_only,
                    both,
                    consumed: after.consumed - before.consumed,
                    stale: after.expired - before.expired,
                    holes: after.holes - before.holes,
                    beyond: after.beyond - before.beyond,
                    ..gap
                });
            }
        }
        [equal, different, size - equal - different]
    }

    /// Called only for an unmarked rejection matching the preceding
    /// accepted return after one equal-sized raw gap.
    fn observe(&mut self, input: &ClockedInput, first: u64, size: u64, readable: u64) -> Snapshot {
        let start = first - size;
        let mut gap = Snapshot {
            size,
            passed: input.consumed_until().saturating_sub(start).min(size),
            ..Snapshot::default()
        };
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
            if at == start {
                gap.expired = oldest.saturating_sub(start).min(size) - gap.passed;
            }
            gap.open += holes;
            gap.occupied += high - low - holes;
            self.unavailable += len - (high - low);
        }
        self.open += gap.open;
        self.occupied += gap.occupied;
        // Count complete pairs per event, never by matching aggregate totals.
        self.intact += u64::from(gap.open == size && readable == size);
        gap
    }

    pub(super) fn write(&self, out: &mut impl std::io::Write, name: &str) -> std::io::Result<()> {
        writeln!(
            out,
            "{name} rejected repeat windows: {} open, {} occupied, {} unavailable, {} intact pairs",
            self.open, self.occupied, self.unavailable, self.intact
        )?;
        if let Some(rows) = &self.rows {
            writeln!(
                out,
                "{name} repeat snapshots: {} retained, {} omitted",
                rows.len(),
                self.omitted
            )?;
            for r in rows {
                let pending = r.size - r.open - r.occupied - r.passed - r.expired;
                let different = r.left_only + r.right_only + r.both;
                writeln!(
                    out,
                    "{name} repeat snapshot: packet {} for {} frames, gap {} open, {} occupied, {} passed, {} expired, {pending} pending, return {} equal, {} different, {} passed, {} expired, {} holes, {} pending",
                    r.packet, r.size, r.open, r.occupied, r.passed, r.expired,
                    r.equal, different, r.consumed, r.stale, r.holes, r.beyond
                )?;
                writeln!(
                    out,
                    "{name} repeat channels: packet {}, {} left only, {} right only, {} both differ",
                    r.packet, r.left_only, r.right_only, r.both
                )?;
                let lead = r
                    .cursor_lead
                    .map_or_else(|| "unread".into(), |n| n.to_string());
                writeln!(
                    out,
                    "{name} repeat alignment: packet {}, gap minus corrected end {}, gap minus cursor {lead}, marked return {}",
                    r.packet, r.alignment.0, r.alignment.1
                )?;
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::super::EndpointStats;
    use super::*;

    #[test]
    fn snapshot_separates_passed_gap_and_partly_read_return() {
        for (gap, passed, consumed) in [(448, 32, 0), (320, 128, 32), (608, 0, 0)] {
            let mut stats = EndpointStats::default();
            stats.dispatch.rejected = Some(Default::default());
            stats.dispatch.repeat_windows.enable_trace();
            let mut input = ClockedInput::default();
            let pcm = [[0.25; 2]; 128];
            stats.observe(&mut input, gap - 128, &[[0.5; 2]; 128], false);
            stats.observe(&mut input, gap + 128, &pcm, false);
            let mut out = [[0.0; 2]; FRAMES];
            input.read(0, &mut out);
            stats.observe(&mut input, gap + 128, &[[-0.25; 2]; 128], false);
            let trace = &stats.dispatch.repeat_windows;
            let row = &trace.rows.as_ref().unwrap()[0];
            assert_eq!((row.packet, row.size), (2, 128));
            assert_eq!(row.cursor_lead, Some(i128::from(gap) - 480));
            assert_eq!(row.alignment, (0, false));
            assert_eq!((row.passed, row.open), (passed, 128 - passed));
            assert_eq!((row.consumed, row.both), (consumed, 128 - consumed));
            assert_eq!(row.left_only + row.right_only, 0);
            assert_eq!(trace.intact, u64::from(passed == 0));
            assert_eq!(input.consumed_until(), 480);
            let prior = gap.saturating_sub(480).min(128);
            assert_eq!(input.read(480, &mut out) as u64, prior + 128 - consumed);
            for (i, sample) in out.iter().enumerate() {
                let at = 480 + i as u64;
                let expected = if (gap - 128..gap).contains(&at) {
                    0.5
                } else if (gap + 128..gap + 256).contains(&at) {
                    0.25
                } else {
                    0.0
                };
                assert_eq!(*sample, [expected; 2]);
            }
        }
    }

    #[test]
    fn repeated_channels_partition_only_the_current_rejection_without_replacing_pcm() {
        let mut stats = EndpointStats::default();
        stats.dispatch.rejected = Some(Default::default());
        stats.dispatch.repeat_windows.enable_trace();
        let mut input = ClockedInput::default();
        let pcm = [[0.25, -0.25]; 128];
        let mut changed = pcm;
        changed[11..30].fill([0.5, -0.25]);
        changed[30..61].fill([0.25, 0.5]);
        changed[61..].fill([-0.25, 0.25]);
        for (start, repeat) in [(0, &changed), (384, &pcm)] {
            stats.observe(&mut input, start, &pcm, false);
            stats.observe(&mut input, start + 256, &pcm, false);
            stats.observe(&mut input, start + 256, repeat, false);
        }
        assert_eq!(stats.dispatch.repeat_positions, Some([139, 117, 0]));
        let mut report = Vec::new();
        let trace = &stats.dispatch.repeat_windows;
        trace.write(&mut report, "system").unwrap();
        let text = String::from_utf8(report).unwrap();
        assert!(text.contains("return 11 equal, 117 different"));
        assert!(text.contains("packet 2, 19 left only, 31 right only, 67 both differ"));
        assert!(text.contains("packet 5, 0 left only, 0 right only, 0 both differ"));
        let mut out = [[0.0; 2]; FRAMES];
        input.read(0, &mut out);
        assert_eq!(out[128..256], [[0.0; 2]; 128]);
        assert_eq!(out[256..384], pcm);
    }

    #[test]
    fn bounded_history_preserves_totals_after_limit() {
        let mut stats = EndpointStats::default();
        stats.dispatch.rejected = Some(Default::default());
        stats.dispatch.repeat_windows.enable_trace();
        let mut input = ClockedInput::default();
        let pcm = [[0.25; 2]; 128];
        for i in 0..LIMIT as u64 + 2 {
            for at in [0, 256, 256] {
                stats.observe(&mut input, 384 * i + at, &pcm, false);
            }
        }
        let trace = &stats.dispatch.repeat_windows;
        assert_eq!(trace.rows.as_ref().unwrap().len(), LIMIT);
        assert_eq!(trace.omitted, 2);
        assert_eq!(trace.intact, LIMIT as u64 + 2);
        let mut report = Vec::new();
        trace.write(&mut report, "system").unwrap();
        let text = String::from_utf8(report).unwrap();
        assert!(text.contains("system repeat snapshots: 64 retained, 2 omitted"));
        assert_eq!(text.matches("system repeat snapshot: packet ").count(), LIMIT);
        assert_eq!(text.matches("system repeat channels: packet ").count(), LIMIT);
        assert_eq!(text.matches("system repeat alignment: packet ").count(), LIMIT);
    }

    #[test]
    fn previous_interpolation_end_is_sampled_before_the_return_resets_it() {
        let mut stats = EndpointStats::default();
        stats.dispatch.rejected = Some(Default::default());
        stats.dispatch.repeat_windows.enable_trace();
        let mut input = ClockedInput::default();
        let pcm = [[0.25; 2]; 128];
        stats.observe(&mut input, 0, &pcm, false);
        stats.observe(&mut input, 129, &pcm, false);
        assert_eq!(input.corrected_end(), Some(256));
        stats.observe(&mut input, 385, &pcm, true);
        stats.observe(&mut input, 385, &pcm, false);
        assert_eq!(input.corrected_end(), Some(513));
        let mut report = Vec::new();
        stats.write_dequeue(&mut report, "system").unwrap();
        assert!(String::from_utf8(report).unwrap().contains(
            "system repeat alignment: packet 3, gap minus corrected end 1, gap minus cursor unread, marked return true"
        ));
    }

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
                intact: 1,
                ..Windows::default()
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
                intact: 0,
                ..Windows::default()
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
        let old = windows.observe(&input, 256, 256, 256);
        assert_eq!((old.expired, old.passed), (128, 0));
        let tail = windows.observe(&input, 9856, 256, 256);
        assert_eq!((tail.expired, tail.passed), (0, 0));
        assert_eq!(
            windows,
            Windows {
                open: 128,
                occupied: 128,
                unavailable: 256,
                intact: 0,
                ..Windows::default()
            }
        );
    }
}
