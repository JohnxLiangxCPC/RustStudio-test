//! CPU compatibility path. Nearest-neighbor scale with even, centered bars.
//! The caller supplies only the visible packed RGB pixels, excluding row padding.

use studio_media::codec::{RecordingMode, RecordingProfile};

#[cfg(target_arch = "x86_64")]
mod avx2;
#[cfg(target_arch = "x86_64")]
mod ssse3;

#[derive(Clone, Copy)]
pub struct Packed {
    pub bytes: usize,
    red: usize,
}

impl Packed {
    pub const BGRA: Self = Self { bytes: 4, red: 2 };
}

#[cfg(any(test, all(target_os = "linux", feature = "linux-pipewire")))]
impl Packed {
    pub const RGBA: Self = Self { bytes: 4, red: 0 };
    pub const RGB: Self = Self { bytes: 3, red: 0 };
}

pub fn convert<'a>(
    profile: impl Into<RecordingMode>,
    format: Packed,
    width: usize,
    height: usize,
    row: impl Fn(usize) -> &'a [u8],
    out: &mut [u8],
) {
    convert_420::<false>(profile.into(), format, width, height, row, out);
}

/// Write Y then interleaved UV (NV12) or separate U and V planes (I420).
/// Choose the layout once, outside the row and block loops.
pub(crate) fn convert_420<'a, const PLANAR: bool>(
    profile: RecordingMode,
    format: Packed,
    width: usize,
    height: usize,
    row: impl Fn(usize) -> &'a [u8],
    out: &mut [u8],
) {
    assert!(width > 0 && height > 0);
    assert_eq!(out.len(), profile.nv12_bytes());
    if (width, height) == (profile.width(), profile.height()) {
        // Each pair of packed pixels contributes to exactly one chroma sample.
        match (format.bytes, format.red) {
            (3, 0) => direct::<6, 0, PLANAR>(width, height, row, out),
            (4, 0) => direct::<8, 0, PLANAR>(width, height, row, out),
            (4, 2) => direct::<8, 2, PLANAR>(width, height, row, out),
            _ => unreachable!("unsupported packed RGB layout"),
        }
    } else {
        match (format.bytes, format.red) {
            (3, 0) => resize::<3, 6, 0, PLANAR>(profile, width, height, row, out),
            (4, 0) => resize::<4, 8, 0, PLANAR>(profile, width, height, row, out),
            (4, 2) => resize::<4, 8, 2, PLANAR>(profile, width, height, row, out),
            _ => unreachable!("unsupported packed RGB layout"),
        }
    }
}

// Rec.709 limited range with fixed-point coefficients scaled by 65536.
fn y_value(r: i32, g: i32, b: i32) -> u8 {
    let value = 11966 * r + 40254 * g + 4064 * b;
    (16 + ((value + 32768) >> 16)) as u8
}

fn uv_pair(red: i32, green: i32, blue: i32) -> [u8; 2] {
    let u = -6596 * red - 22188 * green + 28784 * blue;
    let v = 28784 * red - 26145 * green - 2639 * blue;
    let quantize = |c: i32| (128 + ((c + 131072) >> 18)) as u8;
    [quantize(u), quantize(v)]
}

// For a 1:1 conversion, read two contiguous pixels per row without
// building a column map or indexing back into the complete frame.
fn direct<'a, const PAIR: usize, const R: usize, const PLANAR: bool>(
    width: usize,
    height: usize,
    row: impl Fn(usize) -> &'a [u8],
    out: &mut [u8],
) {
    #[cfg(target_arch = "x86_64")]
    if width.is_multiple_of(16) && is_x86_feature_detected!("avx2") {
        // SAFETY: the current CPU and OS support AVX2. Loads use checked slices.
        return unsafe { avx2::convert::<PAIR, R, PLANAR>(width, height, row, out) };
    }
    #[cfg(target_arch = "x86_64")]
    if width.is_multiple_of(8) && is_x86_feature_detected!("ssse3") {
        // SAFETY: SSSE3 is available. Both paths check slice lengths before use.
        return unsafe { ssse3::convert::<PAIR, R, PLANAR>(width, height, row, out) };
    }
    scalar::<PAIR, R, PLANAR>(width, height, row, out);
}

