//! Short private graph only. Keep two seconds so the reported return can
//! start between 480-frame blocks, and never print individual samples.
use super::{Bin, FRAMES, SAMPLE_RATE, Stereo, io};

const LIMIT: usize = 2 * SAMPLE_RATE as usize;

pub(super) struct Returns {
    pcm: [Vec<Stereo>; 3],
}

impl Returns {
    pub(super) fn new() -> Self {
        Self {
            pcm: std::array::from_fn(|_| Vec::with_capacity(LIMIT)),
        }
    }

    pub(super) fn push(&mut self, track: usize, samples: &[Stereo]) {
        let dst = &mut self.pcm[track];
        dst.extend_from_slice(&samples[..samples.len().min(LIMIT - dst.len())]);
    }

    pub(super) fn write(
        &self,
        mut out: impl io::Write,
        first: u64,
        submitted: u64,
        hann: &[f64; FRAMES],
        coefficients: [f64; 2],
    ) -> io::Result<()> {
        let Ok(first) = usize::try_from(first) else {
            return Ok(());
        };
        let Some(end) = first.checked_add(2 * FRAMES) else {
            return Ok(());
        };
        if first < 2 * FRAMES || end as u64 > submitted || self.pcm.iter().any(|v| v.len() < end) {
            return Ok(());
        }
        let zeros = |track: usize, side: usize| {
            self.pcm[track][first..first + FRAMES]
                .iter()
                .position(|frame| frame[side] != 0.)
                .unwrap_or(FRAMES)
        };
        writeln!(
            out,
            "Private return zeros: {first} {} {} {} {}",
            zeros(0, 0),
            zeros(0, 1),
            zeros(1, 0),
            zeros(1, 1)
        )?;
        for (shift, start) in [(-2, first - 2 * FRAMES), (0, first), (1, first + FRAMES)] {
            for (route, coefficient) in coefficients.into_iter().enumerate() {
                for side in 0..2 {
                    let amplitude = |track: usize| {
                        let mut bin = Bin::default();
                        let window = &self.pcm[track][start..start + FRAMES];
                        for (sample, weight) in window.iter().zip(hann) {
                            bin.add(f64::from(sample[side]) * weight, coefficient);
                        }
                        bin.level(coefficient)
                    };
                    writeln!(
                        out,
                        "Private return tones: {first} {shift} {route} {side} {:.9} {:.9}",
                        amplitude(route),
                        amplitude(2)
                    )?;
                }
            }
        }
        Ok(())
    }
}

#[test]
fn compare_off_grid_stereo_before_gain_and_after_limiting() {
    let trace = super::Trace::new();
    let first = FRAMES * 3 + 31;
    let end = first + 2 * FRAMES;
    let mut pcm = Returns::new();
    let mut input = vec![[0.; 2]; end];
    for (i, sample) in input[first..first + FRAMES].iter_mut().enumerate() {
        sample[1] = (0.2 * (std::f64::consts::TAU * 660. * i as f64 / 48000.).sin()) as f32;
    }
    for block in input.chunks(FRAMES) {
        pcm.push(0, block);
        pcm.push(1, &vec![[0.; 2]; block.len()]);
    }
    for block in input.chunks(800) {
        pcm.push(
            2,
            &block
                .iter()
                .map(|pair| [0.5 * pair[1], 0.])
                .collect::<Vec<_>>(),
        );
    }
    let report = |start, submitted| {
        let mut text = Vec::new();
        pcm.write(&mut text, start, submitted, &trace.hann, trace.coefficients)
            .unwrap();
        String::from_utf8(text).unwrap()
    };
    assert!(report(first as u64, end as u64 - 1).is_empty());
    assert!(report(u64::MAX, u64::MAX).is_empty());
    assert!(report(0, end as u64).is_empty());
    let rows = report(first as u64, end as u64);
    assert_eq!(rows.lines().count(), 13);
    assert!(rows.starts_with("Private return zeros: 1471 480 1 480 480\n"));
    let levels = |key: &str| {
        let row = rows.lines().find(|s| s.starts_with(key)).unwrap();
        row.split_whitespace()
            .skip(7)
            .map(|s| s.parse::<f64>().unwrap())
            .collect::<Vec<_>>()
    };
    let left = levels("Private return tones: 1471 0 0 0 ");
    let right = levels("Private return tones: 1471 0 0 1 ");
    assert_eq!((left[0], right[1]), (0., 0.));
    assert!((left[1] - 0.1).abs() < 0.001);
    assert!((right[0] - 0.2).abs() < 0.001);
    pcm.push(0, &vec![[0.; 2]; LIMIT]);
    assert_eq!(pcm.pcm[0].len(), LIMIT);
}
