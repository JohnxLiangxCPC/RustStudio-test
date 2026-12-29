//! Offline dual-clock replay of short marked losses on 1024 -> 256 transitions.
//! Each source owns one channel so decoding can locate its markers independently.
use serde_json::{Value, json};
use std::io::{BufWriter, Write};
use studio_core::audio::{
    BlockCoverage, ClockedInput, FRAMES, MixBlock, SharedGaps, Source, limit,
};
use studio_media::frame::{AudioBlock, Layout, Timestamp};

const RATE: u64 = 48_000;
const PERIOD: u64 = 10 * RATE;
const LEAD: u64 = RATE / 20;

struct Device {
    channel: usize,
    hz: u64,
    sent: u64,
    length: usize,
    input: ClockedInput,
    source: Source,
    events: Vec<[u64; 4]>,
}

impl Device {
    fn new(channel: usize, hz: u64) -> Self {
        Self {
            channel,
            hz,
            sent: 0,
            length: 1024,
            input: ClockedInput::default(),
            source: Source::default(),
            events: Vec::new(),
        }
    }

    fn stamp(&self) -> u64 {
        self.sent * RATE / self.hz
    }

    fn feed(&mut self, until: u64, inject: bool) {
        while self.stamp() < until {
            let group = self.stamp() / PERIOD;
            let short = (113_500..192_000).contains(&(self.stamp() % PERIOD));
            let length = if short { 256 } else { 1024 };
            let transition = short && self.length == 1024;
            let affected = match group % 3 {
                0 => true,
                1 => self.channel == 0,
                _ => self.channel == 1,
            };
            let marked = inject && transition && affected;
            if marked {
                // Remove actual device samples. The next pulse must stay on
                // the same physical clock, not shift by the number omitted.
                let skipped = if group.is_multiple_of(2) { 73 } else { 53 };
                let previous = self.input.corrected_end().unwrap();
                self.sent += skipped;
                let resume = self.stamp();
                assert!((1..=96).contains(&(resume - previous)));
                self.events.push([group, skipped, previous, resume]);
            }

            let mut packet = [[0.0; 2]; 1024];
            let onset = self.hz * [5, 6][self.channel] / 10;
            for (n, sample) in packet[..length].iter_mut().enumerate() {
                let phase = (self.sent + n as u64) % self.hz;
                if (onset..onset + 480).contains(&phase) {
                    sample[self.channel] = 0.75;
                }
            }
            let stamp = self.stamp();
            let reading = self.input.push(stamp, &packet[..length], marked).unwrap();
            assert_eq!(reading.reset, marked || self.sent == 0);
            self.length = length;
            self.sent += length as u64;
        }
    }

    fn mix(&mut self, first: u64, inject: bool, mix: &mut MixBlock) -> BlockCoverage {
        self.feed(first + LEAD, inject);
        let mut samples = [[0.0; 2]; FRAMES];
        let coverage = self.input.read_coverage(first, &mut samples);
        for index in coverage.missing_offsets() {
            let [_, _, start, end] = *self.events.last().expect("unexpected missing sample");
            assert!((start..end).contains(&(first + index as u64)));
        }
        let rate = std::num::NonZeroU32::new(RATE as u32).unwrap();
        let pts = Timestamp {
            ticks: first as i64,
            ticks_per_second: rate,
        };
        let block =
            AudioBlock::new(first, pts, rate, Layout::Stereo, samples.as_flattened()).unwrap();
        self.source.add(Some(block), 1.0, mix).unwrap();
        coverage
    }

    fn report(&self) -> Value {
        let stats = self.input.rate_stats();
        let gaps = self.input.gaps();
        let expected: u64 = self.events.iter().map(|[_, _, a, b]| b - a).sum();
        assert_eq!(gaps.expired + gaps.underrun, 0);
        assert_eq!(gaps.holes, expected);
        assert_eq!(gaps.runs, self.events.len() as u64);
        assert_eq!(stats.resets.total(), stats.resets.marked);
        assert_eq!(stats.resets.marked, gaps.runs);
        assert_eq!(stats.outside_limit, 0);
        json!({"hz": self.hz, "events": self.events, "holes": gaps.holes, "ppm": stats.mean_ppm(),
               "windows": stats.windows, "measured": stats.input_frames, "interrupted": stats.interrupted_frames,
               "pending": stats.pending_frames, "device_frames": self.sent})
    }
}

fn replay(seconds: u64, inject: bool, mut out: impl Write) -> std::io::Result<Value> {
    let mut system = Device::new(0, 48_006);
    let mut mic = Device::new(1, 47_991);
    let mut gaps = SharedGaps::default();
    let mut shared = 0;
    let mut bytes = [0_u8; FRAMES * 8];
    for first in (0..seconds * RATE).step_by(FRAMES) {
        let mut mix = [[0.0; 2]; FRAMES];
        let a = system.mix(first, inject, &mut mix);
        let b = mic.mix(first, inject, &mut mix);
        shared += gaps.observe(&a, &b).unwrap();
        limit(&mut mix);
        for (raw, sample) in bytes
            .as_chunks_mut::<4>()
            .0
            .iter_mut()
            .zip(mix.as_flattened())
        {
            raw.copy_from_slice(&sample.to_le_bytes());
        }
        out.write_all(&bytes)?;
    }
    out.flush()?;
    Ok(
        json!({"seconds": seconds, "inject": inject, "system": system.report(),
              "microphone": mic.report(), "shared": shared}),
    )
}

fn main() -> std::io::Result<()> {
    let mut args = std::env::args().skip(1);
    let seconds = args.next().unwrap().parse().unwrap();
    assert!(matches!(seconds, 60 | 3600));
    let inject = match args.next().as_deref() {
        Some("control") => false,
        Some("marked") => true,
        _ => panic!("expected control or marked"),
    };
    let path = args.next().expect("path to new PCM file");
    assert!(args.next().is_none());
    let out = BufWriter::new(std::fs::File::create_new(path)?);
    println!("{}", replay(seconds, inject, out)?);
    Ok(())
}

#[test]
fn six_period_changes_visit_all_routes_and_both_lengths() {
    for inject in [false, true] {
        let row = replay(60, inject, std::io::sink()).unwrap();
        for name in ["system", "microphone"] {
            let events = row[name]["events"].as_array().unwrap();
            assert_eq!(events.len(), if inject { 4 } else { 0 });
        }
        assert_eq!(row["shared"].as_u64().unwrap() > 0, inject);
    }
}
