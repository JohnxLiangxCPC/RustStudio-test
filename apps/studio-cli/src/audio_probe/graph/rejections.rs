//! Retain failed input clock pushes in delivery order, even at repeated starts.
use super::{Boundary, DispatchTiming, EmptySpan, GapReasons, MAX_GAPS};
use std::io::{self, Write};
use std::ops::Range;

fn coverage(span: Range<u64>, recording: &Range<u64>, losses: &[Range<u64>]) -> (u64, u64) {
    let start = span.start.max(recording.start);
    let end = span.end.min(recording.end);
    if start >= end {
        return (0, 0);
    }
    let first = losses.partition_point(|loss| loss.end <= start);
    let missing = losses[first..]
        .iter()
        .take_while(|loss| loss.start < end)
        .map(|loss| end.min(loss.end) - start.max(loss.start))
        .sum();
    (end - start, missing)
}

struct Rejection {
    packet: u64,
    first: u64,
    frames: u64,
    cycle: u64,
    prior: Option<(u64, u64, u64)>,
    dispatch: Option<DispatchTiming>,
    reasons: GapReasons,
    empty: EmptySpan,
}

#[derive(Default)]
pub(super) struct Trace {
    previous: Option<(u64, u64, u64, u64)>,
    pending: Option<(u64, DispatchTiming)>,
    rows: Vec<Rejection>,
    omitted: u64,
    omitted_frames: u128,
}

impl Trace {
    pub(super) fn enabled() -> Self {
        Self {
            rows: Vec::with_capacity(MAX_GAPS),
            ..Self::default()
        }
    }

    // The clock decision arrives after the dispatch measurement. Do not
    // retain the full native sample or read the scheduler a second time.
    pub(super) fn note_dispatch(&mut self, packet: u64, timing: DispatchTiming) {
        self.pending = Some((packet, timing));
    }

    pub(super) fn observe(&mut self, packet: u64, accepted: bool, edge: &Boundary) {
        let pending = self.pending.take();
        let cycle = edge.graph.cycle;
        let previous = self
            .previous
            .replace((packet, edge.first, cycle, edge.frames));
        if accepted {
            return;
        }
        if self.rows.len() == MAX_GAPS {
            self.omitted += 1;
            self.omitted_frames += u128::from(edge.frames);
            return;
        }
        let prior = previous.and_then(|(number, first, tick, frames)| {
            (packet.checked_sub(1) == Some(number)).then_some((first, tick, frames))
        });
        self.rows.push(Rejection {
            packet,
            first: edge.first,
            frames: edge.frames,
            cycle,
            prior,
            dispatch: pending.and_then(|(index, timing)| {
                (index == packet && prior.is_some()).then_some(timing)
            }),
            reasons: edge.native.reasons,
            empty: edge.native.empty_span,
        });
    }

    // Compare positions after capture. Repeated or reversed starts can describe
    // the same frames, including PCM already supplied by an accepted packet.
    pub(super) fn mix_overlap(
        &self,
        origin: u64,
        expected: u64,
        rejected: u64,
        raw_frames: u64,
        missing: u64,
        losses: &[std::ops::Range<u64>],
    ) -> Option<(u64, u64)> {
        if self.omitted != 0 || self.rows.len() as u64 != rejected {
            return None;
        }
        let end = origin.checked_add(expected)?;
        let mut cursor = origin;
        let mut total = 0;
        for loss in losses {
            if loss.start < cursor || loss.is_empty() || loss.end > end {
                return None;
            }
            total += loss.end - loss.start;
            cursor = loss.end;
        }
        if total != missing {
            return None;
        }
        let mut rows: Vec<_> = self.rows.iter().collect();
        rows.sort_unstable_by_key(|row| row.first);
        cursor = origin;
        let mut raw = 0u64;
        let mut positions = 0;
        let mut overlap = 0;
        for row in rows {
            raw = raw.checked_add(row.frames)?;
            let start = row.first.max(cursor);
            let stop = row.first.checked_add(row.frames)?.min(end);
            if start >= stop {
                continue;
            }
            let (inside, lost) = coverage(start..stop, &(origin..end), losses);
            positions += inside;
            overlap += lost;
            cursor = stop;
        }
        (raw == raw_frames).then_some((positions, overlap))
    }

