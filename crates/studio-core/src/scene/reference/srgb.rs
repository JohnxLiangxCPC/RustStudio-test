//! Linear-light source-over for straight RGBA8 input and output. Lookup
//! thresholds implement nearest 8-bit sRGB rounding without per-pixel powf.
use super::{Blend, BlendMode};
use std::sync::LazyLock;

fn decode(x: f32) -> f32 {
    if x <= 0.04045 {
        x / 12.92
    } else {
        ((x + 0.055) / 1.055).powf(2.4)
    }
}

// The narrowest interval between adjacent 8-bit rounding boundaries is
// 1/(255*12.92), wider than 1/4096. Each bin therefore needs at most
// one comparison with the next exact boundary.
const BINS: usize = 4096;

struct Tables {
    linear: [f32; 256],
    boundaries: [f32; 256],
    lower: [u8; BINS],
}

impl Tables {
    fn new() -> Self {
        let linear = std::array::from_fn(|i| decode(i as f32 / 255.0));
        let mut boundaries = std::array::from_fn(|i| decode((i as f32 + 0.5) / 255.0));
        boundaries[255] = f32::INFINITY;
        let mut code = 0;
        let lower = std::array::from_fn(|i| {
            let start = i as f32 / BINS as f32;
            while boundaries[code] <= start {
                code += 1;
            }
            code as u8
        });
        Self {
            linear,
            boundaries,
            lower,
        }
    }

    fn encode(&self, value: f32) -> u8 {
        let index = ((value * BINS as f32) as usize).min(BINS - 1);
        let base = self.lower[index];
        base + u8::from(value >= self.boundaries[base as usize])
    }
}

static TABLES: LazyLock<Tables> = LazyLock::new(Tables::new);

pub(super) fn over(dst: &mut [u8; 4], src: [u8; 4], linear_alpha: bool) {
    let a = u32::from(src[3]);
    if a == 0 {
        return;
    }
    if a == 255 || (linear_alpha && dst[3] == 0) {
        *dst = src;
        return;
    }
    let background = u32::from(dst[3]) * (255 - a);
    let alpha = a * 255 + background;
    let tables = &*TABLES;
    let table = &tables.linear;
    for channel in 0..3 {
        // All weights have a common denominator of 255². Some image
        // sources premultiply their sRGB bytes before texture decoding.
        let foreground = if linear_alpha {
            table[src[channel] as usize] * (a * 255) as f32
        } else {
            let byte = (u32::from(src[channel]) * a + 127) / 255;
            table[byte as usize] * (255 * 255) as f32
        };
        let behind = table[dst[channel] as usize] * background as f32;
        dst[channel] = tables.encode((foreground + behind) / alpha as f32);
    }
    dst[3] = ((alpha + 127) / 255) as u8;
}

impl Tables {
    fn premultiply<const QUANTIZE: bool>(&self, pixel: [u8; 4], linear_alpha: bool) -> [f32; 4] {
        let a = f32::from(pixel[3]) / 255.;
        let mut light = [0., 0., 0., a];
        for c in 0..3 {
            light[c] = if linear_alpha {
                let value = self.linear[pixel[c] as usize] * a;
                // Match the 8-bit premultiplied sRGB texture read by the
                // resampling kernel. Opaque texels already lie on that grid.
                if QUANTIZE && pixel[3] != 255 {
                    self.linear[self.encode(value) as usize]
                } else {
                    value
                }
            } else {
                let byte = (u32::from(pixel[c]) * u32::from(pixel[3]) + 127) / 255;
                self.linear[byte as usize]
            };
        }
        light
    }
}

/// Non-normal operators use premultiplied color and the same operation
/// on alpha. Keep the encoded reference independent of the sRGB decoder.
pub(super) fn blend_pixel(dst: &mut [u8; 4], src: [u8; 4], blend: Blend) {
    let tables = &*TABLES;
    let light = if blend.encoded() {
        let a = f32::from(src[3]) / 255.;
        let [r, g, b, _] = src.map(|v| f32::from(v) / 255. * a);
        [r, g, b, a]
    } else {
        tables.premultiply::<false>(src, blend.linear_alpha())
    };
    composite(tables, dst, light, blend);
}

