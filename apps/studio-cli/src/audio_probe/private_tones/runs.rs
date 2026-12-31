//! Missing frame positions on the same clock as the synthetic tone masks.
use std::{io, ops::Range};

const LIMIT: usize = 4096;

pub(super) struct Runs {
    spans: Vec<Range<u32>>,
    truncated_at: Option<u32>,
}

impl Runs {
    pub(super) fn new() -> Self {
        Self {
            spans: Vec::with_capacity(LIMIT),
            truncated_at: None,
        }
    }

    // The caller bounds the clock to one minute. Do not allocate while recording.
    pub(super) fn push(&mut self, gap: Range<u32>) {
        if self.truncated_at.is_some() {
            return;
        }
        if let Some(last) = self.spans.last_mut()
            && last.end == gap.start
        {
            last.end = gap.end;
        } else if self.spans.len() == LIMIT {
            self.truncated_at = Some(gap.start);
        } else {
            self.spans.push(gap);
        }
    }

    pub(super) fn write(
        &self,
        out: &mut impl io::Write,
        name: &str,
        end: u32,
    ) -> io::Result<()> {
        if self.truncated_at.is_some_and(|start| start < end) {
            return writeln!(out, "Private missing {name}: incomplete");
        }
        let count = self.spans.partition_point(|gap| gap.start < end);
        write!(out, "Private missing {name}: {end} frames, {count} runs")?;
        for gap in &self.spans[..count] {
            write!(out, " {}+{}", gap.start, gap.end.min(end) - gap.start)?;
        }
        writeln!(out)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn line(runs: &Runs, end: u32) -> String {
        let mut out = vec![];
        runs.write(&mut out, "mic", end).unwrap();
        String::from_utf8(out).unwrap()
    }

    #[test]
    fn merges_across_blocks_and_clips_before_lookahead() {
        let mut runs = Runs::new();
        runs.push(224..480);
        runs.push(480..736);
        runs.push(959..1000);
        runs.push(1010..1024);
        assert_eq!(line(&runs, 224), "Private missing mic: 224 frames, 0 runs\n");
        assert_eq!(
            line(&runs, 960),
            "Private missing mic: 960 frames, 2 runs 224+512 959+1\n"
        );
    }

    #[test]
    fn overflow_invalidates_only_exports_that_include_the_omitted_run() {
        let mut runs = Runs::new();
        for i in 0..LIMIT as u32 {
            runs.push(3 * i..3 * i + 1);
        }
        let end = 3 * LIMIT as u32;
        runs.push(end - 2..end - 1);
        runs.push(end..end + 1);
        assert!(line(&runs, end).ends_with(&format!(" {}+2\n", end - 3)));
        assert_eq!(line(&runs, end + 1), "Private missing mic: incomplete\n");
        assert_eq!(runs.spans.len(), LIMIT);
    }
}
