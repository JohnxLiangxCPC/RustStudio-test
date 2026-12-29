//! Classify missing mix frames after capture, without collecting more worker samples.
use super::super::AudioReport;
use super::DispatchTiming;
use std::io::{self, Write};
use std::ops::Range;

struct Jump {
    range: Range<u64>,
    prior: u64,
    timing: Option<DispatchTiming>,
}

#[derive(Default, Debug, PartialEq)]
struct Counts {
    long: u64,
    shorter: u64,
    // Subset of shorter. Missing schedstat samples stay in unknown.
    zero: u64,
    // Trace index, then the actual dispatch interval on the shared capture worker.
    delayed: Option<(usize, DispatchTiming)>,
    unknown: u64,
    ambiguous: u64,
    unmatched: u64,
}

impl Counts {
    fn total(&self) -> u64 {
        self.long + self.shorter + self.unknown + self.ambiguous + self.unmatched
    }

    fn add(&mut self, jumps: &[Jump], at: u64, frames: u64) {
        let mut matches = jumps
            .iter()
            .enumerate()
            .filter(|(_, jump)| jump.range.contains(&at));
        let Some((index, jump)) = matches.next() else {
            self.unmatched += frames;
            return;
        };
        if matches.next().is_some() {
            self.ambiguous += frames;
        } else if let Some(timing) = jump.timing.filter(|_| jump.prior > 0) {
            let ns = timing.runnable_wait_ns;
            if u128::from(ns) * u128::from(studio_media::SAMPLE_RATE)
                >= u128::from(jump.prior) * 1_000_000_000
            {
                self.long += frames;
            } else {
                self.shorter += frames;
                if ns == 0 {
                    self.zero += frames;
                }
                // A stopped worker can spend very little time runnable. Compare
                // full periods without rounding, and break ties by trace order
                // even if a clock reset reversed the order of the mix positions.
                if timing.elapsed.as_nanos() * u128::from(studio_media::SAMPLE_RATE)
                    >= u128::from(jump.prior) * 2_000_000_000
                    && self.delayed.is_none_or(|(old_index, old)| {
                        timing.elapsed > old.elapsed
                            || (timing.elapsed == old.elapsed && index < old_index)
                    })
                {
                    self.delayed = Some((index, timing));
                }
            }
        } else {
            self.unknown += frames;
        }
    }

    fn write(&self, out: &mut impl Write, name: &str, kind: &str) -> io::Result<()> {
        if self.total() > 0 {
            writeln!(
                out,
                "{name} capture wait overlap for {} {kind} missing frames. At least one packet period {}, shorter {}, unmeasured {}, ambiguous timestamp gap {}, no timestamp gap {}.",
                self.total(),
                self.long,
                self.shorter,
                self.unknown,
                self.ambiguous,
                self.unmatched
            )?;
            if let Some((index, timing)) = self.delayed {
                writeln!(
                    out,
                    "{name} longest dispatch interval spanning at least two packet periods with short runnable wait during {kind} loss occurred at gap {index}, elapsed {} ns, CPU {} ns, runnable wait {} ns. Check for capture pauses and compare PipeWire xrun counters.",
                    timing.elapsed.as_nanos(),
                    timing.runtime_ns,
                    timing.runnable_wait_ns
                )?;
            }
            if self.zero > 0 {
                writeln!(
                    out,
                    "{name} zero runnable wait covered {} of {} {kind} missing frames in the shorter group. Check PipeWire xrun counters across the matching timestamp gaps.",
                    self.zero, self.shorter
                )?;
            }
        }
        Ok(())
    }
}

// Split at all raw edges, including nested or repeated positions after a clock
// reset. Runtime depends on the bounded traces, not the duration of a dropout.
fn classify(
    missing: &[Range<u64>],
    shared: &[Range<u64>],
    jumps: &[Jump],
    timeline: Range<u64>,
    totals: [u64; 2],
) -> Option<[Counts; 2]> {
    let mut cuts = Vec::new();
    for spans in [missing, shared] {
        let mut previous = timeline.start;
        for span in spans {
            if span.start < previous || span.is_empty() || span.end > timeline.end {
                return None;
            }
            cuts.extend([span.start, span.end]);
            previous = span.end;
        }
    }
    for jump in jumps {
        cuts.extend([jump.range.start, jump.range.end]);
    }
    cuts.sort_unstable();
    cuts.dedup();
    let mut counts = [Counts::default(), Counts::default()];
    for pair in cuts.windows(2) {
        let at = pair[0];
        let contains = |ranges: &[Range<u64>]| {
            let i = ranges.partition_point(|span| span.end <= at);
            ranges.get(i).is_some_and(|span| span.contains(&at))
        };
        let both = contains(shared);
        if contains(missing) {
            counts[usize::from(both)].add(jumps, at, pair[1] - at);
        } else if both {
            return None;
        }
    }
    (counts.each_ref().map(Counts::total) == totals).then_some(counts)
}

