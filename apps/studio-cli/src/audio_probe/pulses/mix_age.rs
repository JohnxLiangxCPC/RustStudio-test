//! Linux calibration only. Measure when the block containing each marker
//! began mixing, relative to that frame on the corrected graph timeline.
use std::io::{self, Write};
use studio_core::audio::FRAMES;
use studio_media::SAMPLE_RATE;

// Valid pairs can be separated by 250 ms, plus a burst and its quiet
// guard. Check the block number even on a delayed or invalid detection.
const BLOCKS: usize = 32;

pub(super) struct Clock {
    recent: Box<[Option<(u64, i64)>; BLOCKS]>,
    pairs: Vec<Option<[i64; 2]>>,
}

fn nanos(frame: u64) -> i128 {
    let rate = i128::from(SAMPLE_RATE);
    (i128::from(frame) * 1_000_000_000 + rate / 2) / rate
}

impl Clock {
    pub(super) fn new(seconds: u32) -> Self {
        Self {
            recent: Box::new([None; BLOCKS]),
            pairs: Vec::with_capacity(seconds as usize + 1),
        }
    }

    pub(super) fn begin(&mut self, offset: u64, first: u64, now: u64) {
        let block = offset / FRAMES as u64;
        let lag = i128::from(now) - nanos(first);
        self.recent[block as usize % BLOCKS] = i64::try_from(lag).ok().map(|age| (block, age));
    }

    fn age(&self, onset: u64) -> Option<i64> {
        let block = onset / FRAMES as u64;
        let (observed, age) = self.recent[block as usize % BLOCKS]?;
        if observed != block {
            return None;
        }
        age.checked_sub(nanos(onset % FRAMES as u64) as i64)
    }

    pub(super) fn accept(&mut self, [system, mic]: [u64; 2]) {
        let pair = self.age(system).zip(self.age(mic)).map(|(s, m)| [s, m]);
        self.pairs.push(pair);
    }

    pub(super) fn write(&self, mut out: impl Write) -> io::Result<()> {
        for (index, pair) in self.pairs.iter().enumerate() {
            match pair {
                Some([system, mic]) => writeln!(
                    out,
                    "Pulse mix age {index}: system {system} ns, microphone {mic} ns"
                )?,
                None => writeln!(out, "Pulse mix age {index}: unavailable")?,
            }
        }
        Ok(())
    }
}

#[test]
fn onset_uses_its_own_block_before_guard_confirmation() {
    let mut clock = Clock::new(3);
    clock.begin(0, 48000, 1_050_000_000);
    clock.begin(480, 48480, 1_061_000_000);
    clock.begin(960, 48960, 1_077_000_000);
    clock.accept([240, 480]);
    clock.accept([479, 481]);
    assert_eq!(
        clock.pairs,
        [
            Some([45_000_000, 51_000_000]),
            Some([40_020_833, 50_979_167])
        ]
    );
}

#[test]
fn signed_ages_do_not_reuse_stale_ring_slots_or_grow_after_reservation() {
    let mut clock = Clock::new(3);
    let capacity = clock.pairs.capacity();
    clock.begin(0, 48000, 999_000_000);
    clock.accept([0, 0]);
    let offset = (BLOCKS * FRAMES) as u64;
    clock.begin(offset, 48000 + offset, 1_370_000_000);
    clock.accept([0, offset]);
    clock.accept([offset, offset]);
    let mut out = Vec::new();
    clock.write(&mut out).unwrap();
    assert_eq!(
        String::from_utf8(out).unwrap(),
        "Pulse mix age 0: system -1000000 ns, microphone -1000000 ns\nPulse mix age 1: unavailable\nPulse mix age 2: system 50000000 ns, microphone 50000000 ns\n"
    );
    assert_eq!(clock.pairs.capacity(), capacity);
    assert!(clock.write(&mut [0; 1][..]).is_err());
}