    // Called only after mix_overlap has verified the entire loss map. Match
    // the three adjacent pushes, not just a timestamp that can recur later.
    pub(super) fn write_repeat_mix(
        &self,
        out: &mut impl Write,
        name: &str,
        dispatch: &super::super::Dispatch,
        recording: Range<u64>,
        losses: &[Range<u64>],
    ) -> io::Result<()> {
        let repeats = dispatch.rejected_repeat_after_gap;
        let gaps = dispatch.graph.trace.as_deref().unwrap_or_default();
        if repeats == 0 {
            return Ok(());
        }
        let mut pairs = Vec::new();
        for gap in gaps {
            let Some([prior, returned]) = gap.late else {
                continue;
            };
            if !prior.accepted
                || !returned.accepted
                || gap.following_late.is_none_or(|p| p.accepted)
                || gap.missing != gap.prior_frames
            {
                continue;
            }
            let Some(row) = self.rows.iter().find(|row| {
                row.packet.checked_sub(1) == Some(gap.packet)
                    && row.frames == gap.missing
                    && !row.reasons.marked()
                    && gap.first_missing.checked_add(gap.missing) == Some(row.first)
                    && row.prior == Some((row.first, gap.after, row.frames))
            }) else {
                continue;
            };
            let before = coverage(gap.first_missing..row.first, &recording, losses);
            let repeated = coverage(row.first..row.first + row.frames, &recording, losses);
            pairs.push((row, before, repeated));
        }
        // Once the detailed gap table is full, the independent rejection
        // snapshots still identify adjacent accepted returns by packet ID.
        if gaps.len() == MAX_GAPS {
            let last = gaps[MAX_GAPS - 1].packet;
            for row in &self.rows {
                if row.packet.saturating_sub(1) <= last
                    || row.reasons.marked()
                    || !dispatch
                        .repeat_windows
                        .confirms(row.packet, row.frames, repeats)
                    || !row
                        .prior
                        .is_some_and(|(start, _, size)| start == row.first && size == row.frames)
                {
                    continue;
                }
                let Some(start) = row.first.checked_sub(row.frames) else {
                    continue;
                };
                let before = coverage(start..row.first, &recording, losses);
                let repeated = coverage(row.first..row.first + row.frames, &recording, losses);
                pairs.push((row, before, repeated));
            }
        }
        if pairs.len() as u64 != repeats {
            return writeln!(out, "{name} repeat coverage unavailable (incomplete trace).");
        }
        for (row, (before, lost), (repeated, missing)) in pairs {
            let packet = row.packet;
            writeln!(
                out,
                "{name} repeat coverage at packet {packet}: preceding gap {lost} of {before} frames missing, repeated position {missing} of {repeated} frames missing."
            )?;
            // A repeated sample position alone does not imply an identical
            // graph clock. Avoid inferring a shared callback or equal PCM.
            if row.prior.is_some_and(|(_, tick, _)| tick == row.cycle) {
                write!(
                    out,
                    "{name} packet {packet} and the preceding accepted packet shared a PipeWire clock reading."
                )?;
                if lost == row.frames && repeated == row.frames && missing == 0 {
                    write!(
                        out,
                        " The preceding {lost} frames were missing. The repeated range was fully present."
                    )?;
                }
                writeln!(out)?;
            }
        }
        Ok(())
    }