fn input(report: &AudioReport, index: usize, missing: u64, both: u64) -> Option<[Counts; 2]> {
    let levels = &report.levels;
    let origin = levels.origin?;
    let (shared, omitted) = levels.shared.trace()?;
    let source = &report.stats[index];
    let trace = source.dispatch.graph.trace.as_ref()?;
    if omitted != 0 || trace.len() as u64 != source.stamps.gaps {
        return None;
    }
    let mut jumps = Vec::with_capacity(trace.len());
    for gap in trace {
        jumps.push(Jump {
            range: gap.first_missing..gap.first_missing.checked_add(gap.missing)?,
            prior: gap.prior_frames,
            timing: gap.scheduler,
        });
    }
    let (ranges, 0) = levels.input_masks.as_ref()?[index].trace()? else {
        return None;
    };
    classify(
        ranges,
        shared,
        &jumps,
        origin..origin.checked_add(report.expected)?,
        [missing.checked_sub(both)?, both],
    )
}

pub(in crate::audio_probe) fn recording_waits(
    out: &mut impl Write,
    report: &AudioReport,
) -> io::Result<()> {
    let both = report.levels.control.both_missing_frames();
    for (i, name) in ["System audio", "Microphone"].into_iter().enumerate() {
        let Some(missing) = report.expected.checked_sub(report.levels.received[i]) else {
            continue;
        };
        if missing == 0 {
            continue;
        }
        let Some(counts) = input(report, i, missing, both) else {
            writeln!(
                out,
                "{name} capture wait overlap unavailable (incomplete trace)."
            )?;
            continue;
        };
        for (kind, c) in ["single-input", "shared"].into_iter().zip(counts) {
            c.write(out, name, kind)?;
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn jump(range: Range<u64>, wait: Option<u64>) -> Jump {
        Jump {
            range,
            prior: 512,
            timing: wait.map(|runnable_wait_ns| DispatchTiming {
                elapsed: std::time::Duration::from_millis(10),
                runtime_ns: 1000,
                runnable_wait_ns,
                timeslices: 1,
            }),
        }
    }

    #[test]
    fn splits_exclusive_from_shared_loss_and_preserves_fractional_periods() {
        let jumps = [
            jump(90..140, Some(10_666_666)),
            jump(140..200, Some(10_666_667)),
        ];
        let [only, both] = classify(
            &[100..150, 170..210],
            &[120..150, 180..190],
            &jumps,
            100..210,
            [50, 40],
        )
        .unwrap();
        assert_eq!(
            only,
            Counts {
                shorter: 20,
                long: 20,
                unmatched: 10,
                ..Counts::default()
            }
        );
        assert_eq!(
            both,
            Counts {
                shorter: 20,
                long: 20,
                ..Counts::default()
            }
        );
    }

    #[test]
    fn nested_clock_resets_do_not_double_count_or_impute_a_zero_wait() {
        let jumps = [
            jump(5..8, Some(u64::MAX)),
            jump(0..10, None),
            jump(10..12, Some(0)),
        ];
        let [only, both] = classify(&[0..12, 17..18], &[], &jumps, 0..18, [13, 0]).unwrap();
        assert_eq!(
            only,
            Counts {
                shorter: 2,
                zero: 2,
                ambiguous: 3,
                unknown: 7,
                unmatched: 1,
                ..Counts::default()
            }
        );
        assert_eq!(both.total(), 0);
    }

    #[test]
    fn zero_wait_is_a_subset_of_shorter_for_each_kind_of_loss() {
        let mut invalid = jump(14..16, Some(0));
        invalid.prior = 0;
        let jumps = [
            jump(0..10, Some(0)),
            jump(1..3, Some(0)),
            jump(10..14, Some(1)),
            invalid,
            jump(16..18, None),
        ];
        let [only, both] =
            classify(&[0..18, 19..21], &[5..11, 16..17], &jumps, 0..21, [13, 7]).unwrap();
        assert_eq!(
            (only.zero, only.shorter, only.unknown, only.ambiguous),
            (3, 6, 3, 2)
        );
        assert_eq!((both.zero, both.shorter, both.unknown), (5, 6, 1));
        let mut out = Vec::new();
        only.write(&mut out, "System audio", "single-input")
            .unwrap();
        both.write(&mut out, "System audio", "shared").unwrap();
        let text = String::from_utf8(out).unwrap();
        assert_eq!(text.matches("capture wait overlap").count(), 2);
        assert!(text.contains("zero runnable wait covered 3 of 6 single-input missing frames"));
        assert!(text.contains("zero runnable wait covered 5 of 6 shared missing frames"));
        assert_eq!(text.matches("Check PipeWire xrun counters").count(), 2);
    }

    #[test]
    fn positive_and_unavailable_waits_do_not_trigger_zero_advice() {
        let mut out = Vec::new();
        for wait in [None, Some(1), Some(u64::MAX)] {
            let mut counts = Counts::default();
            counts.add(&[jump(0..3, wait)], 0, 3);
            counts.write(&mut out, "Microphone", "shared").unwrap();
        }
        let text = String::from_utf8(out).unwrap();
        assert_eq!(text.lines().count(), 3);
        assert!(!text.contains("zero runnable wait"));
    }

    fn timed(range: Range<u64>, elapsed: u64, wait: u64) -> Jump {
        let mut j = jump(range, Some(wait));
        j.timing.as_mut().unwrap().elapsed = std::time::Duration::from_nanos(elapsed);
        j
    }

    #[test]
    fn longest_delayed_dispatch_keeps_earliest_trace_index_per_loss_class() {
        let jumps = [
            timed(10..14, 30_000_000, 6),
            timed(0..4, 30_000_000, 1),
            timed(4..8, 21_333_334, 0),
            timed(8..10, 21_333_333, 2),
            timed(14..16, 55_000_000, 10_666_667),
            timed(16..18, 70_000_000, 1),
            timed(16..18, 71_000_000, 1),
        ];
        let [only, both] =
            classify(&[0..8, 8..18], &[4..8, 8..10], &jumps, 0..18, [12, 6]).unwrap();
        assert_eq!(only.delayed, Some((0, jumps[0].timing.unwrap())));
        assert_eq!(both.delayed, Some((2, jumps[2].timing.unwrap())));
        assert_eq!(
            (only.long, only.shorter, only.ambiguous, both.zero),
            (2, 8, 2, 4)
        );
        let mut out = Vec::new();
        only.write(&mut out, "Microphone", "single-input").unwrap();
        both.write(&mut out, "Microphone", "shared").unwrap();
        let text = String::from_utf8(out).unwrap();
        assert!(text.contains(
            "single-input loss occurred at gap 0, elapsed 30000000 ns, CPU 1000 ns, runnable wait 6 ns"
        ));
        assert!(text.contains("shared loss occurred at gap 2, elapsed 21333334 ns"));
        assert!(text.contains("zero runnable wait covered 4 of 6 shared"));
    }

    #[test]
    fn no_peak_below_two_fractional_periods_or_without_a_unique_short_wait() {
        for jump in [
            timed(0..4, 21_333_333, 100),
            timed(0..4, 60_000_000, 10_666_667),
            jump(0..4, None),
            timed(4..8, 70_000_000, 0),
        ] {
            let mut counts = Counts::default();
            counts.add(&[jump], 0, 4);
            assert_eq!(counts.delayed, None);
        }
    }

    #[test]
    fn full_packet_history_does_not_hide_unique_dispatch_waits() {
        use crate::audio_probe::loss_trace::Trace;
        use studio_core::audio::{FRAMES, TimelineBuffer};

        let mut trace = Trace::new();
        for i in 0..257 {
            trace.packet(i * 2, 1);
        }
        let mut buffer = TimelineBuffer::default();
        let mut pcm = [[0.; 2]; FRAMES];
        let end = FRAMES as u64;
        trace.read(0, &buffer.read_coverage(0, &mut pcm));
        let jumps = [timed(40..end, 25_000_000, 42)];
        let [only, both] = classify(
            trace.missing_ranges().unwrap(),
            &[],
            &jumps,
            0..end,
            [end, 0],
        )
        .unwrap();
        assert_eq!(
            (only.unmatched, only.shorter, both.total()),
            (40, end - 40, 0)
        );
        assert_eq!(only.delayed, Some((0, jumps[0].timing.unwrap())));
    }

    #[test]
    fn rejects_inconsistent_counts_clocks_and_shared_positions() {
        let spans = [2..6, 7..11];
        assert!(classify(&spans, &[], &[], 2..11, [7, 0]).is_none());
        assert!(classify(&spans, &[], &[], 3..11, [8, 0]).is_none());
        assert!(classify(&spans, &[5..8, 8..9], &[], 2..11, [5, 3]).is_none());
        assert!(classify(&[2..6, 5..7], &[], &[], 2..11, [5, 0]).is_none());
    }
}