// Only identical packed row pairs produce reusable 2x2 chroma. Compare
// within this frame so a new capture never depends on old pool contents.
fn repeat_pair<const PLANAR: bool>(
    index: usize,
    width: usize,
    y: &mut [u8],
    u_or_uv: &mut [u8],
    v: &mut [u8],
) {
    let copy = |plane: &mut [u8], stride| {
        let start = index * stride;
        plane.copy_within(start - stride..start, start);
    };
    copy(y, 2 * width);
    if PLANAR {
        copy(u_or_uv, width / 2);
        copy(v, width / 2);
    } else {
        copy(u_or_uv, width);
    }
}

fn scalar<'a, const PAIR: usize, const R: usize, const PLANAR: bool>(
    width: usize,
    height: usize,
    row: impl Fn(usize) -> &'a [u8],
    out: &mut [u8],
) {
    let (luma, chroma) = out.split_at_mut(width * height);
    let split = if PLANAR {
        chroma.len() / 2
    } else {
        chroma.len()
    };
    let (uv, v) = chroma.split_at_mut(split);
    let mut previous = None;
    for i in 0..height / 2 {
        let rows = [row(2 * i), row(2 * i + 1)];
        if previous.replace(rows) == Some(rows) {
            repeat_pair::<PLANAR>(i, width, luma, uv, v);
            continue;
        }
        let (y0, y1) = luma[2 * i * width..2 * (i + 1) * width].split_at_mut(width);
        let top = rows[0].as_chunks::<PAIR>().0;
        let bottom = rows[1].as_chunks::<PAIR>().0;
        let y0 = y0.as_chunks_mut::<2>().0;
        let y1 = y1.as_chunks_mut::<2>().0;
        let pairs = width / 2;
        assert_eq!(top.len(), pairs);
        assert_eq!(bottom.len(), pairs);
        for x in 0..pairs {
            let (mut red, mut green, mut blue) = (0, 0, 0);
            let mut sample = |pixels: &[u8; PAIR], offset: usize| {
                let r = i32::from(pixels[offset + R]);
                let g = i32::from(pixels[offset + 1]);
                let b = i32::from(pixels[offset + 2 - R]);
                red += r;
                green += g;
                blue += b;
                y_value(r, g, b)
            };
            y0[x] = [sample(&top[x], 0), sample(&top[x], PAIR / 2)];
            y1[x] = [sample(&bottom[x], 0), sample(&bottom[x], PAIR / 2)];
            let offset = i * pairs + x;
            let color = uv_pair(red, green, blue);
            if PLANAR {
                [uv[offset], v[offset]] = color;
            } else {
                uv[2 * offset..2 * offset + 2].copy_from_slice(&color);
            }
        }
    }
}

// For exact small ratios the nearest-neighbor pattern repeats in each
// group. Use contiguous loads instead of gathering every pixel separately.
fn resample_row<const BYTES: usize>(
    input: &[[u8; BYTES]],
    output: &mut [[u8; BYTES]],
    columns: &[usize],
) {
    fn groups<const FROM: usize, const TO: usize, const BYTES: usize>(
        input: &[[u8; BYTES]],
        output: &mut [[u8; BYTES]],
    ) {
        let source = input.as_chunks::<FROM>().0;
        let dest = output.as_chunks_mut::<TO>().0;
        for (src, dst) in source.iter().zip(dest) {
            *dst = std::array::from_fn(|x| src[(2 * x + 1) * FROM / (2 * TO)]);
        }
    }
    let (from, to) = (input.len(), output.len());
    if from == to {
        output.copy_from_slice(input);
    } else if from * 2 == to {
        groups::<1, 2, BYTES>(input, output);
    } else if from * 3 == to {
        groups::<1, 3, BYTES>(input, output);
    } else if from * 3 == to * 2 {
        groups::<2, 3, BYTES>(input, output);
    } else if from * 2 == to * 3 {
        groups::<3, 2, BYTES>(input, output);
    } else if from * 3 == to * 4 {
        groups::<4, 3, BYTES>(input, output);
    } else {
        for (pixel, &x) in output.iter_mut().zip(columns) {
            *pixel = input[x];
        }
    }
}

// Write black only outside the visible picture. Every visible sample
// will be overwritten, even when reusing the previous pair of rows.
fn clear_ends(plane: &mut [u8], stride: usize, y0: usize, height: usize, black: u8) {
    plane[..y0 * stride].fill(black);
    plane[(y0 + height) * stride..].fill(black);
}

