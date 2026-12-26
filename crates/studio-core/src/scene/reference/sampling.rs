//! Pixel centers lie half a texel inside each edge. Restrict all
//! neighboring samples to the cropped rectangle, including mirrored draws.
use super::{
    Blend, Compositor, LayerQuad, ReferenceError, ReferenceFrame, Sampling, SceneItemId, srgb,
};

struct Axis {
    size: f64,
    first: usize,
    last: usize,
}

impl Axis {
    fn new(quad: &LayerQuad, axis: usize, size: u32) -> Self {
        let edge = |v: f32| (f64::from(v) * f64::from(size)).round() as usize;
        let first = edge(quad.uv[0][axis]).min(size as usize - 1);
        let last = edge(quad.uv[1][axis])
            .saturating_sub(1)
            .clamp(first, size as usize - 1);
        Self {
            size: f64::from(size),
            first,
            last,
        }
    }

    fn nearest(&self, uv: f64) -> usize {
        ((uv * self.size) as usize).clamp(self.first, self.last)
    }

    fn cubic(&self, uv: f64) -> [(usize, f32); 4] {
        // Keys cubic convolution with a = -3/4. Clamp each texel
        // individually to extend the edge without sampling outside a crop.
        let center = uv * self.size - 0.5;
        let base = center.floor();
        let t = (center - base) as f32;
        let left = -0.75 * t * (1. - t) * (1. - t);
        let right = -0.75 * (1. - t) * t * t;
        let inner = 1. + t * t * (1.25 * t - 2.25);
        let weights = [left, inner, 1. - left - inner - right, right];
        std::array::from_fn(|i| {
            let pos = (base + i as f64 - 1.) as usize;
            (pos.clamp(self.first, self.last), weights[i])
        })
    }

    fn lanczos(&self, uv: f64) -> [(usize, f32); 6] {
        let center = uv * self.size - 0.5;
        let base = center.floor();
        let t = center - base;
        // For x = t + k, sinc(x) sinc(x / 3) is proportional to
        // (-1)^k sin(pi x / 3) / x². The common factor cancels when
        // normalizing. Exact texel centers use the limit at zero.
        let weights: [f64; 6] = std::array::from_fn(|i| {
            if t == 0. {
                return if i == 2 { 1. } else { 0. };
            }
            let x = t + (2. - i as f64);
            let w = (std::f64::consts::FRAC_PI_3 * x).sin() / (x * x);
            if i % 2 == 0 { w } else { -w }
        });
        let total: f64 = weights.iter().sum();
        std::array::from_fn(|i| {
            let pos = (base + i as f64 - 2.) as usize;
            (
                pos.clamp(self.first, self.last),
                (weights[i] / total) as f32,
            )
        })
    }

    fn area_width(&self, quad: &LayerQuad, axis: usize) -> f64 {
        let [x, y] = quad.corners[0].map(f64::from);
        let [end_x, end_y] = quad.corners[if axis == 0 { 1 } else { 3 }].map(f64::from);
        let length = (end_x - x).hypot(end_y - y);
        let extent = f64::from(quad.uv[1][axis]) - f64::from(quad.uv[0][axis]);
        // Use the length along the layer, including after rotation. Scales
        // below one half have already switched to eight bilinear samples.
        (extent.abs() * self.size / length).min(2.)
    }

    fn area(&self, uv: f64, width: f64) -> [(usize, f32); 3] {
        let center = uv * self.size;
        std::array::from_fn(|i| {
            let index = center.floor() + i as f64 - 1.;
            if index < self.first as f64 || index > self.last as f64 {
                // Anything outside the crop is transparent. Keep its
                // fraction in the denominator even on a partial last row.
                return (self.first, 0.);
            }
            let distance = (center - (index + 0.5)).abs();
            let overlap = ((width + 1.) * 0.5 - distance).clamp(0., width.min(1.));
            (index as usize, (overlap / width) as f32)
        })
    }

    fn taps(&self, uv: f64) -> (usize, usize, f32) {
        let center = (uv * self.size - 0.5).clamp(self.first as f64, self.last as f64);
        let low = center as usize;
        (low, (low + 1).min(self.last), (center - low as f64) as f32)
    }
}

type Taps<const N: usize> = [(usize, f32); N];

