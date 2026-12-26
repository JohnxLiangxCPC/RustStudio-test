//! Two eight-pixel groups per vector. Keep 2x2 chroma sums and Rec.709
//! rounding identical to the SSSE3 and portable paths.
use super::ssse3::{mask, vector};
use std::arch::x86_64::*;

// Each half holds eight consecutive samples as i16, in display order.
#[target_feature(enable = "avx2")]
fn pack<const SEPARATE_UV: bool>(words: __m256i) -> [u8; 16] {
    let bytes = _mm_packus_epi16(
        _mm256_castsi256_si128(words),
        _mm256_extracti128_si256::<1>(words),
    );
    // Each half of a planar chroma vector contains four U then four V.
    // Move the middle two groups so the two U groups are contiguous.
    let bytes = if SEPARATE_UV {
        _mm_shuffle_epi32::<0xd8>(bytes)
    } else {
        bytes
    };
    // SAFETY: same size and all bit patterns valid, no alignment assumptions.
    unsafe { std::mem::transmute(bytes) }
}

#[target_feature(enable = "avx2")]
pub(super) fn convert<'a, const PAIR: usize, const R: usize, const PLANAR: bool>(
    width: usize,
    height: usize,
    row: impl Fn(usize) -> &'a [u8],
    out: &mut [u8],
) {
    let (luma, chroma) = out.split_at_mut(width * height);
    let (uv, cr) = chroma.split_at_mut(if PLANAR {
        chroma.len() / 2
    } else {
        chroma.len()
    });
    let masks = |channel| {
        [0, 16 - 2 * PAIR]
            .map(|offset| _mm256_broadcastsi128_si256(vector(mask(PAIR, channel, offset))))
    };
    let rg = masks(R);
    let bg = masks(2 - R);
    let coeff = |a: i16, b: i16| _mm256_set1_epi32((b as i32) << 16 | i32::from(a as u16));
    let mut previous = None;
    for i in 0..height / 2 {
        let rows = [row(2 * i), row(2 * i + 1)];
        if previous.replace(rows) == Some(rows) {
            super::repeat_pair::<PLANAR>(i, width, luma, uv, cr);
            continue;
        }
        let (y0, y1) = luma[2 * i * width..2 * (i + 1) * width].split_at_mut(width);
        for pixels in rows {
            assert_eq!(pixels.len(), width / 2 * PAIR);
        }
        for (x, (top, bottom)) in y0
            .as_chunks_mut::<16>()
            .0
            .iter_mut()
            .zip(y1.as_chunks_mut::<16>().0)
            .enumerate()
        {
            let mut red = [_mm256_setzero_si256(); 2];
            let mut blue = red;
            for (pixels, dest) in rows.into_iter().zip([top, bottom]) {
                // The two loads within each RGB group overlap by eight bytes.
                // Both end within the group, even on the last unpadded row.
                let block = &pixels[x * 8 * PAIR..(x + 1) * 8 * PAIR];
                let (lo, hi) = block.split_at(4 * PAIR);
                let groups = [
                    _mm256_set_m128i(
                        vector(*hi.first_chunk().unwrap()),
                        vector(*lo.first_chunk().unwrap()),
                    ),
                    _mm256_set_m128i(
                        vector(*hi.last_chunk().unwrap()),
                        vector(*lo.last_chunk().unwrap()),
                    ),
                ];
                let mut y = [_mm256_setzero_si256(); 2];
                for j in 0..2 {
                    let r = _mm256_shuffle_epi8(groups[j], rg[j]);
                    let b = _mm256_shuffle_epi8(groups[j], bg[j]);
                    red[j] = _mm256_add_epi16(red[j], r);
                    blue[j] = _mm256_add_epi16(blue[j], b);
                    let sum = _mm256_add_epi32(
                        _mm256_madd_epi16(r, coeff(11966, 20127)),
                        _mm256_madd_epi16(b, coeff(4064, 20127)),
                    );
                    y[j] = _mm256_srli_epi32::<16>(_mm256_add_epi32(
                        sum,
                        _mm256_set1_epi32((16 << 16) + 32768),
                    ));
                }
                *dest = pack::<false>(_mm256_packs_epi32(y[0], y[1]));
            }
            // Each sum is at most 1020. Adding packed pairs cannot carry
            // into green. Horizontal adds stay in the same eight-pixel group.
            let r = _mm256_hadd_epi32(red[0], red[1]);
            let b = _mm256_hadd_epi32(blue[0], blue[1]);
            let quantize = |rc, gc, bc| {
                let sum = _mm256_add_epi32(
                    _mm256_madd_epi16(r, coeff(rc, gc)),
                    _mm256_madd_epi16(b, coeff(bc, 0)),
                );
                _mm256_srli_epi32::<18>(_mm256_add_epi32(
                    sum,
                    _mm256_set1_epi32((128 << 18) + 131072),
                ))
            };
            let u = quantize(-6596, -22188, 28784);
            let v = quantize(28784, -26145, -2639);
            let offset = i * width + x * 16;
            if PLANAR {
                let ordered = pack::<true>(_mm256_packs_epi32(u, v));
                let start = offset / 2;
                uv[start..start + 8].copy_from_slice(&ordered[..8]);
                cr[start..start + 8].copy_from_slice(&ordered[8..]);
            } else {
                let packed =
                    _mm256_packs_epi32(_mm256_unpacklo_epi32(u, v), _mm256_unpackhi_epi32(u, v));
                uv[offset..offset + 16].copy_from_slice(&pack::<false>(packed));
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::super::{avx2, scalar, ssse3};

    fn supported() -> bool {
        is_x86_feature_detected!("avx2") && is_x86_feature_detected!("ssse3")
    }

    #[test]
    fn lanes_match_both_fallbacks_on_unaligned_rows() {
        if !supported() {
            return;
        }
        fn compare<const PAIR: usize, const R: usize, const PLANAR: bool>() {
            let (w, h) = (16 * 67, 18);
            let pitch = w / 2 * PAIR + 5;
            let mut state = 0x1cdeffu32;
            let data: Vec<_> = (0..pitch * h)
                .map(|_| {
                    state = state.wrapping_mul(1664525).wrapping_add(1013904223);
                    (state >> 24) as u8
                })
                .collect();
            let row = |y: usize| &data[y * pitch + 5..(y + 1) * pitch];
            let mut reference = vec![0; w * h * 3 / 2];
            let mut narrow = vec![1; reference.len()];
            let mut wide = vec![2; reference.len()];
            scalar::<PAIR, R, PLANAR>(w, h, row, &mut reference);
            // SAFETY: both target features were checked at test entry.
            unsafe {
                ssse3::convert::<PAIR, R, PLANAR>(w, h, row, &mut narrow);
                avx2::convert::<PAIR, R, PLANAR>(w, h, row, &mut wide);
            }
            assert!(narrow == reference);
            assert!(wide == reference);
        }
        compare::<6, 0, false>();
        compare::<6, 0, true>();
        compare::<8, 0, false>();
        compare::<8, 0, true>();
        compare::<8, 2, false>();
        compare::<8, 2, true>();
    }

    #[cfg(not(debug_assertions))]
    #[test]
    #[ignore = "isolated x86 conversion timing, run with --release --nocapture"]
    fn compare_x86_420() {
        if !supported() {
            return;
        }
        fn measure<const PAIR: usize, const R: usize, const PLANAR: bool>(
            name: &str,
            w: usize,
            h: usize,
        ) {
            use std::{hint::black_box, time::Instant};
            let pitch = w * PAIR / 2;
            let data: Vec<_> = (0..h * pitch)
                .map(|i| (i ^ (i >> 5) ^ (i >> 17)) as u8)
                .collect();
            let row = |y: usize| &data[y * pitch..(y + 1) * pitch];
            let mut out = [vec![0; w * h * 3 / 2], vec![1; w * h * 3 / 2]];
            let mut times = [Vec::new(), Vec::new()];
            for round in 0..36 {
                for i in [round % 2, 1 - round % 2] {
                    let start = Instant::now();
                    // SAFETY: both target features were checked at test entry.
                    unsafe {
                        if i == 0 {
                            ssse3::convert::<PAIR, R, PLANAR>(w, h, row, &mut out[i]);
                        } else {
                            avx2::convert::<PAIR, R, PLANAR>(w, h, row, &mut out[i]);
                        }
                    }
                    black_box(&out[i]);
                    if round >= 4 {
                        times[i].push(start.elapsed());
                    }
                }
                assert!(out[0] == out[1]);
            }
            let [narrow, wide] = times.map(|mut t| {
                t.sort_unstable();
                ((t[15] + t[16]) / 2, t[30])
            });
            let layout = if PLANAR { "I420" } else { "NV12" };
            eprintln!("{name} {h}p {layout} median/p95: SSSE3 {narrow:?}, AVX2 {wide:?}");
        }
        for (w, h) in [(1280, 720), (1920, 1080)] {
            measure::<6, 0, true>("RGB", w, h);
            measure::<6, 0, false>("RGB", w, h);
            measure::<8, 0, true>("RGBA", w, h);
            measure::<8, 0, false>("RGBA", w, h);
            measure::<8, 2, true>("BGRA", w, h);
            measure::<8, 2, false>("BGRA", w, h);
        }
    }
}
