//! Resolve both halves of a changing packet on the private labelled playback path.
use std::io::{self, Write};

const BLOCK: usize = 128;
const LIMIT: usize = 256;

#[derive(Clone, Copy, PartialEq)]
enum Content {
    First(u32),
    Zero,
    Unknown,
}

impl Content {
    fn inspect(block: &[[f32; 2]]) -> Self {
        if let Some(first) = super::label(block) {
            Self::First(first)
        } else if block.iter().all(|pair| *pair == [0.0; 2]) {
            Self::Zero
        } else {
            Self::Unknown
        }
    }
}

struct Run {
    width: usize,
    content: Content,
    count: u64,
}

impl Run {
    fn extends(&self, width: usize, next: Content) -> bool {
        if self.width != width {
            return false;
        }
        match (self.content, next) {
            (Content::First(a), Content::First(b)) => {
                u64::from(a) + self.count * BLOCK as u64 == u64::from(b)
            }
            (a, b) => a == b,
        }
    }
}

pub(super) struct Blocks {
    runs: Vec<Run>,
    packets: u64,
    unsupported: u64,
    omitted: u64,
}

impl Blocks {
    pub(super) fn new() -> Self {
        Self {
            runs: Vec::with_capacity(LIMIT),
            packets: 0,
            unsupported: 0,
            omitted: 0,
        }
    }

    pub(super) fn observe(&mut self, samples: &[[f32; 2]]) {
        self.packets += 1;
        let width = samples.len();
        if !matches!(width, 128 | 256) {
            self.unsupported += 1;
            return;
        }
        for block in samples.chunks_exact(BLOCK) {
            let content = Content::inspect(block);
            if self.omitted == 0
                && let Some(last) = self.runs.last_mut()
                && last.extends(width, content)
            {
                last.count += 1;
            } else if self.runs.len() < LIMIT {
                self.runs.push(Run {
                    width,
                    content,
                    count: 1,
                });
            } else {
                self.omitted += 1;
            }
        }
    }

    pub(super) fn write(&self, out: &mut impl Write) -> io::Result<()> {
        writeln!(
            out,
            "system labelled blocks: {} packets, {} unsupported, {} runs, {} blocks omitted",
            self.packets,
            self.unsupported,
            self.runs.len(),
            self.omitted
        )?;
        for run in &self.runs {
            write!(out, "system labelled block: {} {} ", run.width, run.count)?;
            match run.content {
                Content::First(first) => writeln!(out, "{first}")?,
                Content::Zero => writeln!(out, "zero")?,
                Content::Unknown => writeln!(out, "unknown")?,
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn packet<const N: usize>(first: u32) -> [[f32; 2]; N] {
        std::array::from_fn(|i| [super::super::sample(first + i as u32); 2])
    }

    #[test]
    fn changing_length_keeps_both_halves_and_isolates_unverified_frames() {
        let mut trace = Blocks::new();
        trace.observe(&packet::<256>(0));
        trace.observe(&packet::<128>(256));
        trace.observe(&packet::<128>(384));
        let mut split = packet::<256>(512);
        split[128..].fill([0.0; 2]);
        trace.observe(&split);
        split = packet::<256>(640);
        split[127][1] = 0.0;
        trace.observe(&split);
        trace.observe(&packet::<256>(768));
        let mut out = Vec::new();
        trace.write(&mut out).unwrap();
        assert_eq!(
            String::from_utf8(out).unwrap(),
            "system labelled blocks: 6 packets, 0 unsupported, 7 runs, 0 blocks omitted\n\
             system labelled block: 256 2 0\n\
             system labelled block: 128 2 256\n\
             system labelled block: 256 1 512\n\
             system labelled block: 256 1 zero\n\
             system labelled block: 256 1 unknown\n\
             system labelled block: 256 1 768\n\
             system labelled block: 256 2 768\n"
        );
    }

    #[test]
    fn overflow_cannot_extend_an_earlier_run_after_a_dropped_block() {
        let mut trace = Blocks::new();
        trace.observe(&packet::<96>(0));
        for _ in 0..=LIMIT {
            trace.observe(&packet::<128>(0));
        }
        trace.observe(&packet::<128>(128));
        assert_eq!(trace.unsupported, 1);
        assert_eq!(trace.runs.len(), LIMIT);
        assert_eq!(trace.runs.last().unwrap().count, 1);
        assert_eq!(trace.omitted, 2);
    }
}