impl ReferenceFrame {
    fn draw_grid<const N: usize>(
        &mut self,
        id: SceneItemId,
        quad: &LayerQuad,
        src: &Self,
        blend: Blend,
        horizontal: impl Fn(f64) -> Taps<N>,
        vertical: impl Fn(f64) -> Taps<N>,
    ) -> Result<(), ReferenceError> {
        // For axis-aligned placements, u depends only on the screen column
        // and v only on the row. Use the rasterizer's exact coordinates so
        // clipping, subpixel positions and mirrored edges stay unchanged.
        let [a, b, _, d] = quad.corners;
        let [xs, ys] = super::coverage(quad, self.canvas);
        let cache = a[1] == b[1] && a[0] == d[0] && ys.len() > 1 && xs.len() <= 4096;
        let mut columns = vec![None; if cache { xs.len() } else { 0 }];
        let mut row = None;
        let stride = src.canvas.width.get() as usize;
        // Skip wide sources and narrow slivers where decoding whole rows
        // would do more work than sampling only the visible texels.
        let axis = Axis::new(quad, 0, src.canvas.width.get());
        let crop = axis.first..axis.last + 1;
        let mut lights = (cache && crop.len() <= 4096 && crop.len() <= 2 * xs.len())
            .then(|| srgb::LightRows::<N>::new(src, blend, crop));
        self.rasterize(id, quad, |dst, [u, v], _, column| {
            let xs = match columns.get_mut(column) {
                Some(entry) => *entry.get_or_insert_with(|| horizontal(u)),
                None => horizontal(u),
            };
            let ys = match row {
                Some((last, taps)) if last == v => taps,
                _ => {
                    let taps = vertical(v);
                    row = Some((v, taps));
                    taps
                }
            };
            if let Some(lights) = &mut lights {
                return lights.apply(dst, xs, ys);
            }
            let taps = ys.into_iter().flat_map(|(y, wy)| {
                xs.into_iter()
                    .map(move |(x, wx)| (src.pixels[y * stride + x], wx * wy))
            });
            srgb::filtered_over::<true>(dst, taps, blend);
        })
    }

    pub(super) fn draw_sampled(
        &mut self,
        id: SceneItemId,
        quad: &LayerQuad,
        blend: Blend,
        sampling: Sampling,
        src: &Self,
    ) -> Result<(), ReferenceError> {
        let width = src.canvas.width.get();
        let horizontal = Axis::new(quad, 0, width);
        let vertical = Axis::new(quad, 1, src.canvas.height.get());
        let pixel = |x: usize, y: usize| src.pixels[y * width as usize + x];
        if sampling == Sampling::Point || blend.encoded() {
            return self.draw(id, quad, blend, |[u, v]| {
                pixel(horizontal.nearest(u), vertical.nearest(v))
            });
        }
        let bilinear = |u, v| {
            let (x0, x1, x) = horizontal.taps(u);
            let (y0, y1, y) = vertical.taps(v);
            let colors = [pixel(x0, y0), pixel(x1, y0), pixel(x0, y1), pixel(x1, y1)];
            let weights = [(1. - x) * (1. - y), x * (1. - y), (1. - x) * y, x * y];
            (colors, weights)
        };
        if sampling == Sampling::Area {
            let w = horizontal.area_width(quad, 0);
            let h = vertical.area_width(quad, 1);
            if w == 0. || h == 0. {
                return Err(ReferenceError::Degenerate(id));
            }
            return self.draw_grid(
                id,
                quad,
                src,
                blend,
                |u| horizontal.area(u, w),
                |v| vertical.area(v, h),
            );
        }
        if sampling == Sampling::Bicubic {
            return self.draw_grid(
                id,
                quad,
                src,
                blend,
                |u| horizontal.cubic(u),
                |v| vertical.cubic(v),
            );
        }
        if sampling == Sampling::Lanczos {
            return self.draw_grid(
                id,
                quad,
                src,
                blend,
                |u| horizontal.lanczos(u),
                |v| vertical.lanczos(v),
            );
        }
        if sampling == Sampling::Bilinear8 {
            // Standard D3D 8x sample positions in sixteenths of a pixel,
            // ordered by x. Accumulate all taps before rounding or blending.
            const Y: [i8; 8] = [-1, 5, -5, 3, -3, 7, 1, -7];
            return self.rasterize(id, quad, |dst, [u, v], [du, dv], _| {
                let taps = Y.into_iter().enumerate().flat_map(|(i, y)| {
                    let x = i as f64 * 2. - 7.;
                    let (colors, weights) = bilinear(u + du * x / 16., v + dv * f64::from(y) / 16.);
                    colors.into_iter().zip(weights.map(|w| w * 0.125))
                });
                srgb::filtered_over::<false>(dst, taps, blend);
            });
        }
        let mut compositor = Compositor::new(blend);
        self.rasterize(id, quad, |dst, [u, v], _, _| {
            let (colors, weights) = bilinear(u, v);
            if weights[0] == 1. || colors[1..].iter().all(|c| *c == colors[0]) {
                compositor.apply(dst, colors[0]);
            } else {
                srgb::filtered_over::<false>(dst, colors.into_iter().zip(weights), blend);
            }
        })
    }
}