fn copy_row(dst: &mut [u8], x0: usize, src: &[u8], black: u8) {
    if dst.len() == src.len() {
        dst.copy_from_slice(src);
        return;
    }
    let (left, row) = dst.split_at_mut(x0);
    let (picture, right) = row.split_at_mut(src.len());
    left.fill(black);
    picture.copy_from_slice(src);
    right.fill(black);
}

// Resample two packed rows at a time, then reuse the contiguous conversion.
// A source row can span several output rows. Keep only the most recent one
// and a second slot so that the two rows in a chroma block can differ.
fn resize<'a, const BYTES: usize, const PAIR: usize, const R: usize, const PLANAR: bool>(
    profile: RecordingMode,
    width: usize,
    height: usize,
    row: impl Fn(usize) -> &'a [u8],
    out: &mut [u8],
) {
    const MAX: usize = RecordingProfile::FullHd30.width();
    const { assert!(PAIR == BYTES * 2) };
    let (stride, lines) = (profile.width(), profile.height());
    let (luma, chroma) = out.split_at_mut(stride * lines);
    let w = (lines * width / height).clamp(2, stride) & !1;
    let h = (stride * height / width).clamp(2, lines) & !1;
    let x0 = ((stride - w) / 2) & !1;
    let y0 = ((lines - h) / 2) & !1;
    let (uv, v) = chroma.split_at_mut(if PLANAR {
        chroma.len() / 2
    } else {
        chroma.len()
    });
    if h != lines {
        clear_ends(luma, stride, y0, h, 16);
        if PLANAR {
            clear_ends(uv, stride / 2, y0 / 2, h / 2, 128);
            clear_ends(v, stride / 2, y0 / 2, h / 2, 128);
        } else {
            clear_ends(uv, stride, y0 / 2, h / 2, 128);
        }
    }

    let mut columns = [0; MAX];
    for (x, column) in columns[..w].iter_mut().enumerate() {
        *column = (2 * x + 1) * width / (2 * w);
    }
    // Round only the private scratch rows. The visible width is even, so no
    // chroma sample can mix a padded pixel with a visible one.
    let padded = w.next_multiple_of(8);
    let mut rows = [[[0u8; BYTES]; MAX]; 2];
    let mut converted = [0; 3 * MAX];
    let mut last = None;
    let mut previous = None;
    let mut expanded = None;
    let mut active = 0;
    for y in (0..h).step_by(2) {
        let sources = [y, y + 1].map(|dy| (2 * dy + 1) * height / (2 * h));
        let pair = sources.map(|source| {
            if let Some((index, pixels)) = last
                && source == index
            {
                return pixels;
            }
            let pixels = row(source);
            last = Some((source, pixels));
            pixels
        });
        // Both visible rows must match in order. Keep the previous Y and
        // chroma in scratch only for this frame, including when zooming.
        if previous.replace(pair) != Some(pair) {
            let indices = [0, 1].map(|i| {
                if expanded != Some(sources[i]) {
                    let input = &pair[i].as_chunks::<BYTES>().0[..width];
                    active ^= 1;
                    resample_row(input, &mut rows[active][..w], &columns[..w]);
                    expanded = Some(sources[i]);
                }
                active
            });
            direct::<PAIR, R, PLANAR>(
                padded,
                2,
                |i| rows[indices[i]][..padded].as_flattened(),
                &mut converted[..3 * padded],
            );
        }
        let top = (y0 + y) * stride;
        let (a, b) = luma[top..top + 2 * stride].split_at_mut(stride);
        copy_row(a, x0, &converted[..w], 16);
        copy_row(b, x0, &converted[padded..padded + w], 16);
        let colors = &converted[2 * padded..3 * padded];
        if PLANAR {
            // Scratch chroma is padded. Only copy the visible half-width.
            let (cb, cr) = colors.split_at(padded / 2);
            let range = top / 4..top / 4 + stride / 2;
            copy_row(&mut uv[range.clone()], x0 / 2, &cb[..w / 2], 128);
            copy_row(&mut v[range], x0 / 2, &cr[..w / 2], 128);
        } else {
            copy_row(&mut uv[top / 2..top / 2 + stride], x0, &colors[..w], 128);
        }
    }
}

