//! Offline dual-device PCM stress test. No OS endpoints or wall-clock sleeps.
use studio_core::audio::{ClockedInput, FRAMES, MixBlock};

const RATE: u64 = 48_000;
const BASE: u64 = 100_000;
const LEAD: u64 = RATE / 20;

struct SimulatedDevice {
    input: ClockedInput,
    rate: u64,
    sent: u64,
    pulses: u64,
    high: bool,
    last_edge: u64,
    max_error: u64,
}

impl SimulatedDevice {
    fn new(rate: u64) -> Self {
        Self {
            input: ClockedInput::default(),
            rate,
            sent: 0,
            pulses: 0,
            high: false,
            last_edge: 0,
            max_error: 0,
        }
    }

    fn feed(&mut self, until: u64) {
        // The physical endpoint supplies its actual number of samples per
        // second. Its clock stamps include deterministic +/- two-frame jitter.
        while self.sent * RATE / self.rate < until {
            let mut pcm = [[0.125, -0.125]; FRAMES];
            for (n, frame) in pcm.iter_mut().enumerate() {
                let phase = (self.sent + n as u64) % self.rate;
                if (self.rate / 2..self.rate / 2 + 480).contains(&phase) {
                    *frame = [0.75, -0.75];
                }
            }
            let jitter = (self.sent / FRAMES as u64 * 3 + 2) % 5;
            let stamp = BASE + self.sent * RATE / self.rate + jitter - 2;
            let reading = self.input.push(stamp, &pcm, false).unwrap();
            assert_eq!(reading.reset, self.sent == 0);
            self.sent += FRAMES as u64;
        }
    }

    fn measure(&mut self, first: u64, pcm: &mut MixBlock) {
        self.feed(first + LEAD);
        assert_eq!(self.input.read(BASE + first, pcm), FRAMES, "gap at {first}");
        for (i, &[left, right]) in pcm.iter().enumerate() {
            assert!(
                left >= 0.125 && left == -right,
                "signal dropout or channel mismatch"
            );
            let high = left >= 0.5;
            if high && !self.high {
                let edge = first + i as u64;
                let expected = self.pulses * RATE + RATE / 2;
                self.max_error = self.max_error.max(edge.abs_diff(expected));
                self.last_edge = edge;
                self.pulses += 1;
            }
            self.high = high;
        }
    }
}

fn main() {
    let seconds: u32 = std::env::args()
        .nth(1)
        .map_or(3600, |s| s.parse().expect("expected whole seconds"));
    assert!(seconds > 0);
    let mut fast = SimulatedDevice::new(48_006);
    let mut slow = SimulatedDevice::new(47_991);
    let mut block = [[0.0; 2]; FRAMES];
    let mut max_skew = 0;
    for index in 0..u64::from(seconds) * 100 {
        let first = index * FRAMES as u64;
        fast.measure(first, &mut block);
        slow.measure(first, &mut block);
        if fast.pulses == slow.pulses {
            max_skew = max_skew.max(fast.last_edge.abs_diff(slow.last_edge));
        }
    }
    for device in [fast, slow] {
        println!(
            "{} Hz: {} pulses, largest absolute error {} frames",
            device.rate, device.pulses, device.max_error
        );
        assert_eq!(device.pulses, u64::from(seconds));
        assert!(device.max_error <= 24);
    }
    println!("{seconds} synthetic seconds, maximum pair skew {max_skew} frames at 48 kHz");
    assert!(max_skew <= 24);
}