/// Combine filtered premultiplied colors and alpha before converting back
/// to straight RGBA8. Interpolating straight RGB would leak hidden colors.
pub(super) fn filtered_over<const QUANTIZE: bool>(
    dst: &mut [u8; 4],
    taps: impl IntoIterator<Item = ([u8; 4], f32)>,
    blend: Blend,
) {
    let tables = &*TABLES;
    let mut sum = [0.; 4];
    for (pixel, weight) in taps {
        if pixel[3] != 0 && weight != 0. {
            let light = tables.premultiply::<QUANTIZE>(pixel, blend.linear_alpha());
            for c in 0..4 {
                sum[c] += weight * light[c];
            }
        }
    }
    composite(tables, dst, sum, blend);
}

/// Limit the working set to one vertical filter footprint. A row is
/// decoded only when requested, and eviction never affects the tap order.
pub(super) struct LightRows<'a, const N: usize> {
    src: &'a super::ReferenceFrame,
    blend: Blend,
    crop: std::ops::Range<usize>,
    rows: [(Option<usize>, Vec<[f32; 4]>); N],
}

impl<'a, const N: usize> LightRows<'a, N> {
    pub(super) fn new(
        src: &'a super::ReferenceFrame,
        blend: Blend,
        crop: std::ops::Range<usize>,
    ) -> Self {
        Self {
            src,
            blend,
            crop,
            rows: std::array::from_fn(|_| (None, Vec::new())),
        }
    }

    pub(super) fn apply(
        &mut self,
        dst: &mut [u8; 4],
        xs: [(usize, f32); N],
        ys: [(usize, f32); N],
    ) {
        let tables = &*TABLES;
        let width = self.src.canvas.width.get() as usize;
        let mut sum = [0.; 4];
        for (y, wy) in ys {
            if wy == 0. {
                continue;
            }
            let (loaded, row) = &mut self.rows[y % N];
            if *loaded != Some(y) {
                let start = width * y;
                row.clear();
                row.extend(
                    self.src.pixels[start + self.crop.start..start + self.crop.end]
                        .iter()
                        .map(|&p| tables.premultiply::<true>(p, self.blend.linear_alpha())),
                );
                *loaded = Some(y);
            }
            for (x, wx) in xs {
                let weight = wx * wy;
                let light = row[x - self.crop.start];
                for c in 0..4 {
                    sum[c] += weight * light[c];
                }
            }
        }
        composite(tables, dst, sum, self.blend);
    }
}