#[cfg(test)]
mod tests {
    #[test]
    fn grid_reuses_weights_only_for_matching_coordinates() {
        use std::cell::Cell;
        let src = frame(7, (0..35).map(|i| [17, 90, i * 7, i * 5]).collect());
        for (corners, expected) in [
            ([[-1.25, 0.], [6.25, 0.], [6.25, 6.], [-1.25, 6.]], (6, 6)),
            ([[6.25, 6.], [-1.25, 6.], [-1.25, 0.], [6.25, 0.]], (6, 6)),
            ([[6., 0.], [6., 6.], [0., 6.], [0., 0.]], (36, 36)),
        ] {
            let quad = LayerQuad {
                corners,
                uv: [[1. / 7., 0.2], [6. / 7., 1.]],
            };
            let x = Axis::new(&quad, 0, 7);
            let y = Axis::new(&quad, 1, 5);
            for blend in [Blend::LINEAR, Blend::IMAGE] {
                let cols = Cell::new(0);
                let rows = Cell::new(0);
                let mut actual = frame(6, vec![[50, 100, 200, 199]; 36]);
                let mut direct = frame(6, actual.pixels.clone());
                actual
                    .draw_grid(
                        SceneItemId(0),
                        &quad,
                        &src,
                        blend,
                        |u| {
                            cols.set(cols.get() + 1);
                            x.lanczos(u)
                        },
                        |v| {
                            rows.set(rows.get() + 1);
                            y.lanczos(v)
                        },
                    )
                    .unwrap();
                assert_eq!((cols.get(), rows.get()), expected);
                direct
                    .rasterize(SceneItemId(0), &quad, |dst, [u, v], _, _| {
                        let mut taps = Vec::new();
                        for (iy, wy) in y.lanczos(v) {
                            for (ix, wx) in x.lanczos(u) {
                                taps.push((src.pixels[iy * 7 + ix], wx * wy));
                            }
                        }
                        srgb::filtered_over::<true>(dst, taps, blend);
                    })
                    .unwrap();
                assert_eq!(actual, direct);
            }
        }
    }

    #[test]
    fn area_width_follows_the_layer_through_a_quarter_turn() {
        let quad = LayerQuad {
            corners: [[1., 0.], [1., 2.], [0., 2.], [0., 0.]],
            uv: [[0., 0.], [1., 1.]],
        };
        let black = [0, 0, 0, 255];
        let white = [255; 4];
        let src = frame(
            4,
            vec![white, black, white, white, black, white, white, white],
        );
        let mut dst = frame(1, vec![[0; 4]; 2]);
        dst.draw_frame(SceneItemId(0), &quad, Blend::LINEAR, Sampling::Area, &src)
            .unwrap();
        assert_eq!(dst.pixels, [[188, 188, 188, 255], white]);
    }

    #[test]
    fn area_taps_keep_partial_coverage_without_borrowing_crop_margins() {
        let axis = super::Axis {
            size: 8.,
            first: 2,
            last: 5,
        };
        assert_eq!(axis.area(3.5 / 8., 2.), [(2, 0.25), (3, 0.5), (4, 0.25)]);
        assert_eq!(axis.area(3. / 8., 0.5), [(2, 0.5), (3, 0.5), (4, 0.)]);
        let edge = axis.area(5.875 / 8., 1.25);
        assert_eq!(edge.iter().map(|tap| tap.1).sum::<f32>(), 0.6);
        assert!(edge.iter().all(|tap| (2..=5).contains(&tap.0)));
    }

    #[test]
    fn lanczos_matches_windowed_sinc_and_preserves_flat_colors_at_crop_edges() {
        let axis = super::Axis {
            size: 16.,
            first: 3,
            last: 9,
        };
        let sinc = |x: f64| {
            let a = std::f64::consts::PI * x;
            if a == 0. { 1. } else { a.sin() / a }
        };
        for center in [2.5_f64, 3., 5.1, 5.5, 6.999999999, 9.25] {
            let taps = axis.lanczos((center + 0.5) / axis.size);
            let raw: [f64; 6] = std::array::from_fn(|i| {
                let x = center.fract() + 2. - i as f64;
                sinc(x) * sinc(x / 3.)
            });
            let sum: f64 = raw.iter().sum();
            assert!((taps.iter().map(|t| t.1).sum::<f32>() - 1.).abs() < 1e-6);
            for (i, (index, weight)) in taps.into_iter().enumerate() {
                assert_eq!(index, (center.floor() as usize + i - 2).clamp(3, 9));
                assert!((f64::from(weight) - raw[i] / sum).abs() < 1e-6);
            }
        }
    }

