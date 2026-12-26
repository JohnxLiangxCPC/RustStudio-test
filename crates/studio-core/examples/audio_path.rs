//! Offline CPU comparison of two 48 kHz endpoints, 512-frame capture
//! packets and 480-frame mixer reads. No playback, files or wall-clock sleeps.
use std::hint::black_box;
use studio_core::audio::{ClockedInput, FRAMES, SharedGaps, Source, limit};
use studio_media::{
    SAMPLE_RATE, Stereo,
    frame::{AudioBlock, Layout, Timestamp},
};

const PACKET: usize = 512;
const BASE: u64 = (1 << 54) + 137;
const RATE: u64 = SAMPLE_RATE as u64;
const BLOCKS: u64 = 6000;

#[derive(Clone, Copy, PartialEq)]
enum Mode {
    Aligned,
    Drift,
    Loss,
}

#[derive(Default)]
struct Endpoint {
    input: ClockedInput,
    source: Source,
    next: u64,
    missing: u64,
}

impl Endpoint {
    fn feed(&mut self, mode: Mode, index: usize, first: u64, packet: &[Stereo; PACKET]) {
        let rate = if mode == Mode::Drift {
            [48006, 47991][index]
        } else {
            RATE
        };
        while self.next * RATE / rate < first + RATE / 20 {
            let stamp = BASE + self.next * RATE / rate;
            let sequence = self.next / PACKET as u64;
            self.next += PACKET as u64;
            if mode == Mode::Loss && sequence % 61 < [2, 3][index] {
                continue;
            }
            self.input.push(stamp, packet, false).unwrap();
        }
    }
}

#[derive(Default, Debug, PartialEq)]
struct Summary {
    missing: [u64; 2],
    shared: usize,
    checksum: u64,
}

fn exercise(mode: Mode, blocks: u64, verify: bool) -> Summary {
    let packets: [[Stereo; PACKET]; 2] = std::array::from_fn(|channel| {
        std::array::from_fn(|i| {
            let n = ((i * 139 + channel * 37) % 509) as f32;
            [(n - 254.0) / 256.0, (239.0 - n) / 288.0]
        })
    });
    let mut devices = [Endpoint::default(), Endpoint::default()];
    let rate = SAMPLE_RATE.try_into().unwrap();
    let mut summary = Summary::default();
    let mut common = SharedGaps::default();
    for block in 0..blocks {
        let first = block * FRAMES as u64;
        let mut mix = [[0.0; 2]; FRAMES];
        let mut system = None;
        for (i, device) in devices.iter_mut().enumerate() {
            device.feed(mode, i, first, black_box(&packets[i]));
            let mut samples = [[0.0; 2]; FRAMES];
            let coverage = device.input.read_coverage(BASE + first, &mut samples);
            let received = coverage.received();
            device.missing += (FRAMES - received) as u64;
            if let Some(left) = &system {
                summary.shared += common.observe(left, &coverage).unwrap();
            } else {
                system = Some(coverage);
            }
            let pts = Timestamp {
                ticks: (BASE + first) as i64,
                ticks_per_second: rate,
            };
            let input = (received > 0).then(|| {
                AudioBlock::new(
                    BASE + first,
                    pts,
                    rate,
                    Layout::Stereo,
                    samples.as_flattened(),
                )
                .unwrap()
            });
            let meter = device
                .source
                .add(input, [0.625, 0.875][i], &mut mix)
                .unwrap();
            black_box(meter);
        }
        limit(&mut mix);
        black_box(&mix);
        if verify {
            // Separate untimed comparison pass over every output sample.
            for sample in mix.as_flattened() {
                summary.checksum = summary
                    .checksum
                    .wrapping_mul(31)
                    .wrapping_add(u64::from(sample.to_bits()));
            }
        }
    }
    summary.missing = devices.map(|d| d.missing);
    summary
}

fn main() {
    let args: Vec<_> = std::env::args().skip(1).collect();
    let mode = match args.first().map(String::as_str) {
        Some("aligned") => Mode::Aligned,
        Some("drift") => Mode::Drift,
        Some("loss") => Mode::Loss,
        _ => panic!("expected aligned, drift or loss"),
    };
    let verify = match &args[1..] {
        [] => false,
        [flag] if flag == "--verify" => true,
        _ => panic!("expected optional --verify"),
    };
    let summary = exercise(mode, BLOCKS, verify);
    println!("{} {BLOCKS} blocks {summary:?}", args[0]);
}

#[test]
fn loss_schedule_counts_both_devices_and_overlap() {
    let complete = exercise(Mode::Aligned, 200, true);
    assert_eq!(complete.missing, [0; 2]);
    assert_eq!(complete.shared, 0);
    let drift = exercise(Mode::Drift, 200, true);
    assert_eq!(drift.missing, [0; 2]);
    assert_ne!(drift.checksum, complete.checksum);
    let loss = exercise(Mode::Loss, 200, true);
    assert_eq!(loss.missing, [4096, 6144]);
    assert_eq!(loss.shared, 4096);
    assert_ne!(loss.checksum, complete.checksum);
}