    pub(super) fn write(&self, out: &mut impl Write, name: &str, origin: u64) -> io::Result<()> {
        writeln!(
            out,
            "{name} clock rejections: {} retained, {} omitted, {} omitted frames",
            self.rows.len(),
            self.omitted,
            self.omitted_frames
        )?;
        for row in &self.rows {
            write!(
                out,
                "{name} clock rejection: packet {} starts {} for {} frames, cycle {}, steps ",
                row.packet,
                i128::from(row.first) - i128::from(origin),
                row.frames,
                row.cycle
            )?;
            if let Some((first, tick, _)) = row.prior {
                write!(
                    out,
                    "start {} cycle {}",
                    i128::from(row.first) - i128::from(first),
                    i128::from(row.cycle) - i128::from(tick)
                )?;
            } else {
                write!(out, "unavailable")?;
            }
            writeln!(
                out,
                ", reasons {}, empty {}",
                row.reasons,
                row.empty.relative_to(row.first)
            )?;
            write!(out, "{name} rejection dispatch: packet {}, ", row.packet)?;
            super::write_scheduler(out, row.dispatch)?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::super::{GraphTime, LateFrames, Stats};
    use super::{EmptySpan, MAX_GAPS, Trace};

    fn clock(cycle: u64) -> GraphTime {
        GraphTime {
            cycle,
            ticks: cycle,
            rate: (1, 48_000),
        }
    }

    #[test]
    fn rejection_indices_do_not_merge_duplicate_or_reversed_clocks() {
        let mut stats = Stats::default();
        stats.enable_trace();
        let late = LateFrames::default();
        for (i, first, cycle) in [(0, 128, 500), (1, 128, 500), (2, 96, 628)] {
            stats.observe(clock(cycle), first, 128);
            stats.observe_late(i, i == 0, late, late);
        }
        let mut out = Vec::new();
        stats.write_report(&mut out, "system", 0, 160).unwrap();
        let text = String::from_utf8(out).unwrap();
        assert!(text.contains("system clock rejections: 2 retained, 0 omitted, 0 omitted frames"));
        assert!(
            text.contains("packet 1 starts -32 for 128 frames, cycle 500, steps start 0 cycle 0")
        );
        assert!(
            text.contains(
                "packet 2 starts -64 for 128 frames, cycle 628, steps start -32 cycle 128"
            )
        );
    }

    #[test]
    fn rejection_uses_only_its_own_adjacent_dispatch() {
        let mut trace = Trace::enabled();
        let edge = Stats::test_boundary(clock(128), 128, 128);
        let timing = super::DispatchTiming {
            elapsed: std::time::Duration::from_nanos(100),
            runtime_ns: 27,
            runnable_wait_ns: 0,
            timeslices: 2,
        };
        trace.observe(0, true, &edge);
        trace.note_dispatch(1, timing);
        trace.observe(1, false, &edge);
        trace.note_dispatch(2, timing);
        trace.observe(2, true, &edge);
        trace.observe(3, false, &edge);
        trace.note_dispatch(3, timing);
        trace.observe(4, false, &edge);
        trace.note_dispatch(6, timing);
        trace.observe(6, false, &edge);
        assert_eq!(trace.rows[0].dispatch, Some(timing));
        assert!(trace.rows[1..].iter().all(|row| row.dispatch.is_none()));
        let mut out = Vec::new();
        trace.write(&mut out, "system", 0).unwrap();
        let text = String::from_utf8(out).unwrap();
        assert!(text.contains(
            "system rejection dispatch: packet 1, elapsed 100 ns, CPU 27 ns, runnable wait 0 ns, timeslices 2"
        ));
        assert!(text.contains("system rejection dispatch: packet 6, unavailable"));
    }

    #[test]
    fn rejected_duplicate_keeps_old_pcm_and_does_not_fill_a_later_empty_span() {
        use super::super::super::EndpointStats;
        use studio_core::audio::{ClockedInput, FRAMES};

        for skip in [false, true] {
            let mut endpoint = EndpointStats::default();
            endpoint.dispatch.graph.enable_trace();
            let mut input = ClockedInput::default();
            for (i, start) in [0, 0, 128, 256, 384].into_iter().enumerate() {
                if skip && start == 128 {
                    continue;
                }
                let mut edge = Stats::test_boundary(clock(start), start, 128);
                let marked = skip && start == 256;
                if marked {
                    edge.native.reasons = super::GapReasons::EMPTY_SIZED;
                    edge.native.empty_span = EmptySpan::Positioned {
                        first: 128,
                        frames: 128,
                        chunks: 1,
                    };
                }
                endpoint.dispatch.graph.observe_boundary(edge);
                let sample = if i == 1 { -0.5 } else { 0.5 };
                endpoint.observe(&mut input, start, &[[sample; 2]; 128], marked);
            }
            let trace = &endpoint.dispatch.graph.rejections;
            assert_eq!(endpoint.rejected_frames, 128);
            assert_eq!(trace.rows.len(), 1);
            assert_eq!(trace.rows[0].packet, 1);
            assert_eq!(trace.rows[0].first, 0);
            assert_eq!(trace.rows[0].empty, EmptySpan::None);
            let mut output = [[0.0; 2]; FRAMES];
            let received = input.read(0, &mut output);
            assert_eq!(received, if skip { FRAMES - 128 } else { FRAMES });
            for (i, frame) in output.iter().enumerate() {
                let missing = skip && (128..256).contains(&i);
                assert_eq!(*frame, if missing { [0.0; 2] } else { [0.5; 2] });
            }
        }
    }

    #[test]
    fn mix_overlap_counts_unique_positions_inside_the_recording() {
        let mut trace = Trace::enabled();
        for (i, start) in [38, 12, 22, 12, 52, 0].into_iter().enumerate() {
            trace.observe(i as u64, false, &Stats::test_boundary(clock(900), start, 12));
        }
        // Clipped union [16, 34) and [38, 48). The loss at [34, 38)
        // touches both ranges without covering any rejected positions.
        assert_eq!(
            trace.mix_overlap(16, 32, 6, 72, 13, &[16..20, 34..38, 43..48]),
            Some((28, 9))
        );
        assert_eq!(trace.mix_overlap(16, 32, 6, 72, 0, &[]), Some((28, 0)));
        assert_eq!(trace.mix_overlap(80, 10, 6, 72, 0, &[]), Some((0, 0)));
        assert_eq!(trace.rows[0].first, 38);
    }

    #[test]
    fn mix_overlap_requires_complete_consistent_ranges_and_totals() {
        let mut trace = Trace::enabled();
        trace.observe(0, false, &Stats::test_boundary(clock(900), 16, 10));
        assert_eq!(trace.mix_overlap(16, 32, 2, 10, 0, &[]), None);
        assert_eq!(trace.mix_overlap(16, 32, 1, 9, 0, &[]), None);
        assert_eq!(trace.mix_overlap(16, 32, 1, 10, 1, &[]), None);
        assert_eq!(trace.mix_overlap(u64::MAX, 1, 1, 10, 0, &[]), None);
        for losses in [[16..19, 18..21], [15..18, 18..21], [17..20, 46..49]] {
            assert_eq!(trace.mix_overlap(16, 32, 1, 10, 6, &losses), None);
        }
        trace.rows[0].first = u64::MAX;
        assert_eq!(trace.mix_overlap(16, 32, 1, 10, 0, &[]), None);
    }

    #[test]
    fn report_a_repeated_start_even_when_the_mix_has_no_loss() {
        use super::super::super::AudioReport;
        use super::super::recording_waits;

        let mut report = AudioReport {
            expected: 480,
            rates: Default::default(),
            levels: Default::default(),
            stats: Default::default(),
            skips: Default::default(),
            gaps: Default::default(),
            late: Default::default(),
        };
        report.levels.received = [480, 480];
        report.levels.origin = Some(40);
        let source = &mut report.stats[1];
        source.rejected = 1;
        source.rejected_frames = 128;
        let edge = Stats::test_boundary(clock(500), 40, 128);
        let trace = &mut source.dispatch.graph.rejections;
        trace.observe(0, true, &edge);
        trace.observe(1, false, &edge);
        let mut out = Vec::new();
        recording_waits(&mut out, &report).unwrap();
        assert_eq!(
            out,
            b"Microphone rejected packet overlap unavailable (incomplete trace).\n"
        );
        report.levels.input_masks = Some(std::array::from_fn(|_| {
            studio_core::audio::SharedGaps::traced_input()
        }));
        out.clear();
        recording_waits(&mut out, &report).unwrap();
        assert_eq!(
            out,
            b"Microphone rejected packets covered 128 distinct frame positions within the recording. Of these, 0 were missing from this input in the mix.\n"
        );
    }

    #[test]
    fn repeat_mix_clips_gap_and_return_separately_and_requires_complete_pairs() {
        use super::super::super::EndpointStats;
        use studio_core::audio::ClockedInput;

        let mut endpoint = EndpointStats::default();
        endpoint.dispatch.graph.enable_trace();
        let mut input = ClockedInput::default();
        for start in [0, 256, 256, 256, 384] {
            let edge = Stats::test_boundary(clock(start), start, 128);
            endpoint.dispatch.graph.observe_boundary(edge);
            endpoint.observe(&mut input, start, &[[0.5; 2]; 128], false);
        }
        assert_eq!(endpoint.rejected, 2);
        assert_eq!(endpoint.dispatch.rejected_repeat_after_gap, 1);
        let dispatch = &mut endpoint.dispatch;
        let trace = &dispatch.graph.rejections;
        let losses = [200..260, 299..300];
        assert_eq!(
            trace.mix_overlap(200, 100, 2, 256, 61, &losses),
            Some((44, 5))
        );
        let mut out = Vec::new();
        trace
            .write_repeat_mix(&mut out, "System audio", dispatch, 200..300, &losses)
            .unwrap();
        assert_eq!(
            out,
            b"System audio repeat coverage at packet 2: preceding gap 56 of 56 frames missing, repeated position 5 of 44 frames missing.\nSystem audio packet 2 and the preceding accepted packet shared a PipeWire clock reading.\n"
        );
        out.clear();
        dispatch.graph.trace = None;
        trace
            .write_repeat_mix(&mut out, "Microphone", dispatch, 200..300, &losses)
            .unwrap();
        assert_eq!(
            out,
            b"Microphone repeat coverage unavailable (incomplete trace).\n"
        );
        out.clear();
        dispatch.rejected_repeat_after_gap = 0;
        trace
            .write_repeat_mix(&mut out, "Microphone", dispatch, 200..300, &losses)
            .unwrap();
        assert!(out.is_empty());
    }

    #[test]
    fn report_same_clock_separately_from_full_coverage_and_later_ticks() {
        use super::super::super::EndpointStats;
        use studio_core::audio::ClockedInput;

        let mut endpoint = EndpointStats::default();
        endpoint.dispatch.graph.enable_trace();
        let mut input = ClockedInput::default();
        for (index, start) in [0, 256, 256, 384, 640, 640].into_iter().enumerate() {
            let cycle = if index == 5 { 768 } else { start };
            let edge = Stats::test_boundary(clock(cycle), start, 128);
            endpoint.dispatch.graph.observe_boundary(edge);
            endpoint.observe(&mut input, start, &[[0.5; 2]; 128], false);
        }
        let dispatch = &endpoint.dispatch;
        let trace = &dispatch.graph.rejections;
        let losses = [128..256, 512..640];
        let mut out = Vec::new();
        trace
            .write_repeat_mix(&mut out, "Mic", dispatch, 0..768, &losses)
            .unwrap();
        let text = String::from_utf8(out).unwrap();
        assert_eq!(text.matches("repeat coverage at packet").count(), 2);
        assert_eq!(text.matches("shared a PipeWire clock reading").count(), 1);
        assert!(text.contains(
            "Mic packet 2 and the preceding accepted packet shared a PipeWire clock reading. The preceding 128 frames were missing. The repeated range was fully present."
        ));

        let mut out = Vec::new();
        trace
            .write_repeat_mix(&mut out, "Mic", dispatch, 128..350, &losses[..1])
            .unwrap();
        let text = String::from_utf8(out).unwrap();
        assert!(text.contains("shared a PipeWire clock reading"));
        assert!(!text.contains("fully present"));
    }

    #[test]
    fn repeat_after_full_gap_history_requires_independent_snapshot() {
        use super::super::super::EndpointStats;
        use studio_core::audio::ClockedInput;

        let mut endpoint = EndpointStats::default();
        endpoint.dispatch.graph.enable_trace();
        endpoint.dispatch.rejected = Some(Default::default());
        endpoint.dispatch.repeat_windows.enable_trace();
        let mut input = ClockedInput::default();
        let last = MAX_GAPS as u64 + 1;
        for index in (0..=last).chain([last]) {
            let start = index * 256;
            let edge = Stats::test_boundary(clock(start), start, 128);
            endpoint.dispatch.graph.observe_boundary(edge);
            endpoint.observe(&mut input, start, &[[0.5; 2]; 128], false);
        }
        assert_eq!(endpoint.rejected, 1);
        let dispatch = &mut endpoint.dispatch;
        assert_eq!(dispatch.graph.trace.as_ref().unwrap().len(), MAX_GAPS);
        let trace = &dispatch.graph.rejections;
        let losses = [16512..16640, 16645..16649];
        let mut out = Vec::new();
        trace
            .write_repeat_mix(&mut out, "Mic", dispatch, 0..16768, &losses)
            .unwrap();
        assert_eq!(
            out,
            b"Mic repeat coverage at packet 66: preceding gap 128 of 128 frames missing, repeated position 4 of 128 frames missing.\nMic packet 66 and the preceding accepted packet shared a PipeWire clock reading.\n"
        );
        dispatch.repeat_windows = Default::default();
        out.clear();
        trace
            .write_repeat_mix(&mut out, "Mic", dispatch, 0..16768, &losses)
            .unwrap();
        assert_eq!(out, b"Mic repeat coverage unavailable (incomplete trace).\n");
    }

    #[test]
    fn rejection_trace_has_its_own_limit_and_signed_empty_offsets() {
        let mut trace = Trace::enabled();
        let mut edge = Stats::test_boundary(clock(900), 512, 128);
        edge.native.reasons = super::GapReasons::EMPTY_SIZED;
        edge.native.empty_span = EmptySpan::Positioned {
            first: 384,
            frames: 128,
            chunks: 1,
        };
        for index in 0..MAX_GAPS as u64 + 2 {
            trace.observe(index, false, &edge);
        }
        assert_eq!(trace.rows.len(), MAX_GAPS);
        assert_eq!(trace.omitted, 2);
        assert_eq!(trace.omitted_frames, 256);
        assert_eq!(trace.mix_overlap(0, 1024, 64, 8192, 0, &[]), None);
        let mut out = Vec::new();
        trace.write(&mut out, "microphone", 0).unwrap();
        let text = String::from_utf8(out).unwrap();
        assert!(text.contains("steps unavailable"));
        assert!(text.contains("empty 1 chunks 128 frames at -128"));
    }
}
