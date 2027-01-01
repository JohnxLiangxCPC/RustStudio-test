//! Private playback fixture only. Retain relative timing, never absolute clocks or PCM.
use std::io::{self, Write};
use studio_platform::linux::audio::{GraphTime, Packet, QueueDepth};

const LIMIT: usize = 512;

#[derive(PartialEq)]
struct Step {
    width: usize,
    driver: Option<u64>,
    cycle: i128,
    stamp: i128,
    queued: u64,
    buffered: u64,
    latency: i128,
}

pub(in super::super) struct Steps {
    previous: Option<(GraphTime, u64)>,
    runs: Vec<(Step, u64)>,
    omitted: u64,
}

impl Steps {
    pub(in super::super) fn new() -> Self {
        Self {
            previous: None,
            runs: Vec::with_capacity(LIMIT),
            omitted: 0,
        }
    }

    pub(in super::super) fn observe(&mut self, packet: &Packet<'_>) {
        self.push(
            packet.graph,
            packet.first_sample,
            packet.samples.len(),
            packet.queue,
        );
    }

    fn push(&mut self, graph: GraphTime, first: u64, width: usize, queue: QueueDepth) {
        let prior = self.previous.replace((graph, first));
        let (clock, start) = prior.unwrap_or((graph, first));
        let queued = queue.queued_size;
        let buffered = queue.buffered_frames;
        // Invert GraphTime::first_sample in the same units. This residual
        // includes integer conversion of the signed PipeWire delay.
        let adjustment = i128::from(graph.cycle) - i128::from(first);
        let step = Step {
            width,
            driver: prior.and_then(|_| graph.advance(clock)),
            cycle: i128::from(graph.cycle) - i128::from(clock.cycle),
            stamp: i128::from(first) - i128::from(start),
            queued,
            buffered,
            latency: adjustment - i128::from(queued) - i128::from(buffered),
        };
        if self.omitted == 0
            && self.runs.len() > 1
            && let Some((last, count)) = self.runs.last_mut()
            && *last == step
        {
            *count += 1;
        } else if self.runs.len() < LIMIT {
            self.runs.push((step, 1));
        } else {
            self.omitted += 1;
        }
    }

    pub(in super::super) fn write(&self, out: &mut impl Write, name: &str) -> io::Result<()> {
        writeln!(
            out,
            "{name} fixture steps: {} runs, {} packets omitted",
            self.runs.len(),
            self.omitted
        )?;
        for (step, count) in &self.runs {
            write!(out, "{name} fixture step: {count} {} ", step.width)?;
            match step.driver {
                Some(n) => write!(out, "{n}")?,
                None => write!(out, "-")?,
            }
            writeln!(
                out,
                " {} {} {} {} {}",
                step.cycle, step.stamp, step.queued, step.buffered, step.latency
            )?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn clock(cycle: u64) -> GraphTime {
        GraphTime {
            cycle,
            ticks: cycle * 2,
            rate: (1, 96_000),
        }
    }

    #[test]
    fn split_queue_and_signed_delay_from_cycle_steps() {
        let mut steps = Steps::new();
        let queue = QueueDepth {
            queued_size: 64,
            buffered_frames: 32,
            ..QueueDepth::default()
        };
        for at in [1000, 1128, 1256] {
            steps.push(clock(at), at - 128, 128, queue);
        }
        steps.push(clock(1384), 1384, 256, QueueDepth::default());
        steps.push(clock(1640), 1672, 256, QueueDepth::default());
        steps.push(clock(1600), 1600, 128, QueueDepth::default());
        let mut out = Vec::new();
        steps.write(&mut out, "system").unwrap();
        assert_eq!(
            String::from_utf8(out).unwrap(),
            "system fixture steps: 5 runs, 0 packets omitted\n\
             system fixture step: 1 128 - 0 0 64 32 32\n\
             system fixture step: 2 128 128 128 128 64 32 32\n\
             system fixture step: 1 256 128 128 256 0 0 0\n\
             system fixture step: 1 256 256 256 288 0 0 -32\n\
             system fixture step: 1 128 - -40 -72 0 0 0\n"
        );
    }

    #[test]
    fn first_packet_is_separate_even_if_the_driver_is_unknown() {
        let mut steps = Steps::new();
        for _ in 0..3 {
            steps.push(GraphTime::default(), 0, 128, QueueDepth::default());
        }
        assert_eq!(steps.runs.len(), 2);
        assert_eq!(steps.runs[0].1, 1);
        assert_eq!(steps.runs[1].1, 2);
    }

    #[test]
    fn count_truncated_packets_without_rejoining_the_last_run() {
        let mut steps = Steps::new();
        for _ in 0..=LIMIT / 2 {
            for width in [128, 256] {
                steps.push(clock(0), 0, width, QueueDepth::default());
            }
        }
        assert_eq!(steps.runs.len(), LIMIT);
        assert_eq!(steps.runs[LIMIT - 1].1, 1);
        assert_eq!(steps.omitted, 2);
    }
}
