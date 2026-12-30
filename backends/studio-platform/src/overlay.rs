//! A static 320x180 straight-alpha overlay for limited-range Rec.709 output.
//! All supported output sizes map one draft pixel to an even square, so no
//! chroma sample spans a coverage boundary. Convert colors only on publication.
use crate::Yuv420Layout;
use std::io;
use studio_media::codec::RecordingMode;
mod fade;

// Rec.709 limited range with fixed-point coefficients scaled by 65536.
pub(crate) fn y_value(r: i32, g: i32, b: i32) -> u8 {
    let value = 11966 * r + 40254 * g + 4064 * b;
    (16 + ((value + 32768) >> 16)) as u8
}

pub(crate) fn uv_pair(red: i32, green: i32, blue: i32) -> [u8; 2] {
    let u = -6596 * red - 22188 * green + 28784 * blue;
    let v = 28784 * red - 26145 * green - 2639 * blue;
    let quantize = |c: i32| (128 + ((c + 131072) >> 18)) as u8;
    [quantize(u), quantize(v)]
}

const WIDTH: usize = 320;
const HEIGHT: usize = 180;

struct Span {
    x: usize,
    y: usize,
    len: usize,
    color: [u8; 3],
    alpha: u8,
}

/// Immutable horizontal runs. Transparent pixels do not enter the blend loop.
pub struct Overlay(Vec<Span>);

impl Overlay {
    pub fn new(pixels: &[[u8; 4]]) -> io::Result<Self> {
        if pixels.len() != WIDTH * HEIGHT {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "Expected 320x180 RGBA overlay",
            ));
        }
        let mut spans = Vec::new();
        for (y, row) in pixels.as_chunks::<WIDTH>().0.iter().enumerate() {
            let mut x = 0;
            for run in row.chunk_by(|a, b| a == b) {
                let [r, g, b, alpha] = run[0];
                if alpha != 0 {
                    let (r, g, b) = (i32::from(r), i32::from(g), i32::from(b));
                    let [u, v] = uv_pair(4 * r, 4 * g, 4 * b);
                    spans.push(Span {
                        x,
                        y,
                        len: run.len(),
                        color: [y_value(r, g, b), u, v],
                        alpha,
                    });
                }
                x += run.len();
            }
        }
        Ok(Self(spans))
    }

    pub fn is_empty(&self) -> bool {
        self.0.is_empty()
    }

    /// Blend once into a private copy. A held capture frame may be reused
    /// on later slots with a different overlay or with none at all.
    pub fn compose(
        &self,
        mode: RecordingMode,
        layout: Yuv420Layout,
        source: &[u8],
    ) -> io::Result<Vec<u8>> {
        let width = mode.width();
        let height = mode.height();
        let scale = width / WIDTH;
        if !scale.is_multiple_of(2)
            || WIDTH * scale != width
            || HEIGHT * scale != height
            || source.len() != mode.nv12_bytes()
        {
            return Err(io::Error::new(
                io::ErrorKind::InvalidInput,
                "Unexpected overlay target",
            ));
        }
        let mut output = source.to_vec();
        let (y_plane, chroma) = output.split_at_mut(width * height);
        for span in &self.0 {
            let x = span.x * scale;
            let y = span.y * scale;
            let len = span.len * scale;
            let [luma, u, v] = span.color;
            for row in y..y + scale {
                let start = row * width + x;
                blend(&mut y_plane[start..start + len], luma, span.alpha);
            }
            for row in y / 2..(y + scale) / 2 {
                match layout {
                    Yuv420Layout::Nv12 => {
                        let start = row * width + x;
                        let pairs = chroma[start..start + len].as_chunks_mut::<2>().0;
                        if span.alpha == 255 {
                            pairs.fill([u, v]);
                        } else {
                            for pair in pairs {
                                pair[0] = mix(pair[0], u, span.alpha);
                                pair[1] = mix(pair[1], v, span.alpha);
                            }
                        }
                    }
                    Yuv420Layout::I420 => {
                        let (cb, cr) = chroma.split_at_mut(width * height / 4);
                        let start = (row * width + x) / 2;
                        blend(&mut cb[start..start + len / 2], u, span.alpha);
                        blend(&mut cr[start..start + len / 2], v, span.alpha);
                    }
                }
            }
        }
        Ok(output)
    }
}

