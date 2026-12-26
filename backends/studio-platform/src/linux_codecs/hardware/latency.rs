//! Match wall-clock readings on the encoder pads after EOS. Hardware may
//! buffer multiple frames, change threads and use a different PTS origin.
use super::{check_time, gst};
use gst::prelude::*;
use std::{
    sync::mpsc::{Receiver, sync_channel},
    time::{Duration, Instant},
};

#[derive(Debug, PartialEq, Eq)]
pub struct Latency {
    pub p50: Duration,
    pub p95: Duration,
    pub max: Duration,
    /// Zero-based index of the first frame at the observed maximum.
    pub max_index: u32,
    /// Service intervals exceeding one frame period, including queue time.
    pub over_period: u32,
}

type Mark = Option<(u64, Instant)>;

pub(super) struct Probe {
    input: Receiver<Mark>,
    output: Receiver<Mark>,
    frames: u32,
}

impl Probe {
    pub(super) fn install(codec: &gst::Element, frames: u32) -> Option<Self> {
        let watch = |name| {
            // A spare slot makes an extra buffer visible even if the channel
            // fills. Do not keep buffers alive or wait for the measuring task.
            let (sender, receiver) = sync_channel(frames as usize + 1);
            codec
                .static_pad(name)?
                .add_probe(gst::PadProbeType::BUFFER, move |_, info| {
                    let now = Instant::now();
                    let pts = info.buffer().and_then(|buf| buf.pts());
                    let _ = sender.try_send(pts.map(|pts| (pts.nseconds(), now)));
                    gst::PadProbeReturn::Ok
                })?;
            Some(receiver)
        };
        Some(Self {
            input: watch("sink")?,
            output: watch("src")?,
            frames,
        })
    }

    pub(super) fn finish(self, fps: u32) -> Option<Latency> {
        summarize(
            self.input.try_iter(),
            self.output.try_iter(),
            self.frames,
            fps,
        )
    }
}

fn summarize(
    mut inputs: impl Iterator<Item = Mark>,
    mut outputs: impl Iterator<Item = Mark>,
    frames: u32,
    fps: u32,
) -> Option<Latency> {
    let mut samples = Vec::with_capacity(frames as usize);
    let mut first = None;
    let mut max_index = 0;
    let mut max = Duration::ZERO;
    let mut over_period = 0;
    for index in 0..frames {
        let (input, start) = inputs.next()??;
        let (output, end) = outputs.next()??;
        let (input_base, output_base) = *first.get_or_insert((input, output));
        check_time(input_base, index, fps, input, None).ok()?;
        check_time(output_base, index, fps, output, None).ok()?;
        if (input - input_base).abs_diff(output - output_base) > 1 {
            return None;
        }
        let elapsed = end.checked_duration_since(start)?;
        if elapsed > max {
            max = elapsed;
            max_index = index;
        }
        if elapsed.as_nanos() * u128::from(fps) > 1_000_000_000 {
            over_period += 1;
        }
        samples.push(elapsed);
    }
    if inputs.next().is_some() || outputs.next().is_some() || samples.is_empty() {
        return None;
    }
    samples.sort_unstable();
    let nearest = |percent: usize| samples[(percent * samples.len()).div_ceil(100) - 1];
    Some(Latency {
        p50: nearest(50),
        p95: nearest(95),
        max,
        max_index,
        over_period,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn buffered_pairs_allow_fixed_pts_offset_and_use_nearest_rank() {
        let start = Instant::now();
        let ms = Duration::from_millis;
        let inputs = (0..20).map(|i| Some((i * 50_000_000, start + ms(i * 50))));
        let outputs = (0..20).map(|i| {
            Some((
                3_600_000_000_000 + i * 50_000_000,
                start + ms(i * 50 + 100 - i),
            ))
        });
        assert_eq!(
            summarize(inputs, outputs, 20, 20),
            Some(Latency {
                p50: ms(90),
                p95: ms(99),
                max: ms(100),
                max_index: 0,
                over_period: 20
            })
        );
    }

    #[test]
    fn compare_exact_frame_period_and_keep_the_first_peak_index() {
        let start = Instant::now();
        let ns = Duration::from_nanos;
        for (fps, period) in [(30, 33_333_333), (60, 16_666_666), (20, 50_000_000)] {
            let stamp = |index: u64, delay| {
                let pts = index * 1_000_000_000 / u64::from(fps);
                Some((pts, start + ns(pts) + ns(delay)))
            };
            let inputs = (0..4).map(|index| stamp(index, 0));
            let outputs = [period, period + 1, period + 1, period]
                .into_iter()
                .enumerate()
                .map(|(i, delay)| stamp(i as u64, delay));
            let latency = summarize(inputs, outputs, 4, fps).unwrap();
            assert_eq!(latency.max, ns(period + 1));
            assert_eq!(latency.max_index, 1);
            assert_eq!(latency.over_period, 2);
        }
    }

    #[test]
    fn discard_the_whole_measurement_if_a_pair_is_ambiguous() {
        let now = Instant::now();
        let a = Some((0, now));
        let b = Some((50_000_000, now + Duration::from_millis(50)));
        let late = Some((50_000_000, now + Duration::from_millis(60)));
        for items in [
            vec![a],
            vec![a, b, b],
            vec![a, None],
            vec![a, a],
            vec![b, a],
        ] {
            assert!(summarize([a, b].into_iter(), items.iter().copied(), 2, 20).is_none());
            assert!(summarize(items.into_iter(), [a, b].into_iter(), 2, 20).is_none());
        }
        assert!(summarize([a, late].into_iter(), [a, b].into_iter(), 2, 20).is_none());
    }
}
