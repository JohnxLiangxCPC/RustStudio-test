//! Relate raw arrivals to the first actual read without retaining PCM.
use super::{DispatchTiming, write_scheduler};
use std::collections::VecDeque;
use std::io::{Result, Write};
use studio_core::audio::{BlockCoverage, FRAMES, MixBlock};

const TAIL: usize = 15;

struct Packet {
    sequence: u64,
    first: u64,
    frames: usize,
    channels: u8,
    cycle: u64,
    // Always measured from the preceding raw delivery, including rejections.
    timing: Option<DispatchTiming>,
}

struct Read {
    first: u64,
    zeros: [usize; 4],
    missing: usize,
    signal: [Option<usize>; 2],
}

pub(super) struct Trace {
    pending: Option<Packet>,
    first: Option<Packet>,
    tail: VecDeque<Packet>,
    omitted: u64,
    read: Option<Read>,
}

impl super::Stats {
    pub(in super::super) fn startup_silence(&self) -> Option<(&'static str, usize)> {
        self.startup.as_ref()?.silent_prefix()
    }
}

impl Trace {
    pub(super) fn new() -> Self {
        Self {
            pending: None,
            first: None,
            tail: VecDeque::with_capacity(TAIL),
            omitted: 0,
            read: None,
        }
    }

    pub(super) fn observe(
        &mut self,
        sequence: u64,
        first: u64,
        frames: usize,
        channels: u8,
        cycle: u64,
        timing: impl FnOnce() -> Option<DispatchTiming>,
    ) {
        if self.read.is_none() {
            self.pending = Some(Packet {
                sequence,
                first,
                frames,
                channels,
                cycle,
                timing: timing(),
            });
        }
    }

    pub(super) fn accept(&mut self, sequence: u64) {
        let Some(packet) = self.pending.take_if(|p| p.sequence == sequence) else {
            return;
        };
        if self.first.is_none() {
            self.first = Some(packet);
        } else {
            if self.tail.len() == TAIL {
                self.tail.pop_front();
                self.omitted += 1;
            }
            self.tail.push_back(packet);
        }
    }

    pub(super) fn read(&mut self, first: u64, pcm: &MixBlock, coverage: &BlockCoverage) {
        if self.read.is_some() {
            return;
        }
        self.pending = None;
        let mut zeros = [0; 4];
        let mut signal = [None; 2];
        let mut missing = coverage.missing_offsets().peekable();
        for (i, &[left, right]) in pcm.iter().enumerate() {
            if missing.next_if_eq(&i).is_some() {
                continue;
            }
            zeros[usize::from(left == 0.0) | (usize::from(right == 0.0) << 1)] += 1;
            if left != 0.0 {
                signal[0].get_or_insert(i);
            }
            if right != 0.0 {
                signal[1].get_or_insert(i);
            }
        }
        self.read = Some(Read {
            first,
            zeros,
            signal,
            missing: pcm.len() - coverage.received(),
        });
    }

    // Raw timestamps can be corrected before mixing. Require an ordered,
    // unique cover and corroborate the prefix with both actual signal onsets.
    fn silent_prefix(&self) -> Option<(&'static str, usize)> {
        let read = self.read.as_ref()?;
        if self.omitted != 0 || read.missing != 0 {
            return None;
        }
        let end = read.first.checked_add(FRAMES as u64)?;
        let mut cursor = read.first;
        let mut mask = None;
        let mut prefix = 0;
        for packet in self.first.iter().chain(&self.tail) {
            let left = packet.first.max(read.first);
            let right = packet.first.checked_add(packet.frames as u64)?.min(end);
            if right <= left {
                continue;
            }
            if left != cursor {
                return None;
            }
            if *mask.get_or_insert(packet.channels) == packet.channels
                && left - read.first == prefix
            {
                prefix = right - read.first;
            }
            cursor = right;
        }
        if cursor != end {
            return None;
        }
        let (side, quiet, active) = match mask? {
            1 => ("left", 0, 1),
            2 => ("right", 1, 0),
            _ => return None,
        };
        let frames = prefix as usize;
        if read.signal[quiet].is_some_and(|i| i < frames) || read.signal[active]? >= frames {
            return None;
        }
        Some((side, frames))
    }

