//! Crossfade two sets of spans on the same live background. Each step
//! produces one overlay, so it needs only one full-resolution composition.
use super::{HEIGHT, Overlay, Span, WIDTH};

/// Current run or transparent gap, and the next boundary on this row.
fn sample<'a>(runs: &mut &'a [Span], x: usize, y: usize) -> (Option<&'a Span>, usize) {
    while let Some((run, tail)) = runs.split_first() {
        if run.y > y {
            break;
        }
        if run.y == y {
            if run.x > x {
                return (None, run.x);
            }
            if run.x + run.len > x {
                return (Some(run), run.x + run.len);
            }
        }
        *runs = tail;
    }
    (None, WIDTH)
}

impl Overlay {
    /// Premultiplied interpolation in the same limited-range space as
    /// compose(). A missing layer reveals the current capture, never black.
    /// The caller can use the original endpoints for phases 0 and 255.
    pub fn crossfade(from: Option<&Self>, to: Option<&Self>, phase: u8) -> Self {
        let mut left: &[Span] = from.map_or(&[], |s| &s.0);
        let mut right: &[Span] = to.map_or(&[], |s| &s.0);
        let mut output = Vec::with_capacity(left.len().max(right.len()));
        let step = u32::from(phase);
        for y in 0..HEIGHT {
            let mut x = 0;
            while x < WIDTH {
                let (a, end_a) = sample(&mut left, x, y);
                let (b, end_b) = sample(&mut right, x, y);
                let end = end_a.min(end_b);
                let wa = (255 - step) * a.map_or(0, |s| u32::from(s.alpha));
                let wb = step * b.map_or(0, |s| u32::from(s.alpha));
                let total = wa + wb;
                let alpha = ((total + 127) / 255) as u8;
                if alpha > 0 {
                    let color = std::array::from_fn(|i| {
                        let sum = wa * a.map_or(0, |s| u32::from(s.color[i]))
                            + wb * b.map_or(0, |s| u32::from(s.color[i]));
                        ((sum + total / 2) / total) as u8
                    });
                    output.push(Span {
                        x,
                        y,
                        len: end - x,
                        color,
                        alpha,
                    });
                }
                x = end;
            }
        }
        Self(output)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::Yuv420Layout;
    use studio_media::codec::RecordingMode;

    #[test]
    fn crossfade_respects_both_row_boundaries_and_the_current_background() {
        let mut pixels = vec![[0; 4]; WIDTH * HEIGHT];
        pixels[1..4].fill([255, 0, 0, 255]);
        pixels[WIDTH * HEIGHT - 1] = [255, 255, 255, 255];
        let left = Overlay::new(&pixels).unwrap();
        pixels.fill([0; 4]);
        pixels[2..6].fill([0, 0, 255, 128]);
        let right = Overlay::new(&pixels).unwrap();
        let mode = RecordingMode::Hd30;
        for layout in [Yuv420Layout::Nv12, Yuv420Layout::I420] {
            let source: Vec<u8> = (0..mode.nv12_bytes())
                .map(|i| (16 + i % 220) as u8)
                .collect();
            let render = |o: &Overlay| o.compose(mode, layout, &source).unwrap();
            let a = render(&left);
            let b = render(&right);
            for phase in [0, 64, 128, 192, 255] {
                let actual = render(&Overlay::crossfade(Some(&left), Some(&right), phase));
                if phase == 0 {
                    assert_eq!(actual, a);
                }
                if phase == 255 {
                    assert_eq!(actual, b);
                }
                for ((&v, &l), &r) in actual.iter().zip(&a).zip(&b) {
                    assert!(super::super::mix(l, r, phase).abs_diff(v) <= 1);
                }
            }
        }
    }

    #[test]
    fn crossfade_to_transparent_keeps_color_until_zero_coverage() {
        let layer = Overlay::new(&vec![[88, 217, 186, 255]; WIDTH * HEIGHT]).unwrap();
        for phase in [1, 127, 254] {
            let out = Overlay::crossfade(Some(&layer), None, phase);
            let into = Overlay::crossfade(None, Some(&layer), 255 - phase);
            for intermediate in [out, into] {
                assert_eq!(intermediate.0.len(), HEIGHT);
                assert!(
                    intermediate
                        .0
                        .iter()
                        .all(|s| s.color == layer.0[0].color && s.alpha == 255 - phase)
                );
            }
        }
        assert!(Overlay::crossfade(None, None, 128).is_empty());
        assert!(Overlay::crossfade(Some(&layer), None, 255).is_empty());
    }
}