// Independent pixel-by-pixel reference for native and resampled paths.
#[cfg(test)]
fn scaled<'a>(
    profile: RecordingProfile,
    format: Packed,
    width: usize,
    height: usize,
    row: impl Fn(usize) -> &'a [u8],
    out: &mut [u8],
) {
    let (dst_width, dst_height) = (profile.width(), profile.height());
    let (luma, chroma) = out.split_at_mut(dst_width * dst_height);
    let w = (dst_height * width / height).clamp(2, dst_width) & !1;
    let h = (dst_width * height / width).clamp(2, dst_height) & !1;
    let x0 = ((dst_width - w) / 2) & !1;
    let y0 = ((dst_height - h) / 2) & !1;
    if w != dst_width || h != dst_height {
        luma.fill(16);
        chroma.fill(128);
    }
    let mut columns = [0; RecordingProfile::FullHd30.width()];
    for (x, offset) in columns[..w].iter_mut().enumerate() {
        *offset = format.bytes * ((2 * x + 1) * width / (2 * w));
    }
    for y in (0..h).step_by(2) {
        let rows = [y, y + 1].map(|dy| row((2 * dy + 1) * height / (2 * h)));
        for x in (0..w).step_by(2) {
            let (mut red, mut green, mut blue) = (0, 0, 0);
            for (dy, pixels) in rows.iter().enumerate() {
                for dx in 0..2 {
                    let i = columns[x + dx];
                    let b = i32::from(pixels[i + (2 - format.red)]);
                    let g = i32::from(pixels[i + 1]);
                    let r = i32::from(pixels[i + format.red]);
                    red += r;
                    green += g;
                    blue += b;
                    luma[(y0 + y + dy) * dst_width + x0 + x + dx] = y_value(r, g, b);
                }
            }
            let uv = (y0 + y) / 2 * dst_width + x0 + x;
            chroma[uv..uv + 2].copy_from_slice(&uv_pair(red, green, blue));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    const WIDTH: usize = RecordingProfile::Hd30.width();
    const HEIGHT: usize = RecordingProfile::Hd30.height();

    fn assert_planar(nv12: &[u8], planar: &[u8]) {
        let luma = nv12.len() * 2 / 3;
        assert!(nv12[..luma] == planar[..luma]);
        let (u, v) = planar[luma..].split_at(luma / 4);
        assert!(
            u.iter()
                .zip(v)
                .zip(nv12[luma..].as_chunks::<2>().0)
                .all(|((&cb, &cr), &pair)| pair == [cb, cr])
        );
    }

    #[test]
    fn grouped_resampling_matches_pixel_centers_and_nearby_uneven_widths() {
        fn check<const BYTES: usize>() {
            let source: Vec<_> = (0..=2560usize)
                .map(|x| std::array::from_fn::<_, BYTES, _>(|channel| (x >> (channel * 2)) as u8))
                .collect();
            for (from, to) in [
                (718, 718),
                (639, 1278),
                (320, 960),
                (1280, 1920),
                (1920, 1280),
                (2560, 1920),
            ] {
                for width in from - 1..=from + 1 {
                    let columns: Vec<_> = (0..to).map(|x| (2 * x + 1) * width / (2 * to)).collect();
                    let mut pixels = vec![[255; BYTES]; to];
                    resample_row(&source[..width], &mut pixels, &columns);
                    for (pixel, x) in pixels.iter().zip(columns) {
                        assert_eq!(*pixel, source[x], "{width} to {to} at column {x}");
                    }
                }
            }
        }
        check::<3>();
        check::<4>();
    }

    #[test]
    fn planar_matches_native_and_resized_for_all_orders() {
        for profile in [RecordingMode::Hd60, RecordingMode::FullHd60] {
            for (w, h) in [(profile.width(), profile.height()), (641, 479), (913, 305)] {
                for format in [Packed::BGRA, Packed::RGBA, Packed::RGB] {
                    let pitch = w * format.bytes + 3;
                    let pixels: Vec<_> = (0..pitch * h)
                        .map(|i| (i ^ (i >> 8) ^ (i >> 17)) as u8)
                        .collect();
                    let row = |y: usize| &pixels[y * pitch + 3..(y + 1) * pitch];
                    let mut planar = vec![253; profile.nv12_bytes()];
                    let mut nv12 = vec![0; planar.len()];
                    convert(profile, format, w, h, row, &mut nv12);
                    convert_420::<true>(profile, format, w, h, row, &mut planar);
                    assert_planar(&nv12, &planar);
                }
            }
        }
    }

    #[test]
    fn scaled_planar_chroma_starts_after_the_padded_u_row() {
        let mode = RecordingProfile::Hd30;
        let mut expected = vec![0; mode.nv12_bytes()];
        let mut planar = vec![255; expected.len()];
        // Narrow portraits exercise every even remainder modulo sixteen,
        // including rows too short for a whole SIMD block.
        for width in (2..=18).step_by(2) {
            let pitch = width * 3;
            let pixels: Vec<_> = (0..pitch * HEIGHT)
                .map(|i| (i * 17 + (i >> 5)) as u8)
                .collect();
            let row = |y: usize| &pixels[y * pitch..(y + 1) * pitch];
            scaled(mode, Packed::RGB, width, HEIGHT, row, &mut expected);
            convert_420::<true>(mode.mode(), Packed::RGB, width, HEIGHT, row, &mut planar);
            assert_planar(&expected, &planar);
        }
    }

    #[test]
    fn changing_aspect_ratio_clears_asymmetric_bars_in_reused_planes() {
        let mode = RecordingProfile::Hd30;
        let mut expected = vec![0; mode.nv12_bytes()];
        let mut nv12 = vec![255; expected.len()];
        let mut planar = vec![255; expected.len()];
        // An even origin leaves a two-pixel remainder on the right or bottom.
        // The extreme sizes leave only a single visible chroma row or column.
        for (width, height) in [(1278, 720), (1280, 718), (1, 720), (1280, 1), (320, 240)] {
            let pitch = width * 3;
            let pixels: Vec<_> = (0..pitch * height)
                .map(|i| [230, (i >> 6) as u8, 60][i % 3])
                .collect();
            let row = |y: usize| &pixels[y * pitch..(y + 1) * pitch];
            scaled(mode, Packed::RGB, width, height, row, &mut expected);
            convert(mode, Packed::RGB, width, height, row, &mut nv12);
            convert_420::<true>(mode.mode(), Packed::RGB, width, height, row, &mut planar);
            assert!(nv12 == expected, "{width}x{height}");
            assert_planar(&expected, &planar);
        }
    }

    #[test]
    fn resized_rows_match_every_reference_byte_with_bars_and_odd_source_sizes() {
        for (profile, w, h) in [
            (RecordingProfile::Hd30, 320, 240),
            (RecordingProfile::Hd30, 1920, 1080),
            (RecordingProfile::Hd30, 641, 479),
            (RecordingProfile::FullHd30, 257, 817),
            (RecordingProfile::FullHd30, 1291, 509),
        ] {
            for format in [Packed::BGRA, Packed::RGBA, Packed::RGB] {
                let pitch = w * format.bytes + 7;
                let pixels: Vec<_> = (0..pitch * h)
                    .map(|i| (i ^ (i >> 3) ^ (i >> 13)) as u8)
                    .collect();
                // Rows are unaligned with no trailing padding in the last row.
                let row = |y: usize| &pixels[y * pitch + 7..(y + 1) * pitch];
                let mut actual = vec![252; profile.nv12_bytes()];
                let mut expected = vec![3; actual.len()];
                scaled(profile, format, w, h, row, &mut expected);
                convert(profile, format, w, h, row, &mut actual);
                assert!(actual == expected, "{w}x{h} to {}", profile.name());
            }
        }
    }

    #[test]
    fn resized_pairs_must_match_both_rows_in_order_within_one_frame() {
        let profile = RecordingProfile::Hd30;
        let mut expected = vec![0; profile.nv12_bytes()];
        let mut nv12 = vec![255; expected.len()];
        let mut planar = vec![255; expected.len()];
        // Keep the original vertical order, then stretch each source row
        // over three and four lines. Reuse the output across frame changes.
        for (w, h) in [(317, HEIGHT), (320, 240), (319, 180), (1, 1)] {
            for format in [Packed::RGB, Packed::BGRA] {
                let pitch = w * format.bytes + 5;
                let mut pixels = vec![0; pitch * h];
                for base in [20, 100] {
                    for (y, line) in pixels.chunks_exact_mut(pitch).enumerate() {
                        line[..5].fill(y as u8);
                        line[5..].fill(base);
                        // Only the final red channel differs. Cover AB, AB,
                        // AA, BA, BA, AB and a long run of identical rows.
                        if matches!(y % 20, 1 | 3 | 6 | 8 | 11) {
                            line[pitch - format.bytes + format.red] = 240;
                        }
                    }
                    let row = |y: usize| &pixels[y * pitch + 5..(y + 1) * pitch];
                    scaled(profile, format, w, h, row, &mut expected);
                    convert(profile, format, w, h, row, &mut nv12);
                    convert_420::<true>(profile.mode(), format, w, h, row, &mut planar);
                    assert!(expected == nv12, "{w}x{h}, base {base}");
                    assert_planar(&expected, &planar);
                }
            }
        }
    }

    #[test]
    fn upscaling_reads_each_selected_source_row_only_once() {
        let mut out = vec![0; RecordingProfile::Hd30.nv12_bytes()];
        let count = std::cell::Cell::new(0);
        convert(
            RecordingProfile::Hd30,
            Packed::RGB,
            320,
            240,
            |y| {
                assert_eq!(y, count.get());
                count.set(y + 1);
                &[0; 960]
            },
            &mut out,
        );
        assert_eq!(count.get(), 240);
    }

    #[test]
    fn repeated_row_pairs_preserve_both_luma_rows_and_each_chroma_plane() {
        fn check<const PAIR: usize, const R: usize>(format: Packed) {
            let profile = RecordingProfile::Hd30;
            let visible = WIDTH * format.bytes;
            let pitch = visible + 5;
            let mut input = vec![0; pitch * HEIGHT];
            for (y, row) in input.chunks_exact_mut(pitch).enumerate() {
                // Changing padding must never affect a pixel. Alternate the two
                // luma rows and change one color at the far end of only one row.
                row[..5].fill(y as u8);
                let pixels = &mut row[5..];
                pixels.fill(if y % 2 == 0 { 19 } else { 160 });
                if (y / 6) % 3 == y % 2 {
                    pixels[visible - format.bytes + R] = 250;
                }
            }
            let row = |y: usize| &input[y * pitch + 5..(y + 1) * pitch];
            let mut expected = vec![0; profile.nv12_bytes()];
            scaled(profile, format, WIDTH, HEIGHT, row, &mut expected);
            let mut actual = vec![255; expected.len()];
            let mut planar = vec![255; expected.len()];
            scalar::<PAIR, R, false>(WIDTH, HEIGHT, row, &mut actual);
            assert!(actual == expected);
            scalar::<PAIR, R, true>(WIDTH, HEIGHT, row, &mut planar);
            assert_planar(&expected, &planar);
            #[cfg(target_arch = "x86_64")]
            if is_x86_feature_detected!("ssse3") {
                actual.fill(255);
                planar.fill(255);
                // SAFETY: SSSE3 was detected above. Rows contain all visible bytes.
                unsafe {
                    ssse3::convert::<PAIR, R, false>(WIDTH, HEIGHT, row, &mut actual);
                    ssse3::convert::<PAIR, R, true>(WIDTH, HEIGHT, row, &mut planar);
                }
                assert!(actual == expected);
                assert_planar(&expected, &planar);
            }
            actual.fill(255);
            planar.fill(255);
            convert(profile, format, WIDTH, HEIGHT, row, &mut actual);
            convert_420::<true>(profile.mode(), format, WIDTH, HEIGHT, row, &mut planar);
            assert!(actual == expected);
            assert_planar(&expected, &planar);
        }
        check::<6, 0>(Packed::RGB);
        check::<8, 0>(Packed::RGBA);
        check::<8, 2>(Packed::BGRA);
    }

    #[test]
    fn native_size_matches_the_scaler_for_all_packed_orders() {
        for profile in [RecordingProfile::Hd30, RecordingProfile::FullHd30] {
            let (w, h) = (profile.width(), profile.height());
            for format in [Packed::BGRA, Packed::RGBA, Packed::RGB] {
                let pitch = w * format.bytes + 11;
                let pixels: Vec<_> = (0..pitch * h)
                    .map(|i| (i ^ (i >> 5) ^ (i >> 15)) as u8)
                    .collect();
                let row = |y: usize| &pixels[y * pitch..y * pitch + w * format.bytes];
                let mut direct = vec![255; profile.nv12_bytes()];
                let mut reference = vec![0; direct.len()];
                scaled(profile, format, w, h, row, &mut reference);
                convert(profile, format, w, h, row, &mut direct);
                assert!(direct == reference);
            }
        }
    }

    #[test]
    fn native_blocks_match_scalar_at_channel_extremes_and_unaligned_row_ends() {
        fn check<const PAIR: usize, const R: usize>() {
            // Deliberately unaligned with no trailing bytes in the last row.
            for width in [8, 10, 16, 24, 32, 48] {
                let pitch = width * PAIR / 2 + 1;
                let mut data = vec![0; 2 * pitch];
                for pattern in 0..=255u8 {
                    for (i, byte) in data.iter_mut().enumerate() {
                        *byte = if pattern & (1 << (i % 8)) != 0 {
                            255
                        } else {
                            0
                        };
                    }
                    let row = |y: usize| &data[y * pitch + 1..(y + 1) * pitch];
                    let mut expected = vec![0; width * 3];
                    let mut actual = vec![255; expected.len()];
                    scalar::<PAIR, R, false>(width, 2, row, &mut expected);
                    direct::<PAIR, R, false>(width, 2, row, &mut actual);
                    assert_eq!(actual, expected);
                    direct::<PAIR, R, true>(width, 2, row, &mut actual);
                    assert_planar(&expected, &actual);
                    scalar::<PAIR, R, true>(width, 2, row, &mut actual);
                    assert_planar(&expected, &actual);
                }
            }
        }
        check::<6, 0>();
        check::<8, 0>();
        check::<8, 2>();
    }

    #[cfg(not(debug_assertions))]
    #[test]
    #[ignore = "scaled conversion timing, run alone with --release --nocapture"]
    fn compare_scaled_conversion() {
        use std::{hint::black_box, time::Instant};
        for (profile, w, h) in [
            (RecordingProfile::Hd30, 320, 240),
            (RecordingProfile::Hd30, 640, 480),
            (RecordingProfile::Hd30, 1920, 1080),
            (RecordingProfile::FullHd30, 320, 240),
            (RecordingProfile::FullHd30, 1920, 800),
            (RecordingProfile::FullHd30, 1280, 720),
            (RecordingProfile::FullHd30, 2560, 1440),
        ] {
            for (name, format) in [
                ("RGB", Packed::RGB),
                ("BGRA", Packed::BGRA),
                ("RGBA", Packed::RGBA),
            ] {
                let pitch = w * format.bytes;
                let mut outputs = [0, 127, 255].map(|fill| vec![fill; profile.nv12_bytes()]);
                for pattern in ["detail", "bars"] {
                    let pixels: Vec<_> = (0..pitch * h)
                        .map(|i| match pattern {
                            "detail" => (i ^ (i >> 5)) as u8,
                            _ => ((i % pitch) / (pitch / 8) * 23 + i / pitch / 60) as u8,
                        })
                        .collect();
                    let row = |y: usize| &pixels[y * pitch..(y + 1) * pitch];
                    let mut times = [Vec::new(), Vec::new(), Vec::new()];
                    // Give every method five turns in each position after warmup.
                    for round in 0..18 {
                        for step in 0..3 {
                            let method = (round + step) % 3;
                            let out = &mut outputs[method];
                            let start = Instant::now();
                            match method {
                                0 => scaled(profile, format, w, h, row, out),
                                1 => convert(profile, format, w, h, row, out),
                                _ => convert_420::<true>(profile.mode(), format, w, h, row, out),
                            }
                            black_box(out);
                            if round >= 3 {
                                times[method].push(start.elapsed());
                            }
                        }
                        assert!(outputs[0] == outputs[1]);
                        assert_planar(&outputs[0], &outputs[2]);
                    }
                    let [reference, nv12, i420] = times.map(|mut t| {
                        t.sort_unstable();
                        t[7]
                    });
                    eprintln!(
                        "{name} {pattern} {w}x{h} to {} median: reference {reference:?}, NV12 {nv12:?}, I420 {i420:?}",
                        profile.name()
                    );
                }
            }
        }
    }

    #[cfg(not(debug_assertions))]
    #[test]
    #[ignore = "software conversion timing, run alone with --release --nocapture"]
    fn compare_native_conversion() {
        use std::{hint::black_box, time::Instant};
        let profile = RecordingProfile::FullHd30;
        let (w, h) = (profile.width(), profile.height());
        for (name, format) in [
            ("RGB", Packed::RGB),
            ("BGRA", Packed::BGRA),
            ("RGBA", Packed::RGBA),
        ] {
            let pitch = w * format.bytes;
            let pixels: Vec<_> = (0..pitch * h).map(|i| (i ^ (i >> 5)) as u8).collect();
            let row = |y: usize| &pixels[y * pitch..(y + 1) * pitch];
            let mut out = vec![0; profile.nv12_bytes()];
            let mut times = [Vec::new(), Vec::new(), Vec::new()];
            // Rotate the first method. Warm up for one rotation, then time five.
            for round in 0..18 {
                for step in 0..3 {
                    let mode = (round + step) % 3;
                    let start = Instant::now();
                    match mode {
                        0 => scaled(profile, format, w, h, row, &mut out),
                        1 => match (format.bytes, format.red) {
                            (3, 0) => scalar::<6, 0, false>(w, h, row, &mut out),
                            (4, 0) => scalar::<8, 0, false>(w, h, row, &mut out),
                            (4, 2) => scalar::<8, 2, false>(w, h, row, &mut out),
                            _ => unreachable!(),
                        },
                        _ => convert(profile, format, w, h, row, &mut out),
                    }
                    black_box(&out);
                    if round >= 3 {
                        times[mode].push(start.elapsed());
                    }
                }
            }
            let [scaled, scalar, selected] = times.map(|mut t| {
                t.sort_unstable();
                t[7]
            });
            eprintln!(
                "{name} 1080p median: scaled {scaled:?}, scalar {scalar:?}, selected {selected:?}"
            );
        }
    }

    #[test]
    fn full_hd_reuses_the_whole_destination_and_aligns_chroma_at_bars() {
        let profile = RecordingProfile::FullHd30;
        let mut out = vec![255; profile.nv12_bytes()];
        let red = [0, 0, 255, 0];
        convert(profile, Packed::BGRA, 1, 1, |_| &red, &mut out);
        let (y, uv) = out.split_at(1920 * 1080);
        for row in y.as_chunks::<1920>().0 {
            assert!(row[..420].iter().all(|&v| v == 16));
            assert!(row[420..1500].iter().all(|&v| v == 63));
            assert!(row[1500..].iter().all(|&v| v == 16));
        }
        for row in uv.as_chunks::<1920>().0 {
            assert!(row[..420].iter().all(|&v| v == 128));
            assert!(
                row[420..1500]
                    .as_chunks::<2>()
                    .0
                    .iter()
                    .all(|&v| v == [102, 240])
            );
            assert!(row[1500..].iter().all(|&v| v == 128));
        }
    }

    #[test]
    fn portrait_source_is_centered_and_clears_previous_pixels() {
        let mut out = vec![255; WIDTH * HEIGHT * 3 / 2];
        convert(
            RecordingProfile::Hd30,
            Packed::BGRA,
            1,
            2,
            |y| if y == 0 { &[255; 4] } else { &[0; 4] },
            &mut out,
        );
        assert_eq!(out[459], 16);
        assert_eq!(out[460], 235);
        assert_eq!(out[819], 235);
        assert_eq!(out[820], 16);
        assert_eq!(out[(HEIGHT - 1) * WIDTH + 640], 16);
        assert!(out[WIDTH * HEIGHT..].iter().all(|&c| c == 128));
    }

    #[test]
    fn padded_rgb_and_rgba_match_bgra_with_unused_alpha() {
        let mut expected = vec![0; WIDTH * HEIGHT * 3 / 2];
        let bgra = [0, 0, 255, 255, 255, 0, 0, 255];
        convert(
            RecordingProfile::Hd30,
            Packed::BGRA,
            2,
            1,
            |_| &bgra,
            &mut expected,
        );
        let mut actual = vec![0; expected.len()];
        for (format, pixels) in [
            (Packed::RGB, &[255, 0, 0, 0, 0, 255, 88, 99][..]),
            (Packed::RGBA, &[255, 0, 0, 77, 0, 0, 255, 0][..]),
        ] {
            convert(
                RecordingProfile::Hd30,
                format,
                2,
                1,
                |_| pixels,
                &mut actual,
            );
            assert_eq!(actual.as_slice(), expected.as_slice());
        }
    }

    #[test]
    fn red_uses_bgra_order_and_limited_rec709() {
        let row = [0, 0, 255, 255].repeat(16);
        let mut out = vec![0; WIDTH * HEIGHT * 3 / 2];
        convert(
            RecordingProfile::Hd30,
            Packed::BGRA,
            16,
            9,
            |_| &row,
            &mut out,
        );
        assert_eq!(out[0], 63);
        assert_eq!(&out[WIDTH * HEIGHT..][..2], &[102, 240]);
    }
}
