//! Replay only packet metadata after capture. No PCM leaves the mixer.
use serde_json::{Value, json};
use std::time::{Duration, Instant};
use studio_core::audio::{ClockedInput, FRAMES};

const LENGTH: usize = 70 * FRAMES; // 700 ms, whole slots at both frame rates.

struct Packet {
    at: Instant,
    first: u64,
    frames: usize,
    marked: bool,
}

#[derive(Default)]
pub(super) struct Schedule([Vec<Packet>; 2]);

type Masks = [Vec<bool>; 2];

impl Schedule {
    pub(super) fn record(&mut self, i: usize, first: u64, frames: usize, marked: bool) {
        self.0[i].push(Packet {
            at: Instant::now(),
            first,
            frames,
            marked,
        });
    }

    pub(super) fn report(&self, origin: u64, end: u64, gaps: &[Vec<[u64; 2]>; 2]) -> [Value; 2] {
        let limit = origin + LENGTH as u64;
        assert!(limit <= end);
        let baseline: Masks = std::array::from_fn(|i| {
            let mut missing = vec![false; LENGTH];
            for &[a, b] in &gaps[i] {
                if a < limit {
                    missing[(a - origin) as usize..(b.min(limit) - origin) as usize].fill(true);
                }
            }
            missing
        });
        [30, 60].map(|fps| self.replay(origin, fps, &baseline))
    }

    fn replay(&self, origin: u64, fps: u64, baseline: &Masks) -> Value {
        // The later first delivery stands in for picture zero. Neither a
        // preroll from an older stream nor a real video clock is assumed.
        let epoch = self.0[0][0].at.max(self.0[1][0].at);
        let mut missing: Masks = std::array::from_fn(|_| vec![false; LENGTH]);
        let mut late = [0; 2];
        let mut comparison = [[0u64; 3]; 3];
        let mut silence = Vec::new();
        for (i, packets) in self.0.iter().enumerate() {
            // Observe another 200 ms of deliveries after the last read.
            assert!(packets.last().unwrap().at >= epoch + Duration::from_millis(950));
            let mut clock = ClockedInput::default();
            let mut cursor = 0;
            let mut next = 0;
            let mut feed = |clock: &mut ClockedInput, p: &Packet| {
                silence.resize(p.frames, [0.0; 2]);
                clock.push(p.first, &silence, p.marked).unwrap();
            };
            for slot in 1..=fps * 7 / 10 {
                let due = epoch
                    + Duration::from_millis(50)
                    + Duration::from_nanos(slot * 1_000_000_000 / fps);
                while next < packets.len() && packets[next].at <= due {
                    feed(&mut clock, &packets[next]);
                    next += 1;
                }
                // Filling a partial block consumes it once, including its tail.
                while cursor < (slot * 48_000 / fps) as usize {
                    let mask = clock.read_coverage(origin + cursor as u64, &mut [[0.0; 2]; FRAMES]);
                    for j in mask.missing_offsets() {
                        missing[i][cursor + j] = true;
                    }
                    cursor += FRAMES;
                }
            }
            assert_eq!(cursor, LENGTH);
            for p in &packets[next..] {
                feed(&mut clock, p);
            }
            late[i] = clock.late_frames().total();
            assert!(late[i] <= missing[i].iter().filter(|&&x| x).count() as u64);
        }
        // Per source and intersection, count loss shared with the baseline
        // and loss seen only at the deadline. Track the reverse separately.
        for j in 0..LENGTH {
            let flags = |m: &Masks| [m[0][j], m[1][j], m[0][j] && m[1][j]];
            for (i, (base, due)) in flags(baseline).into_iter().zip(flags(&missing)).enumerate() {
                match (base, due) {
                    (true, true) => comparison[i][0] += 1,
                    (true, false) => comparison[i][1] += 1,
                    (false, true) => comparison[i][2] += 1,
                    (false, false) => {}
                }
            }
        }
        json!([comparison, late])
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    // Keep media PTS unchanged while withholding 100 ms of mic callbacks.
    fn schedule(hold: bool, drop: bool) -> Schedule {
        let now = Instant::now();
        let mut schedule = Schedule::default();
        for i in 0..2 {
            for block in 0..100 {
                if drop && block == 20 {
                    continue;
                }
                let delay = if hold && i == 1 && (30..40).contains(&block) {
                    40
                } else {
                    block
                };
                schedule.0[i].push(Packet {
                    at: now + Duration::from_millis(delay * 10),
                    first: block * 480,
                    frames: 480,
                    marked: drop && block == 21,
                });
            }
        }
        schedule
    }

    #[test]
    fn timely_and_truly_missing_packets_are_distinct() {
        for row in schedule(false, false).report(0, 48000, &[vec![], vec![]]) {
            assert_eq!(row, json!([[[0, 0, 0], [0, 0, 0], [0, 0, 0]], [0, 0]]));
        }
        let gaps = [vec![[9600, 10080]], vec![[9600, 10080]]];
        for row in schedule(false, true).report(0, 48000, &gaps) {
            assert_eq!(
                row,
                json!([[[480, 0, 0], [480, 0, 0], [480, 0, 0]], [0, 0]])
            );
        }
    }

    #[test]
    fn held_microphone_is_late_only_and_never_changes_system_coverage() {
        let [a, b] = schedule(true, false).report(0, 48000, &[vec![], vec![]]);
        assert_eq!(a, json!([[[0, 0, 0], [0, 0, 1920], [0, 0, 0]], [0, 1920]]));
        assert_eq!(a, b);
    }
}
