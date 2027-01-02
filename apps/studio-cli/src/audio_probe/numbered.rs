//! Exact stereo labels for the isolated 660 Hz square wave in numbered_returns.py.
//! Never retain PCM or infer a missing label from an adjacent packet.
mod blocks;
mod channels;
mod mixed;
#[cfg(test)]
mod playout;
mod reads;
mod runs;
mod steps;
pub(super) use steps::Steps;
#[cfg(test)]
mod switch;
use std::io::{self, Write};

const LIMIT: usize = 64;
const RATE: u32 = 48_000;
const OFFSET: u32 = 1 << 20;
const SCALE: f32 = 16_777_216.0;

fn sample(i: u32) -> f32 {
    let value = (i + OFFSET) as f32 / SCALE;
    if (i * 11) % 800 < 400 { value } else { -value }
}

fn label(samples: &[[f32; 2]]) -> Option<u32> {
    let first = ((samples.first()?[0].abs() * SCALE) as u32).checked_sub(OFFSET)?;
    if first >= 100 * RATE || samples.len() > (100 * RATE - first) as usize {
        return None;
    }
    samples
        .iter()
        .enumerate()
        .all(|(n, pair)| *pair == [sample(first + n as u32); 2])
        .then_some(first)
}

struct Event {
    packet: u64,
    labels: [Option<u32>; 4],
}

pub(super) struct Trace(Mode);

enum Mode {
    Packets(Packets),
    Blocks(blocks::Blocks, mixed::Mixed),
}

struct Packets {
    runs: runs::Runs,
    failures: channels::Failures,
    previous: [Option<u32>; 2],
    packets: u64,
    verified: u64,
    events: Vec<Event>,
    omitted: u64,
}

impl Trace {
    pub(super) fn tracks_steps(&self) -> bool {
        matches!(self.0, Mode::Blocks(..))
    }

    pub(super) fn private_graph() -> Option<Self> {
        if std::env::var_os("PIPEWIRE_REMOTE").as_deref() != Some("ruststudio-audio-test".as_ref()) {
            return None;
        }
        let mode = std::env::var("RUSTSTUDIO_PRIVATE_NUMBERED_RETURNS").ok()?;
        match mode.as_str() {
            "1" => Some(Self(Mode::Packets(Packets::new()))),
            "blocks" => {
                let mode = Mode::Blocks(blocks::Blocks::new(), mixed::Mixed::new());
                Some(Self(mode))
            }
            _ => None,
        }
    }

    pub(super) fn observe(&mut self, samples: &[[f32; 2]], repeat: bool, accepted: bool) {
        match &mut self.0 {
            Mode::Packets(trace) => trace.observe(samples, repeat, accepted),
            Mode::Blocks(trace, _) => trace.observe(samples),
        }
    }

    pub(super) fn observe_mix(
        &mut self,
        first: u64,
        pcm: &studio_core::audio::MixBlock,
        coverage: &studio_core::audio::BlockCoverage,
    ) {
        if let Mode::Blocks(_, mixed) = &mut self.0 {
            mixed.observe(first, pcm, coverage);
        }
    }

    pub(super) fn write(&self, out: &mut impl Write) -> io::Result<()> {
        match &self.0 {
            Mode::Packets(trace) => trace.write(out),
            Mode::Blocks(trace, mixed) => {
                trace.write(out)?;
                mixed.write(out)?;
                mixed.reads.write(out)
            }
        }
    }
}

impl Packets {
    fn new() -> Self {
        Self {
            runs: runs::Runs::new(),
            failures: channels::Failures::new(),
            previous: [None; 2],
            packets: 0,
            verified: 0,
            events: Vec::with_capacity(LIMIT),
            omitted: 0,
        }
    }

    fn observe(&mut self, samples: &[[f32; 2]], repeat: bool, accepted: bool) {
        let current = label(samples);
        if current.is_none() {
            self.failures.observe(self.packets, samples);
        }
        self.runs.observe(self.packets, current, samples.len());
        self.verified += u64::from(current.is_some());
        if accepted
            && let Some(event) = self.events.last_mut()
            && event.packet + 1 == self.packets
        {
            event.labels[3] = current;
        }
        if repeat {
            if self.events.len() < LIMIT {
                let [prior, returned] = self.previous;
                self.events.push(Event {
                    packet: self.packets,
                    labels: [prior, returned, current, None],
                });
            } else {
                self.omitted += 1;
            }
        }
        self.previous = [self.previous[1], current];
        self.packets += 1;
    }

    fn write(&self, out: &mut impl Write) -> io::Result<()> {
        writeln!(
            out,
            "system numbered packets: {} of {} verified, {} retained, {} omitted",
            self.verified,
            self.packets,
            self.events.len(),
            self.omitted
        )?;
        for event in &self.events {
            write!(out, "system numbered repeat: {}", event.packet)?;
            for label in event.labels {
                match label {
                    Some(i) => write!(out, " {i}")?,
                    None => write!(out, " -")?,
                }
            }
            writeln!(out)?;
        }
        self.runs.write(out)?;
        self.failures.write(out)
    }
}

#[cfg(test)]
mod tests {
    use super::super::EndpointStats;
    use super::*;
    use studio_core::audio::ClockedInput;

    fn packet(first: u32) -> [[f32; 2]; 128] {
        std::array::from_fn(|i| [sample(first + i as u32); 2])
    }

    #[test]
    fn exact_stereo_and_bounds() {
        assert_eq!(label(&packet(0)), Some(0));
        assert_eq!(label(&packet(4_799_872)), Some(4_799_872));
        assert_eq!(label(&packet(4_799_873)), None);
        assert_eq!(label(&[]), None);
        for bad in [0.0, f32::NAN, f32::INFINITY, -sample(80), sample(81)] {
            for side in 0..2 {
                let mut pcm = packet(0);
                pcm[80][side] = bad;
                assert_eq!(label(&pcm), None);
            }
        }
    }

    #[test]
    fn actual_rejection_keeps_signal_order_and_immediate_follower() {
        for (a, b) in [(128, 256), (256, 128), (256, 256)] {
            let mut stats = EndpointStats::default();
            stats.dispatch.numbered = Some(Trace(Mode::Packets(Packets::new())));
            let mut input = ClockedInput::default();
            for (stamp, first) in [(0, 0), (256, a), (256, b), (384, 384)] {
                stats.observe(&mut input, stamp, &packet(first), false);
            }
            let mut out = Vec::new();
            stats.write_dequeue(&mut out, "system").unwrap();
            let text = String::from_utf8(out).unwrap();
            assert!(
                text.contains("system numbered packets: 4 of 4 verified, 1 retained, 0 omitted")
            );
            assert!(text.contains(&format!("system numbered repeat: 2 0 {a} {b} 384\n")));
        }
    }

    #[test]
    fn unknowns_and_overflow_are_explicit() {
        let mut trace = Packets::new();
        trace.observe(&packet(0), false, true);
        trace.observe(&[[0.0; 2]; 128], false, true);
        trace.observe(&packet(256), true, false);
        trace.observe(&packet(384), false, false);
        trace.observe(&packet(512), false, true);
        for _ in 0..LIMIT {
            trace.observe(&packet(640), true, false);
        }
        assert_eq!(trace.events[0].labels, [Some(0), None, Some(256), None]);
        assert_eq!((trace.events.len(), trace.omitted), (LIMIT, 1));
    }
}
