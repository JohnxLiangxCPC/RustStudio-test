//! Exact stereo source labels immediately outside pre-gain gaps.
//! Positions are relative to the first mixer read. Never inspect missing PCM.
use std::io::{self, Write};
use studio_core::audio::{BlockCoverage, FRAMES, MixBlock};

struct Gap {
    start: u64,
    end: u64,
    before: Option<u32>,
    after: Option<u32>,
}

pub(super) struct Mixed {
    pub(super) reads: super::reads::Reads,
    gaps: Vec<Gap>,
    frames: u64,
    next: Option<u64>,
    prior: Option<u32>,
    incomplete: bool,
}

impl Mixed {
    pub(super) fn new() -> Self {
        Self {
            reads: super::reads::Reads::new(),
            gaps: Vec::with_capacity(super::LIMIT),
            frames: 0,
            next: None,
            prior: None,
            incomplete: false,
        }
    }

    pub(super) fn observe(&mut self, first: u64, pcm: &MixBlock, coverage: &BlockCoverage) {
        if self.incomplete || self.next.is_some_and(|n| n != first) {
            self.incomplete = true;
            return;
        }
        self.reads.observe(pcm, coverage);
        self.next = first.checked_add(FRAMES as u64);
        let base = self.frames;
        self.frames += FRAMES as u64;
        let at = |n| super::label(&pcm[n..=n]);
        let mut ranges = coverage.missing_ranges().peekable();
        if let Some(gap) = self.gaps.last_mut()
            && gap.end == base
            && ranges.peek().is_none_or(|range| range.start > 0)
        {
            gap.after = at(0);
        }
        for range in ranges {
            let start = base + range.start as u64;
            let end = base + range.end as u64;
            let after = (range.end < FRAMES).then(|| at(range.end)).flatten();
            if let Some(gap) = self.gaps.last_mut()
                && gap.end == start
            {
                gap.end = end;
                gap.after = after;
                continue;
            }
            if self.gaps.len() == super::LIMIT {
                self.incomplete = true;
                return;
            }
            let before = match range.start {
                0 => self.prior,
                n => at(n - 1),
            };
            self.gaps.push(Gap {
                start,
                end,
                before,
                after,
            });
        }
        self.prior = if self.gaps.last().is_some_and(|g| g.end == self.frames) {
            None
        } else {
            at(FRAMES - 1)
        };
    }

    pub(super) fn write(&self, out: &mut impl Write) -> io::Result<()> {
        writeln!(
            out,
            "system labelled mix: {} frames, {} gaps, incomplete {}",
            self.frames,
            self.gaps.len(),
            self.incomplete
        )?;
        for gap in &self.gaps {
            write!(out, "system labelled loss: {} {}", gap.start, gap.end)?;
            for label in [gap.before, gap.after] {
                match label {
                    Some(n) => write!(out, " {n}")?,
                    None => write!(out, " -")?,
                }
            }
            writeln!(out)?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use studio_core::audio::TimelineBuffer;

    fn report(input: &mut TimelineBuffer, blocks: &[u64]) -> String {
        let mut mixed = Mixed::new();
        let mut pcm = [[0.0; 2]; FRAMES];
        for &first in blocks {
            let mask = input.read_coverage(first, &mut pcm);
            mixed.observe(first, &pcm, &mask);
        }
        let mut out = Vec::new();
        mixed.write(&mut out).unwrap();
        String::from_utf8(out).unwrap()
    }

    #[test]
    fn coalesce_across_reads_and_preserve_unverified_boundaries() {
        let mut input = TimelineBuffer::default();
        let frame = |n| [super::super::sample(n); 2];
        input.push(103, &[frame(0), frame(1)]);
        input.push(106, &[frame(7)]);
        input.push(1061, &[frame(8), [0.0; 2]]);
        input.push(1064, &[[0.0; 2], frame(9)]);
        assert_eq!(
            report(&mut input, &[100, 580, 1060]),
            "system labelled mix: 1440 frames, 5 gaps, incomplete false\n\
             system labelled loss: 0 3 - 0\n\
             system labelled loss: 5 6 1 7\n\
             system labelled loss: 7 961 7 8\n\
             system labelled loss: 963 964 - -\n\
             system labelled loss: 966 1440 9 -\n"
        );
    }

    #[test]
    fn exact_read_boundary_and_noncontiguous_reads() {
        let mut input = TimelineBuffer::default();
        let frame = [super::super::sample(42); 2];
        input.push(480, &[frame; FRAMES]);
        assert_eq!(
            report(&mut input, &[0, 480, 960, 1500]),
            "system labelled mix: 1440 frames, 2 gaps, incomplete true\n\
             system labelled loss: 0 480 - 42\n\
             system labelled loss: 960 1440 42 -\n"
        );
    }

    #[test]
    fn truncation_is_visible() {
        let mut input = TimelineBuffer::default();
        for i in 0..=super::super::LIMIT {
            input.push(2 * i as u64, &[[0.0; 2]]);
        }
        assert!(report(&mut input, &[0]).contains("64 gaps, incomplete true"));
    }
}
