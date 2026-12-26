//! Eight adjacent pixels per row, using the same Rec.709 integer arithmetic
//! as the scalar path. In particular, chroma rounds only after summing 2x2.
use std::arch::x86_64::*;

// Each pixel becomes two i16 lanes, [component, green]. Shuffle indices
// with their high bit set zero the upper byte of each lane.
pub(super) const fn mask(pair: usize, component: usize, offset: usize) -> [u8; 16] {
    let mut bytes = [0x80; 16];
    let mut i = 0;
    while i < 4 {
        let base = offset + i * (pair / 2);
        bytes[4 * i] = (base + component) as u8;
        bytes[4 * i + 2] = (base + 1) as u8;
        i += 1;
    }
    bytes
}

pub(super) fn vector(bytes: [u8; 16]) -> __m128i {
    // SAFETY: equal size, all bit patterns valid. No pointer alignment required.
    unsafe { std::mem::transmute(bytes) }
}

fn low_bytes(value: __m128i) -> [u8; 8] {
    // SAFETY: equal size, all bit patterns valid.
    unsafe { std::mem::transmute::<__m128i, [[u8; 8]; 2]>(value)[0] }
}

#[target_feature(enable = "ssse3")]
pub(super) fn convert<'a, const PAIR: usize, const R: usize, const PLANAR: bool>(
    width: usize,
    height: usize,
    row: impl Fn(usize) -> &'a [u8],
    out: &mut [u8],
) {
    let (luma, chroma) = out.split_at_mut(width * height);
    // The last 16 bytes of eight RGB pixels start four bytes before pixel 4.
    // Use overlapping loads so even the final block stays inside the row.
    let offset = 16 - 2 * PAIR;
    let rg = [0, offset].map(|start| vector(mask(PAIR, R, start)));
    let bg = [0, offset].map(|start| vector(mask(PAIR, 2 - R, start)));
    let coeff = |a: i16, b: i16| _mm_set1_epi32((b as i32) << 16 | i32::from(a as u16));
    let split = if PLANAR {
        chroma.len() / 2
    } else {
        chroma.len()
    };
    let (uv, cr) = chroma.split_at_mut(split);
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
            .as_chunks_mut::<8>()
            .0
            .iter_mut()
            .zip(y1.as_chunks_mut::<8>().0)
            .enumerate()
        {
            let mut red = [_mm_setzero_si128(); 2];
            let mut blue = red;
            for (pixels, dest) in rows.into_iter().zip([top, bottom]) {
                let bytes = &pixels[x * 4 * PAIR..(x + 1) * 4 * PAIR];
                let groups = [
                    vector(*bytes.first_chunk().unwrap()),
                    vector(*bytes.last_chunk().unwrap()),
                ];
                let mut y = [_mm_setzero_si128(); 2];
                for j in 0..2 {
                    let r = _mm_shuffle_epi8(groups[j], rg[j]);
                    let b = _mm_shuffle_epi8(groups[j], bg[j]);
                    red[j] = _mm_add_epi16(red[j], r);
                    blue[j] = _mm_add_epi16(blue[j], b);
                    // Split 40254 evenly between the two signed multiply-adds.
                    let sum = _mm_add_epi32(
                        _mm_madd_epi16(r, coeff(11966, 20127)),
                        _mm_madd_epi16(b, coeff(4064, 20127)),
                    );
                    y[j] = _mm_srli_epi32::<16>(_mm_add_epi32(
                        sum,
                        _mm_set1_epi32((16 << 16) + 32768),
                    ));
                }
                let luma = _mm_packs_epi32(y[0], y[1]);
                *dest = low_bytes(_mm_packus_epi16(luma, luma));
            }
            // Pairwise sums are at most 1020 per channel, so adding packed
            // i32s cannot carry from the low component to the green channel.
            let r = _mm_hadd_epi32(red[0], red[1]);
            let b = _mm_hadd_epi32(blue[0], blue[1]);
            let quantize = |rc, gc, bc| {
                let sum = _mm_add_epi32(
                    _mm_madd_epi16(r, coeff(rc, gc)),
                    _mm_madd_epi16(b, coeff(bc, 0)),
                );
                _mm_srli_epi32::<18>(_mm_add_epi32(sum, _mm_set1_epi32((128 << 18) + 131072)))
            };
            let u = quantize(-6596, -22188, 28784);
            let v = quantize(28784, -26145, -2639);
            let offset = i * width + x * 8;
            if PLANAR {
                // Pack four U followed by four V samples directly into their planes.
                let packed = _mm_packs_epi32(u, v);
                let bytes = low_bytes(_mm_packus_epi16(packed, packed));
                let start = offset / 2;
                uv[start..start + 4].copy_from_slice(&bytes[..4]);
                cr[start..start + 4].copy_from_slice(&bytes[4..]);
            } else {
                let packed = _mm_packs_epi32(_mm_unpacklo_epi32(u, v), _mm_unpackhi_epi32(u, v));
                uv[offset..offset + 8]
                    .copy_from_slice(&low_bytes(_mm_packus_epi16(packed, packed)));
            }
        }
    }
}