    #[test]
    fn cubic_taps_preserve_centers_and_extend_crop_edges() {
        let axis = super::Axis {
            size: 8.,
            first: 2,
            last: 5,
        };
        assert_eq!(axis.cubic(3.5 / 8.), [(2, 0.), (3, 1.), (4, 0.), (5, 0.)]);
        let half = axis.cubic(3. / 8.);
        assert_eq!(
            half,
            [(2, -0.09375), (2, 0.59375), (3, 0.59375), (4, -0.09375)]
        );
        assert_eq!(axis.cubic(6. / 8.).map(|(i, _)| i), [4, 5, 5, 5]);
    }

    use super::*;
    use crate::scene::Canvas;

    fn frame(width: u32, pixels: Vec<[u8; 4]>) -> ReferenceFrame {
        ReferenceFrame {
            canvas: Canvas::new(width, pixels.len() as u32 / width).unwrap(),
            pixels,
        }
    }

    #[test]
    fn point_sample_on_a_rounded_crop_edge_cannot_read_a_discarded_texel() {
        let visible = [20, 200, 30, 255];
        let mut src = frame(6, vec![[255, 0, 0, 255]; 36]);
        src.pixels[35] = visible;
        // In f32 the lower edge times six is just below five. The destination
        // pixel center lies exactly on the cropped origin in both axes.
        for end in [1.5, -0.5] {
            let quad = LayerQuad {
                corners: [[0.5, 0.5], [end, 0.5], [end, end], [0.5, end]],
                uv: [[5. / 6., 5. / 6.], [1., 1.]],
            };
            for mode in [Blend::ENCODED, Blend::LINEAR, Blend::IMAGE] {
                let mut dst = frame(1, vec![[0; 4]]);
                dst.draw_frame(SceneItemId(0), &quad, mode, Sampling::Point, &src)
                    .unwrap();
                assert_eq!(dst.pixels, [visible]);
            }
        }
    }

    #[test]
    fn shrink_combines_four_linear_texels_and_keeps_hidden_rgb_out() {
        let src = frame(
            2,
            vec![
                [255, 0, 0, 255],
                [0, 255, 0, 255],
                [0, 0, 255, 0],
                [255, 0, 255, 0],
            ],
        );
        let quad = LayerQuad {
            corners: [[0., 0.], [1., 0.], [1., 1.], [0., 1.]],
            uv: [[0., 0.], [1., 1.]],
        };
        for mode in [Blend::LINEAR, Blend::IMAGE] {
            let mut result = frame(1, vec![[0; 4]]);
            result
                .draw_frame(SceneItemId(0), &quad, mode, Sampling::Bilinear, &src)
                .unwrap();
            assert_eq!(result.pixels, [[188, 188, 0, 128]]);
            let mut opaque = frame(1, vec![[0, 0, 0, 255]]);
            opaque
                .draw_frame(SceneItemId(0), &quad, mode, Sampling::Bilinear, &src)
                .unwrap();
            assert_eq!(opaque.pixels, [[137, 137, 0, 255]]);
        }
        let mut nearest = frame(1, vec![[0; 4]]);
        nearest
            .draw_frame(
                SceneItemId(0),
                &quad,
                Blend::ENCODED,
                Sampling::Bilinear,
                &src,
            )
            .unwrap();
        assert_eq!(nearest.pixels, [[0; 4]]);
    }

    #[test]
    fn magnification_clamps_to_both_crop_edges_when_flipped() {
        let red = [255, 0, 0, 255];
        let green = [0, 255, 0, 255];
        let blue = [0, 0, 255, 255];
        let src = frame(4, vec![blue, red, green, blue]);
        let quad = LayerQuad {
            corners: [[4., 0.], [0., 0.], [0., 1.], [4., 1.]],
            uv: [[0.25, 0.], [0.75, 1.]],
        };
        let mut result = frame(4, vec![[0; 4]; 4]);
        result
            .draw_frame(
                SceneItemId(0),
                &quad,
                Blend::LINEAR,
                Sampling::Bilinear,
                &src,
            )
            .unwrap();
        assert_eq!(
            result.pixels,
            [green, [137, 225, 0, 255], [225, 137, 0, 255], red]
        );
    }

    #[test]
    fn premultiply_before_filtering_and_round_alpha_only_at_output() {
        let src = frame(2, vec![[255, 0, 0, 128], [0, 255, 0, 0]]);
        let quad = LayerQuad {
            corners: [[0., 0.], [1., 0.], [1., 1.], [0., 1.]],
            uv: [[0., 0.], [1., 1.]],
        };
        for (mode, red) in [(Blend::LINEAR, 255), (Blend::IMAGE, 175)] {
            let mut dst = frame(1, vec![[0; 4]]);
            dst.draw_frame(SceneItemId(0), &quad, mode, Sampling::Bilinear, &src)
                .unwrap();
            assert_eq!(dst.pixels, [[red, 0, 0, 64]]);
        }
    }
}