fn composite(tables: &Tables, dst: &mut [u8; 4], rgb: [f32; 4], blend: Blend) {
    let coverage = rgb[3];
    // Negative filter lobes can push filtered channels above white or
    // below zero. Bound the filtered source before adding the background.
    if blend.opacity == 0 || (coverage <= 0. && blend.mode != BlendMode::Darken) {
        return;
    }
    let coverage = coverage.clamp(0., 1.);
    if blend.mode != BlendMode::Normal || blend.opacity != 255 {
        let operator = |src: f32, back: f32| match blend.mode {
            BlendMode::Additive => (src + back).min(1.),
            BlendMode::Screen => src + back * (1. - src),
            // The uncovered fraction of the backdrop passes through.
            // Substituting source alpha for src preserves backdrop alpha.
            BlendMode::Multiply => back * (1. - coverage + src),
            BlendMode::Lighten => src.max(back),
            BlendMode::Darken => src.min(back),
            BlendMode::Normal => src + back * (1. - coverage),
        };
        // Interpolate the complete operator in premultiplied space. Scaling
        // texture alpha before filtering would alter the source color and
        // would give minimum/maximum blends the wrong zero-opacity endpoint.
        let combine = |src: f32, back: f32| {
            let full = operator(src, back);
            if blend.opacity == 255 {
                full
            } else {
                back + (full - back) * (f32::from(blend.opacity) / 255.)
            }
        };
        let back_alpha = f32::from(dst[3]) / 255.;
        let alpha = combine(coverage, back_alpha);
        if alpha == 0. {
            *dst = [0; 4];
            return;
        }
        for c in 0..3 {
            let back = if blend.encoded() {
                f32::from(dst[c]) / 255.
            } else {
                tables.linear[dst[c] as usize]
            };
            let src = if coverage == 0. {
                0.
            } else {
                rgb[c].clamp(0., 1.)
            };
            let channel = combine(src, back * back_alpha) / alpha;
            dst[c] = if blend.encoded() {
                (channel * 255.).round() as u8
            } else {
                tables.encode(channel)
            };
        }
        dst[3] = (alpha * 255.).round() as u8;
        if dst[3] == 0 {
            *dst = [0; 4];
        }
        return;
    }
    let behind = (1. - coverage) * f32::from(dst[3]) / 255.;
    let alpha = coverage + behind;
    for c in 0..3 {
        dst[c] =
            tables.encode((rgb[c].clamp(0., 1.) + tables.linear[dst[c] as usize] * behind) / alpha);
    }
    dst[3] = (alpha * 255.).round() as u8;
    if dst[3] == 0 {
        *dst = [0; 4];
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cropped_light_rows_survive_eviction_in_both_alpha_modes() {
        let src = super::super::ReferenceFrame {
            canvas: crate::scene::Canvas::new(6, 9).unwrap(),
            pixels: (0_u8..54)
                .map(|i| [i * 4, 190, 70, i.wrapping_mul(51)])
                .collect(),
        };
        for blend in [Blend::LINEAR, Blend::IMAGE] {
            let mut cache = LightRows::<3>::new(&src, blend, 2..5);
            let xs = [(2, -0.05), (3, 0.75), (4, 0.30)];
            for y in [0, 1, 2, 6, 2, 1, 0] {
                let ys = [(y, 0.25), (y + 1, 0.5), (y + 2, 0.25)];
                let mut actual = [180, 90, 137, 128];
                let mut expected = actual;
                cache.apply(&mut actual, xs, ys);
                let mut taps = Vec::new();
                for (iy, wy) in ys {
                    for (ix, wx) in xs {
                        taps.push((src.pixels[iy * 6 + ix], wx * wy));
                    }
                }
                filtered_over::<true>(&mut expected, taps, blend);
                assert_eq!(actual, expected);
                assert!(cache.rows.iter().all(|(_, row)| row.len() == 3));
            }
        }
    }

    #[test]
    fn cubic_weights_read_premultiplied_srgb_bytes_before_filtering() {
        let sample = [190, 70, 180, 192];
        let mut out = [0, 0, 0, 255];
        filtered_over::<true>(
            &mut out,
            [(sample, 0.5), ([255, 255, 255, 0], 0.5)],
            Blend::LINEAR,
        );
        for c in 0..3 {
            let byte = TABLES.encode(TABLES.linear[sample[c] as usize] * (192. / 255.));
            assert_eq!(out[c], TABLES.encode(TABLES.linear[byte as usize] * 0.5));
        }
        assert_eq!(out[3], 255);
    }

    #[test]
    fn srgb_round_trip_and_saturated_endpoints() {
        for (i, &light) in TABLES.linear.iter().enumerate() {
            assert_eq!(TABLES.encode(light), i as u8);
        }
        assert_eq!(TABLES.encode(-0.01), 0);
        assert_eq!(TABLES.encode(1.01), 255);
    }

    #[test]
    fn coarse_lookup_preserves_all_exact_rounding_boundaries() {
        let tables = &*TABLES;
        let boundaries = &tables.boundaries[..255];
        let check = |v| {
            let expected = boundaries.partition_point(|&threshold| threshold <= v) as u8;
            assert_eq!(tables.encode(v), expected, "at {v}");
        };
        for pair in boundaries.windows(2) {
            assert!(pair[1] - pair[0] > 1.0 / BINS as f32);
        }
        for &edge in boundaries {
            check(edge.next_down());
            check(edge);
            check(edge.next_up());
        }
        for i in 0..=BINS {
            let start = i as f32 / BINS as f32;
            check(start.next_down());
            check(start);
        }
    }

    #[test]
    fn straight_output_keeps_alpha_independent_of_color_transfer() {
        let mut dst = [0, 0, 255, 128];
        over(&mut dst, [255, 0, 0, 128], true);
        assert_eq!(dst, [213, 0, 156, 192]);
        for mode in [false, true] {
            let mut pixel = dst;
            over(&mut pixel, [120, 100, 90, 0], mode);
            assert_eq!(pixel, dst);
            over(&mut pixel, [0, 11, 222, 255], mode);
            assert_eq!(pixel, [0, 11, 222, 255]);
        }
    }
}
