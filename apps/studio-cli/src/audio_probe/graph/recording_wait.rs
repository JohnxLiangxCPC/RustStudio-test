//! Classify missing mix frames after capture, without collecting more worker samples.
use super::super::AudioReport;
use std::io::{self, Write};
use std::ops::Range;

struct Jump {
    range: Range<u64>,
    prior: u64,
    wait: Option<u64>,
}

#[derive(Default, Debug, PartialEq)]
struct Counts {
    long: u64,
    shorter: u64,
    unknown: u64,
    ambiguous: u64,
    unmatched: u64,
}

impl Counts {
    fn total(&self) -> u64 {
        self.long + self.shorter + self.unknown + self.ambiguous + self.unmatched
    }

    fn add(&mut self, jumps: &[Jump], at: u64, frames: u64) {
        let mut matches = jumps.iter().filter(|jump| jump.range.contains(&at));
        let Some(jump) = matches.next() else {
            self.unmatched += frames;
            return;
        };
        if matches.next().is_some() {
            self.ambiguous += frames;
        } else if let Some(ns) = jump.wait.filter(|_| jump.prior > 0) {
            if u128::from(ns) * u128::from(studio_media::SAMPLE_RATE)
                >= u128::from(jump.prior) * 1_000_000_000
            {
                self.long += frames;
            } else {
                self.shorter += frames;
            }
        } else {
            self.unknown += frames;
        }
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
            wait: gap.scheduler.map(|s| s.runnable_wait_ns),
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
            if c.total() > 0 {
                writeln!(
                    out,
                    "{name} capture wait overlap for {} {kind} missing frames. At least one packet period {}, shorter {}, unmeasured {}, ambiguous timestamp gap {}, no timestamp gap {}.",
                    c.total(),
                    c.long,
                    c.shorter,
                    c.unknown,
                    c.ambiguous,
                    c.unmatched
                )?;
            }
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
            wait,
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
                ambiguous: 3,
                unknown: 7,
                unmatched: 1,
                ..Counts::default()
            }
        );
        assert_eq!(both.total(), 0);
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