    pub(super) fn write(&self, out: &mut impl Write, name: &str, origin: u64) -> Result<()> {
        let Some(read) = &self.read else {
            return Ok(());
        };
        let offset = |frame: u64| i128::from(frame) - i128::from(origin);
        let onset = |i: Option<usize>| i.map_or_else(|| "none".to_owned(), |n| n.to_string());
        let [neither, left, right, both] = read.zeros;
        writeln!(
            out,
            "{name} first read: starts {}, pre-gain zeros neither {neither}, left {left}, right {right}, both {both}, missing {}, first nonzero offsets {} and {}",
            offset(read.first),
            read.missing,
            onset(read.signal[0]),
            onset(read.signal[1])
        )?;
        writeln!(
            out,
            "{name} startup accepted: {} retained, {} omitted",
            usize::from(self.first.is_some()) + self.tail.len(),
            self.omitted
        )?;
        for packet in self.first.iter().chain(&self.tail) {
            writeln!(
                out,
                "{name} startup packet: {} starts {} for {} frames, zero channels {}",
                packet.sequence,
                offset(packet.first),
                packet.frames,
                packet.channels
            )?;
            write!(
                out,
                "{name} startup timing: packet {} cycle {}, ",
                packet.sequence, packet.cycle
            )?;
            write_scheduler(out, packet.timing)?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use studio_core::audio::TimelineBuffer;

    fn report(trace: &Trace) -> String {
        let mut out = Vec::new();
        trace.write(&mut out, "mic", 100).unwrap();
        String::from_utf8(out).unwrap()
    }

    #[test]
    fn first_read_separates_partial_coverage_silence_and_each_onset() {
        let mut trace = Trace::new();
        trace.observe(0, 98, 4, 1, 70, || None);
        trace.accept(0);
        trace.observe(1, 99, 3, 2, 74, || None); // rejected
        trace.observe(2, 102, 7, 0, 77, || None);
        trace.accept(2);
        assert!(report(&trace).is_empty());
        let mut buffer = TimelineBuffer::default();
        buffer.push(102, &[[0., 1.], [0., 0.], [1., 0.], [1., 1.]]);
        let mut pcm = [[0.; 2]; FRAMES];
        let coverage = buffer.read_coverage(100, &mut pcm);
        trace.read(100, &pcm, &coverage);
        trace.observe(3, 108, 1, 3, 84, || panic!("sample after first read"));
        trace.accept(3);
        trace.read(580, &pcm, &coverage);
        assert_eq!(
            report(&trace),
            concat!(
                "mic first read: starts 0, pre-gain zeros neither 1, left 1, right 1, both 1, missing 476, first nonzero offsets 4 and 2\n",
                "mic startup accepted: 2 retained, 0 omitted\n",
                "mic startup packet: 0 starts -2 for 4 frames, zero channels 1\n",
                "mic startup timing: packet 0 cycle 70, unavailable\n",
                "mic startup packet: 2 starts 2 for 7 frames, zero channels 0\n",
                "mic startup timing: packet 2 cycle 77, unavailable\n"
            )
        );
    }

    #[test]
    fn retain_dispatch_timing_by_sequence_even_when_positions_repeat() {
        let mut trace = Trace::new();
        for (sequence, wait) in [(0, None), (1, Some(87)), (2, Some(0)), (3, Some(44))] {
            trace.observe(sequence, 100, 480, 1, 900 + 480 * sequence, || {
                wait.map(|runnable_wait_ns| DispatchTiming {
                    elapsed: std::time::Duration::from_nanos(120),
                    runtime_ns: 8,
                    runnable_wait_ns,
                    timeslices: 1,
                })
            });
            if sequence != 1 {
                trace.accept(sequence);
            }
        }
        let mut pcm = [[0.; 2]; FRAMES];
        let coverage = TimelineBuffer::default().read_coverage(100, &mut pcm);
        trace.read(100, &pcm, &coverage);
        let text = report(&trace);
        assert!(text.contains("startup timing: packet 0 cycle 900, unavailable"));
        assert!(!text.contains("startup timing: packet 1 "));
        assert!(text.contains("startup timing: packet 2 cycle 1860, elapsed 120 ns, CPU 8 ns, runnable wait 0 ns, timeslices 1"));
        assert!(text.contains("startup timing: packet 3 cycle 2340, elapsed 120 ns, CPU 8 ns, runnable wait 44 ns, timeslices 1"));
    }

    #[test]
    fn one_sided_prefix_is_clipped_to_the_first_read_and_never_resumes() {
        let mut trace = Trace::new();
        for (n, start, frames, mask) in [
            (0, 0, 50, 1), // outside the first read
            (1, 52, 256, 2),
            (2, 308, 32, 2),
            (3, 340, 32, 0),
            (4, 372, 512, 2),
        ] {
            trace.observe(n, start, frames, mask, n, || None);
            trace.accept(n);
        }
        let mut input = TimelineBuffer::default();
        input.push(100, &[[1., 0.]; 240]);
        input.push(340, &[[1., 1.]; 32]);
        input.push(372, &[[1., 0.]; 208]);
        let mut pcm = [[0.; 2]; FRAMES];
        let coverage = input.read_coverage(100, &mut pcm);
        trace.read(100, &pcm, &coverage);
        assert_eq!(trace.silent_prefix(), Some(("right", 240)));
        trace.tail[1].first -= 1;
        assert_eq!(trace.silent_prefix(), None);
        trace.tail[1].first += 2;
        assert_eq!(trace.silent_prefix(), None);
        trace.tail[1].first -= 1;
        trace.read.as_mut().unwrap().signal[1] = Some(239);
        assert_eq!(trace.silent_prefix(), None);
    }

    #[test]
    fn require_complete_one_sided_delivery_and_confirmed_opposite_signal() {
        let mut trace = Trace::new();
        assert_eq!(trace.silent_prefix(), None);
        trace.observe(0, 0, FRAMES, 1, 0, || None);
        trace.accept(0);
        let mut input = TimelineBuffer::default();
        input.push(0, &[[0., 1.]; FRAMES]);
        let mut pcm = [[0.; 2]; FRAMES];
        let coverage = input.read_coverage(0, &mut pcm);
        trace.read(0, &pcm, &coverage);
        assert_eq!(trace.silent_prefix(), Some(("left", FRAMES)));
        trace.omitted = 1;
        assert_eq!(trace.silent_prefix(), None);
        trace.omitted = 0;
        trace.read.as_mut().unwrap().missing = 1;
        assert_eq!(trace.silent_prefix(), None);
        trace.read.as_mut().unwrap().missing = 0;
        trace.first.as_mut().unwrap().channels = 3;
        assert_eq!(trace.silent_prefix(), None);
        trace.first.as_mut().unwrap().channels = 1;
        trace.read.as_mut().unwrap().signal[1] = None;
        assert_eq!(trace.silent_prefix(), None);
    }

    #[test]
    fn keep_first_and_recent_acceptances_across_clock_resets() {
        let mut trace = Trace::new();
        let capacity = trace.tail.capacity();
        for n in 0..20 {
            trace.observe(n, 100, 512, 3, n * 512, || None);
            trace.accept(n);
        }
        let mut pcm = [[0.; 2]; FRAMES];
        let coverage = TimelineBuffer::default().read_coverage(100, &mut pcm);
        trace.read(100, &pcm, &coverage);
        let text = report(&trace);
        assert_eq!(trace.tail.capacity(), capacity);
        assert!(text.contains("both 0, missing 480, first nonzero offsets none and none"));
        assert!(text.contains("startup accepted: 16 retained, 4 omitted"));
        assert!(text.contains("startup packet: 0 starts 0"));
        assert!(!text.contains("startup packet: 4 starts"));
        assert!(text.contains("startup packet: 5 starts 0"));
        assert!(text.contains("startup packet: 19 starts 0"));
    }
}
