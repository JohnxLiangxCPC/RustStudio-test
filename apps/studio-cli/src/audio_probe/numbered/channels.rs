//! Describe packets that failed exact stereo validation. No PCM retention.
use super::{OFFSET, RATE, SCALE, sample};
use std::io::{self, Write};

// Only the isolated numbered source uses this preallocated trace.
const LIMIT: usize = 512;

#[derive(Default, Debug, PartialEq, Eq)]
struct Channel {
    zeros: usize,
    invalid: usize,
    jumps: usize,
    first: Option<u32>,
}

fn decode(value: f32) -> Option<u32> {
    let i = ((value.abs() * SCALE) as u32).checked_sub(OFFSET)?;
    (i < 100 * RATE && value == sample(i)).then_some(i)
}

struct Failure {
    packet: u64,
    sides: [Channel; 2],
    paired: usize,
    disagree: usize,
}

impl Failure {
    fn inspect(packet: u64, pcm: &[[f32; 2]]) -> Self {
        let mut sides: [Channel; 2] = Default::default();
        let mut previous = [None; 2];
        let mut paired = 0;
        let mut disagree = 0;
        for (n, frame) in pcm.iter().enumerate() {
            let labels = frame.map(decode);
            for (i, side) in sides.iter_mut().enumerate() {
                if let Some(label) = labels[i] {
                    if n == 0 {
                        side.first = Some(label);
                    }
                    if previous[i].is_some_and(|p| p + 1 != label) {
                        side.jumps += 1;
                    }
                } else if frame[i] == 0.0 {
                    side.zeros += 1;
                } else {
                    side.invalid += 1;
                }
            }
            // A zero or invalid frame breaks adjacency. Do not bridge it.
            previous = labels;
            if let [Some(l), Some(r)] = labels {
                paired += 1;
                disagree += usize::from(l != r);
            }
        }
        for side in &mut sides {
            if side.zeros + side.invalid + side.jumps != 0 {
                side.first = None;
            }
        }
        Self {
            packet,
            sides,
            paired,
            disagree,
        }
    }
}

pub(super) struct Failures {
    rows: Vec<Failure>,
    omitted: u64,
}

impl Failures {
    pub(super) fn new() -> Self {
        Self {
            rows: Vec::with_capacity(LIMIT),
            omitted: 0,
        }
    }

    pub(super) fn observe(&mut self, packet: u64, pcm: &[[f32; 2]]) {
        if self.rows.len() < LIMIT {
            self.rows.push(Failure::inspect(packet, pcm));
        } else {
            self.omitted += 1;
        }
    }

    pub(super) fn write(&self, out: &mut impl Write) -> io::Result<()> {
        writeln!(
            out,
            "system channel failures: {} retained, {} omitted",
            self.rows.len(),
            self.omitted
        )?;
        for row in &self.rows {
            write!(out, "system channel failure: {}", row.packet)?;
            for side in &row.sides {
                write!(out, " {} {} {} ", side.zeros, side.invalid, side.jumps)?;
                match side.first {
                    Some(i) => write!(out, "{i}")?,
                    None => write!(out, "-")?,
                }
            }
            writeln!(out, " {} {}", row.paired, row.disagree)?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn distinguish_muted_stereo_and_valid_but_shifted_channels() {
        let muted = Failure::inspect(0, &[[0.0, -0.0]; 128]);
        assert_eq!(muted.paired, 0);
        assert!(
            muted
                .sides
                .iter()
                .all(|c| c.zeros == 128 && c.first.is_none())
        );
        let shifted: [[f32; 2]; 128] =
            std::array::from_fn(|i| [sample(i as u32), sample(i as u32 + 128)]);
        let mut trace = Failures::new();
        trace.observe(1, &shifted);
        trace.observe(2, &shifted.map(|[l, _]| [l, 0.0]));
        let mut out = Vec::new();
        trace.write(&mut out).unwrap();
        assert_eq!(
            String::from_utf8(out).unwrap(),
            concat!(
                "system channel failures: 2 retained, 0 omitted\n",
                "system channel failure: 1 0 0 0 0 0 0 0 128 128 128\n",
                "system channel failure: 2 0 0 0 0 128 0 0 - 0 0\n"
            )
        );
    }

    #[test]
    fn gaps_break_adjacency_without_inventing_source_steps() {
        let packet = [
            [sample(0), sample(0)],
            [0.0, sample(1)],
            [sample(100), sample(2)],
            [sample(99), f32::INFINITY],
            [sample(100), -sample(4)],
            [f32::NAN, sample(7)],
        ];
        let row = Failure::inspect(1, &packet);
        assert_eq!(
            row.sides[0],
            Channel {
                zeros: 1,
                invalid: 1,
                jumps: 1,
                first: None
            }
        );
        assert_eq!(
            row.sides[1],
            Channel {
                zeros: 0,
                invalid: 2,
                jumps: 0,
                first: None
            }
        );
        assert_eq!((row.paired, row.disagree), (2, 1));
        assert_eq!(decode(sample(4_800_000)), None);
    }

    #[test]
    fn only_unverified_packets_consume_capacity() {
        let mut trace = super::super::Packets::new();
        for _ in 0..LIMIT + 3 {
            trace.observe(&[[sample(0); 2]], false, true);
            trace.observe(&[[0.0; 2]], false, true);
        }
        assert_eq!(trace.failures.rows.len(), LIMIT);
        assert_eq!(
            trace.failures.rows[LIMIT - 1].packet,
            (2 * LIMIT - 1) as u64
        );
        assert_eq!(trace.failures.omitted, 3);
        let mut out = Vec::new();
        trace.failures.write(&mut out).unwrap();
        let report = String::from_utf8(out).unwrap();
        assert!(report.starts_with("system channel failures: 512 retained, 3 omitted\n"));
        assert_eq!(report.lines().count(), LIMIT + 1);
    }
}