fn mix(back: u8, front: u8, alpha: u8) -> u8 {
    let a = u16::from(alpha);
    ((u16::from(front) * a + u16::from(back) * (255 - a) + 127) / 255) as u8
}

fn blend(row: &mut [u8], color: u8, alpha: u8) {
    if alpha == 255 {
        row.fill(color);
    } else {
        for pixel in row {
            *pixel = mix(*pixel, color, alpha);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn corners_alpha_and_chroma_match_both_layouts_without_touching_the_original() {
        let mut pixels = vec![[0; 4]; WIDTH * HEIGHT];
        pixels[0] = [255, 0, 0, 255];
        pixels[1] = [255, 255, 255, 128];
        *pixels.last_mut().unwrap() = [0, 0, 255, 255];
        let overlay = Overlay::new(&pixels).unwrap();
        for mode in RecordingMode::ALL {
            let area = mode.width() * mode.height();
            let mut black = vec![128; mode.nv12_bytes()];
            black[..area].fill(16);
            let nv = overlay.compose(mode, Yuv420Layout::Nv12, &black).unwrap();
            let planar = overlay.compose(mode, Yuv420Layout::I420, &black).unwrap();
            let k = mode.width() / WIDTH;
            assert_eq!(&nv[..area], &planar[..area]);
            assert_eq!(&nv[..k], vec![63; k]);
            assert_eq!(&nv[k..2 * k], vec![126; k]);
            assert_eq!(nv[2 * k], 16);
            assert_eq!(nv[(k - 1) * mode.width()], 63);
            assert_eq!(nv[k * mode.width()], 16);
            assert_eq!(nv[area - 1], 32);
            assert_eq!(&nv[area..area + 2], &[102, 240]);
            assert_eq!(&nv[nv.len() - 2..], &[240, 118]);
            for (i, pair) in nv[area..].as_chunks::<2>().0.iter().enumerate() {
                assert_eq!(*pair, [planar[area + i], planar[area + area / 4 + i]]);
            }
            assert!(black[..area].iter().all(|v| *v == 16));
            assert!(black[area..].iter().all(|v| *v == 128));
        }
    }

    #[test]
    fn opaque_run_fill_preserves_uv_order_at_alpha_boundaries() {
        let mut pixels = vec![[0; 4]; WIDTH * HEIGHT];
        for row in pixels.as_chunks_mut::<WIDTH>().0 {
            row[1..135].fill([255, 0, 0, 255]);
            row[135..160].fill([0, 0, 255, 128]);
            row[160..WIDTH].fill([0, 0, 255, 255]);
        }
        let overlay = Overlay::new(&pixels).unwrap();
        for mode in [RecordingMode::Hd30, RecordingMode::FullHd30] {
            let area = mode.width() * mode.height();
            let mut original = vec![64; mode.nv12_bytes()];
            for pair in original[area..].as_chunks_mut::<2>().0 {
                *pair = [100, 180];
            }
            let result = overlay
                .compose(mode, Yuv420Layout::Nv12, &original)
                .unwrap();
            let scale = mode.width() / WIDTH;
            for line in result[area..].chunks_exact(mode.width()) {
                for (i, pair) in line.as_chunks::<2>().0.iter().enumerate() {
                    let expected = match 2 * i / scale {
                        0 => [100, 180],
                        1..135 => [102, 240],
                        135..160 => [170, 149],
                        _ => [240, 118],
                    };
                    assert_eq!(*pair, expected);
                }
            }
        }
    }

    #[test]
    fn transparent_runs_and_wrong_lengths() {
        assert!(Overlay::new(&[]).is_err());
        let empty = Overlay::new(&vec![[255, 1, 2, 0]; WIDTH * HEIGHT]).unwrap();
        assert!(empty.is_empty());
        let mode = RecordingMode::Hd30;
        let input = vec![93; mode.nv12_bytes()];
        assert!(
            empty
                .compose(mode, Yuv420Layout::I420, &input[1..])
                .is_err()
        );
        assert_eq!(
            empty.compose(mode, Yuv420Layout::Nv12, &input).unwrap(),
            input
        );
    }
}
