//! Exact pre-gain system labels for the private numbered fixture only.
//! Keep bounded runs, never the input PCM or native clock.
use std::io::{self, Write};
use studio_core::audio::{BlockCoverage, MixBlock};

const LIMIT: usize = 1024;

#[derive(Clone, Copy, PartialEq)]
enum Value {
    Label(u32),
    Zero,
    Unknown,
    Missing,
}

struct Run {
    value: Value,
    frames: u64,
}

impl Run {
    fn continues(&self, next: Value) -> bool {
        match (self.value, next) {
            (Value::Label(a), Value::Label(b)) => u64::from(a) + self.frames == u64::from(b),
            (a, b) => a == b,
        }
    }
}

pub(super) struct Reads {
    runs: Vec<Run>,
    omitted: u64,
}

impl Reads {
    pub(super) fn new() -> Self {
        Self {
            runs: Vec::with_capacity(LIMIT),
            omitted: 0,
        }
    }

    fn push(&mut self, value: Value) {
        if self.omitted == 0
            && let Some(last) = self.runs.last_mut()
            && last.continues(value)
        {
            last.frames += 1;
        } else if self.runs.len() < LIMIT {
            self.runs.push(Run { value, frames: 1 });
        } else {
            self.omitted += 1;
        }
    }

    pub(super) fn observe(&mut self, pcm: &MixBlock, coverage: &BlockCoverage) {
        let mut missing = coverage.missing_offsets().peekable();
        for (i, frame) in pcm.iter().enumerate() {
            let value = if missing.next_if_eq(&i).is_some() {
                Value::Missing
            } else if *frame == [0.0; 2] {
                Value::Zero
            } else if let Some(n) = super::label(std::slice::from_ref(frame)) {
                Value::Label(n)
            } else {
                Value::Unknown
            };
            self.push(value);
        }
    }

    pub(super) fn write(&self, out: &mut impl Write) -> io::Result<()> {
        writeln!(
            out,
            "system pre-gain labels: {} runs, {} frames omitted",
            self.runs.len(),
            self.omitted
        )?;
        for run in &self.runs {
            write!(out, "system pre-gain run: {} ", run.frames)?;
            match run.value {
                Value::Label(n) => writeln!(out, "{n}")?,
                Value::Zero => writeln!(out, "zero")?,
                Value::Unknown => writeln!(out, "unknown")?,
                Value::Missing => writeln!(out, "missing")?,
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::super::sample;
    use super::*;
    use studio_core::audio::{ClockedInput, FRAMES, TimelineBuffer};

    fn report(reads: &Reads) -> String {
        let mut out = Vec::new();
        reads.write(&mut out).unwrap();
        String::from_utf8(out).unwrap()
    }

    #[test]
    fn split_missing_silence_unknown_and_repeated_labels() {
        let mut input = TimelineBuffer::default();
        let mut block = [[0.0; 2]; FRAMES];
        let mut reads = Reads::new();
        input.push(1, &[[0.0; 2], [sample(1), sample(2)], [sample(7); 2]]);
        input.push(4, &[[sample(7); 2], [sample(8); 2]]);
        let coverage = input.read_coverage(0, &mut block);
        reads.observe(&block, &coverage);
        assert_eq!(
            report(&reads),
            "system pre-gain labels: 6 runs, 0 frames omitted\n\
             system pre-gain run: 1 missing\n\
             system pre-gain run: 1 zero\n\
             system pre-gain run: 1 unknown\n\
             system pre-gain run: 1 7\n\
             system pre-gain run: 2 7\n\
             system pre-gain run: 474 missing\n"
        );
    }

    #[test]
    fn shared_timestamp_drops_the_later_source_across_a_read_boundary() {
        let mut input = ClockedInput::default();
        let mut reads = Reads::new();
        let mut block = [[0.0; 2]; FRAMES];
        for p in 0..9 {
            let pcm = std::array::from_fn::<_, 128, _>(|i| [sample(p * 128 + i as u32); 2]);
            let at = u64::from(p - u32::from(p >= 4)) * 128;
            let result = input.push(at, &pcm, false);
            assert_eq!(result.is_none(), p == 4);
        }
        for first in [0, FRAMES as u64] {
            let mask = input.read_coverage(first, &mut block);
            reads.observe(&block, &mask);
        }
        assert_eq!(
            report(&reads),
            "system pre-gain labels: 2 runs, 0 frames omitted\n\
             system pre-gain run: 512 0\n\
             system pre-gain run: 448 640\n"
        );
    }

    #[test]
    fn full_trace_cannot_extend_a_run_across_omitted_frames() {
        let mut reads = Reads::new();
        for _ in 0..LIMIT {
            reads.push(Value::Label(0));
        }
        reads.push(Value::Unknown);
        reads.push(Value::Label(1));
        assert_eq!(reads.runs.len(), LIMIT);
        assert_eq!(reads.runs.last().unwrap().frames, 1);
        assert_eq!(reads.omitted, 2);
    }
}
