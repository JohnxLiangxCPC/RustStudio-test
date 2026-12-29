//! A fresh delivery-driven mix for each synthetic retry. Export only coverage.
#[path = "deadline.rs"]
mod deadline;
use serde_json::{Value, json};
use std::num::NonZeroU32;
use studio_core::audio::{ClockedInput, FRAMES, SharedGaps, Source, limit};
use studio_media::{
    SAMPLE_RATE, Stereo,
    frame::{AudioBlock, Layout, Timestamp},
};

#[derive(Default)]
pub struct Coverage {
    schedule: deadline::Schedule,
    clocks: [ClockedInput; 2],
    sources: [Source; 2],
    starts: [Option<u64>; 2],
    next: Option<u64>,
    gaps: [Vec<[u64; 2]>; 2],
    shared: SharedGaps,
    both: usize,
    peak: f32,
}

impl Coverage {
    pub fn push(&mut self, i: usize, first: u64, samples: &[Stereo], marked: bool) {
        self.schedule.record(i, first, samples.len(), marked);
        self.clocks[i]
            .push(first, samples, marked)
            .expect("invalid capture timestamp");
        self.starts[i].get_or_insert(first);
    }

    pub fn drain(&mut self) {
        let [Some(a), Some(b)] = self.starts else {
            return;
        };
        let mut cursor = self.next.unwrap_or(a.max(b));
        let end = self.clocks.each_ref().map(|c| c.corrected_end().unwrap());
        // Only complete blocks inside both corrected timelines are comparable.
        while cursor + FRAMES as u64 <= end[0].min(end[1]) {
            self.block(cursor);
            cursor += FRAMES as u64;
        }
        self.next = Some(cursor);
    }

    fn block(&mut self, first: u64) {
        let rate = NonZeroU32::new(SAMPLE_RATE).unwrap();
        let pts = Timestamp {
            ticks: first.try_into().unwrap(),
            ticks_per_second: rate,
        };
        let mut mixed = [[0.0; 2]; FRAMES];
        let mut inputs = [[[0.0; 2]; FRAMES]; 2];
        let masks: [_; 2] = std::array::from_fn(|i| {
            let samples = &mut inputs[i];
            let mask = self.clocks[i].read_coverage(first, samples);
            for range in mask.missing_ranges() {
                assert!(samples[range.clone()].iter().all(|s| *s == [0.0; 2]));
                let start = first + range.start as u64;
                let end = first + range.end as u64;
                match self.gaps[i].last_mut() {
                    Some(last) if last[1] == start => last[1] = end,
                    _ => self.gaps[i].push([start, end]),
                }
            }
            let block = (mask.received() > 0).then(|| {
                AudioBlock::new(first, pts, rate, Layout::Stereo, samples.as_flattened()).unwrap()
            });
            self.sources[i].add(block, 0.5, &mut mixed).unwrap();
            mask
        });
        self.both += self.shared.observe(&masks[0], &masks[1]).unwrap();
        limit(&mut mixed);
        let [left, right] = &inputs;
        for ((sample, a), b) in mixed
            .as_flattened()
            .iter()
            .zip(left.as_flattened())
            .zip(right.as_flattened())
        {
            assert!((*sample - (a + b) * 0.5).abs() <= f32::EPSILON);
            self.peak = self.peak.max(sample.abs());
        }
    }

    pub fn deadlines(&self) -> [Value; 2] {
        let first = self.starts.iter().copied().flatten().max().unwrap();
        self.schedule.report(first, self.next.unwrap(), &self.gaps)
    }

    pub fn summary(&self) -> Value {
        let first = self.starts.iter().copied().flatten().max().unwrap();
        let end = self.next.unwrap();
        assert!(end > first && self.peak > 0.0);
        for (clock, ranges) in self.clocks.iter().zip(&self.gaps) {
            let stats = clock.gaps();
            let total: u64 = ranges.iter().map(|[a, b]| b - a).sum();
            assert_eq!(stats.expired + stats.holes + stats.underrun, total);
        }
        json!([first, end, self.gaps, self.both])
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn silent_pcm_is_present_and_first_and_last_partial_intervals_are_excluded() {
        let mut mix = Coverage::default();
        mix.push(0, 10, &[[0.25, 0.0]; FRAMES * 2], false);
        mix.drain();
        assert!(mix.next.is_none());
        mix.push(1, 110, &[[0.0; 2]; FRAMES + 80], false);
        mix.drain();
        assert_eq!(mix.summary(), json!([110, 590, [[], []], 0]));
    }

    #[test]
    fn only_the_intersection_of_staggered_cross_block_gaps_is_shared() {
        let mut mix = Coverage::default();
        let data = [[0.125; 2]; FRAMES * 4];
        for (i, start, end) in [(0, 400, 1100), (1, 900, 1500)] {
            mix.push(i, 0, &data[..start], false);
            mix.push(i, end as u64, &data[end..], true);
        }
        mix.drain();
        assert_eq!(
            mix.summary(),
            json!([0, 1920, [[[400, 1100]], [[900, 1500]]], 200])
        );
    }
}
