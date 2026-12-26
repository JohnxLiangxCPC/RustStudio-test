//! A translated, unscaled image maps consecutive pixel centers to consecutive
//! texels. Clip both ends once and keep arbitrary transforms on the affine path.
use super::{Blend, Compositor, LayerQuad, ReferenceError, ReferenceFrame, Sampling, SceneItemId};

#[derive(Debug, PartialEq)]
struct Span {
    source: usize,
    target: usize,
    count: usize,
}

fn span(quad: &LayerQuad, axis: usize, source: u32, target: u32) -> Option<Span> {
    let start = f64::from(quad.corners[0][axis]);
    let end = f64::from(quad.corners[2][axis]);
    if start.fract() != 0.0 || end.fract() != 0.0 || end <= start {
        return None;
    }
    let [lo, hi] = quad.uv.map(|uv| f64::from(uv[axis]) * f64::from(source));
    let offset = lo.round();
    // Rounding normalized UVs to f32 can move a crop edge slightly. When
    // both endpoints stay within 1/4 texel of a unit stride, interpolation
    // cannot move a pixel center across the nearest-neighbor boundary.
    if (lo - offset).abs() > 0.25 || (hi - (offset + end - start)).abs() > 0.25 {
        return None;
    }
    let first = start.max(0.0);
    let last = end.min(f64::from(target));
    let from = offset + (first - start);
    let length = last - first;
    if length <= 0.0 || from < 0.0 || from + length > f64::from(source) {
        return None;
    }
    Some(Span {
        source: from as usize,
        target: first as usize,
        count: length as usize,
    })
}

fn spans(quad: &LayerQuad, src: &ReferenceFrame, dst: &ReferenceFrame) -> Option<[Span; 2]> {
    let [[x0, y0], b, [x1, y1], d] = quad.corners;
    if b != [x1, y0] || d != [x0, y1] {
        return None;
    }
    Some([
        span(quad, 0, src.canvas.width.get(), dst.canvas.width.get())?,
        span(quad, 1, src.canvas.height.get(), dst.canvas.height.get())?,
    ])
}

impl ReferenceFrame {
    pub(super) fn draw_frame(
        &mut self,
        id: SceneItemId,
        quad: &LayerQuad,
        blend: Blend,
        sampling: Sampling,
        src: &Self,
    ) -> Result<(), ReferenceError> {
        // Subpixel samples also touch adjacent texels at unit stride.
        if sampling == Sampling::Bilinear8 && !blend.encoded() {
            return self.draw_sampled(id, quad, blend, sampling, src);
        }
        let Some([xs, ys]) = spans(quad, src, self) else {
            return self.draw_sampled(id, quad, blend, sampling, src);
        };
        let mut compositor = Compositor::new(blend);
        for row in 0..ys.count {
            let s = (ys.source + row) * src.canvas.width.get() as usize + xs.source;
            let t = (ys.target + row) * self.canvas.width.get() as usize + xs.target;
            let input = &src.pixels[s..s + xs.count];
            let output = &mut self.pixels[t..t + xs.count];
            for (&pixel, dst) in input.iter().zip(output) {
                compositor.apply(dst, pixel);
            }
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::scene::Canvas;

    fn frame(width: u32, height: u32) -> ReferenceFrame {
        ReferenceFrame {
            canvas: Canvas::new(width, height).unwrap(),
            pixels: (0..width * height)
                .map(|n| [n as u8, (n * 17) as u8, 87, (n * 51) as u8])
                .collect(),
        }
    }

    fn crop(x: f32, y: f32) -> LayerQuad {
        LayerQuad {
            corners: [[x, y], [x + 8., y], [x + 8., y + 5.], [x, y + 5.]],
            uv: [[2. / 13., 1. / 7.], [10. / 13., 6. / 7.]],
        }
    }

    #[test]
    fn clipped_rows_equal_affine_sampling_for_each_blend_and_crop() {
        let src = frame(13, 7);
        for x in [-7., -3., 0., 2., 7.] {
            for y in [-4., -1., 0., 2., 5.] {
                let quad = crop(x, y);
                for blend in [Blend::ENCODED, Blend::LINEAR, Blend::IMAGE] {
                    let mut fast = frame(8, 6);
                    let mut expected = frame(8, 6);
                    assert!(spans(&quad, &src, &fast).is_some());
                    expected
                        .draw_sampled(SceneItemId(0), &quad, blend, Sampling::Point, &src)
                        .unwrap();
                    fast.draw_frame(SceneItemId(0), &quad, blend, Sampling::Bilinear, &src)
                        .unwrap();
                    assert_eq!(fast, expected);
                }
            }
        }
    }

    #[test]
    fn fractional_scaled_rotated_and_reversed_quads_use_affine_sampling() {
        let src = frame(13, 7);
        let mut scaled = crop(0., 0.);
        scaled.uv[1][0] = 1.;
        let mut flipped = crop(0., 0.);
        flipped.corners.swap(0, 1);
        flipped.corners.swap(2, 3);
        let mut rotated = crop(0., 0.);
        rotated.corners.rotate_left(1);
        for quad in [
            crop(0.5, 0.),
            crop(0., -0.25),
            scaled,
            flipped,
            rotated,
            crop(-8., 0.),
        ] {
            assert!(spans(&quad, &src, &src).is_none());
        }
    }
}
