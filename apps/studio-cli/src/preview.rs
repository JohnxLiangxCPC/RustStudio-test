//! A single, disposable RGB thumbnail. Never hold a capture lease for the UI.
pub const PREVIEW_SIZE: [usize; 2] = [320, 180];

#[cfg(any(
    windows,
    test,
    all(target_os = "macos", feature = "macos-capture"),
    all(target_os = "linux", feature = "linux-pipewire")
))]
#[derive(Clone, Copy, Debug, Default)]
pub(crate) struct Conversion {
    #[cfg(any(test, all(target_os = "linux", feature = "linux-pipewire")))]
    pub elapsed: std::time::Duration,
    #[cfg(all(target_os = "linux", feature = "linux-pipewire"))]
    pub thread: Option<studio_platform::linux::ThreadCost>,
}

#[cfg(any(
    windows,
    test,
    all(target_os = "macos", feature = "macos-capture"),
    all(target_os = "linux", feature = "linux-pipewire")
))]
pub(crate) fn thumbnail(
    profile: crate::RecordingProfile,
    (layout, pixels): (studio_platform::Yuv420Layout, &[u8]),
    mut expired: impl FnMut() -> bool,
) -> Option<Vec<u8>> {
    // Across all byte values of Y, U and V the rounded Rec.709 channels
    // range from -289 to 547. Bias the index into a single 1 KiB table.
    // The mask lets the compiler omit three bounds checks per pixel.
    const BIAS: i32 = 320;
    const CLIP: [u8; 1024] = {
        let mut table = [0; 1024];
        let mut i = BIAS as usize;
        while i < table.len() {
            let value = i - BIAS as usize;
            table[i] = if value > 255 { 255 } else { value as u8 };
            i += 1;
        }
        table
    };
    fn channel(value: i32) -> u8 {
        let index = (((value + 128) >> 8) + BIAS) as usize;
        debug_assert!(index < CLIP.len());
        CLIP[index & (CLIP.len() - 1)]
    }

    // Use the fixed center positions of each profile. Allocate the final
    // packed RGB buffer once and avoid extending it for every pixel.
    fn scale<const STEP: usize, const PLANAR: bool>(
        pixels: &[u8],
        expired: &mut impl FnMut() -> bool,
    ) -> Option<Vec<u8>> {
        let [width, height] = PREVIEW_SIZE;
        let stride = width * STEP;
        let area = stride * height * STEP;
        let (luma, chroma) = pixels.split_at(area);
        let (u_plane, v_plane) = chroma.split_at(area / 4);
        let mut rgb = vec![[0_u8; 3]; width * height];
        let (rows, _) = rgb.as_chunks_mut::<{ PREVIEW_SIZE[0] }>();
        for (row, out) in rows.iter_mut().enumerate() {
            // Yield between small strips if the next recording slot is due.
            // Discard the entire buffer, including already converted rows.
            if row.is_multiple_of(8) && expired() {
                return None;
            }
            let y = row * STEP + STEP / 2;
            let ys = &luma[y * stride..][..stride];
            let row_start = y / 2 * stride;
            let (us, vs) = if PLANAR {
                let row = row_start / 2..row_start / 2 + stride / 2;
                (&u_plane[row.clone()], &v_plane[row])
            } else {
                let uv = &chroma[row_start..][..stride];
                (uv, uv)
            };
            for (column, pixel) in out.iter_mut().enumerate() {
                let x = column * STEP + STEP / 2;
                // The 6x6 cell center is odd. Select its containing pair.
                let (u, v) = if PLANAR {
                    let offset = x / 2;
                    (us[offset], vs[offset])
                } else {
                    let offset = x & !1;
                    (us[offset], vs[offset + 1])
                };
                let light = 298 * (i32::from(ys[x]) - 16);
                let u = i32::from(u) - 128;
                let v = i32::from(v) - 128;
                *pixel = [
                    channel(light + 459 * v),
                    channel(light - 55 * u - 136 * v),
                    channel(light + 541 * u),
                ];
            }
        }
        Some(rgb.into_flattened())
    }

    use crate::RecordingProfile::{FullHd30, Hd30};
    use studio_platform::Yuv420Layout::{I420, Nv12};
    const HD: usize = Hd30.width() / PREVIEW_SIZE[0];
    const FULL: usize = FullHd30.width() / PREVIEW_SIZE[0];
    match (profile, layout) {
        (Hd30, Nv12) => scale::<HD, false>(pixels, &mut expired),
        (FullHd30, Nv12) => scale::<FULL, false>(pixels, &mut expired),
        (Hd30, I420) => scale::<HD, true>(pixels, &mut expired),
        (FullHd30, I420) => scale::<FULL, true>(pixels, &mut expired),
    }
}

#[cfg(test)]
use studio_platform::Yuv420Layout::Nv12;

#[test]
fn every_output_pixel_matches_center_sampling_in_both_profiles() {
    use crate::RecordingProfile::{FullHd30, Hd30};
    let [width, height] = PREVIEW_SIZE;
    for profile in [Hd30, FullHd30] {
        let nv12: Vec<_> = (0..profile.nv12_bytes())
            .map(|i| (i.wrapping_mul(1609) ^ (i >> 8)) as u8)
            .collect();
        let pixels = thumbnail(
            profile,
            (studio_platform::Yuv420Layout::Nv12, &nv12),
            || false,
        )
        .unwrap();
        assert_eq!(pixels.len(), width * height * 3);
        let stride = profile.width();
        let area = stride * profile.height();
        for (index, color) in pixels.as_chunks::<3>().0.iter().enumerate() {
            let x = (2 * (index % width) + 1) * stride / (2 * width);
            let y = (2 * (index / width) + 1) * profile.height() / (2 * height);
            let pair = area + 2 * ((y / 2) * (stride / 2) + x / 2);
            let l = (i32::from(nv12[y * stride + x]) - 16) * 298;
            let u = i32::from(nv12[pair]) - 128;
            let v = i32::from(nv12[pair + 1]) - 128;
            let expected = [l + 459 * v, l - 55 * u - 136 * v, l + 541 * u]
                .map(|value| ((value + 128) >> 8).clamp(0, 255) as u8);
            assert_eq!(*color, expected, "{profile:?} at ({x}, {y})");
        }
    }
}

#[test]
fn thumbnail_uses_limited_range_and_uv_order() {
    const LUMA: usize = 1280 * 720;
    let mut nv12 = vec![128; LUMA * 3 / 2];
    nv12[..LUMA].fill(16);
    nv12[1280 * 2 + 6] = 235;
    nv12[1280 * 2 + 10] = 63;
    nv12[LUMA + 1290..LUMA + 1292].copy_from_slice(&[102, 240]);
    let pixels = thumbnail(
        crate::RecordingProfile::Hd30,
        (studio_platform::Yuv420Layout::Nv12, &nv12),
        || false,
    )
    .unwrap();
    assert_eq!(pixels.len(), 320 * 180 * 3);
    assert_eq!(&pixels[..9], &[0, 0, 0, 255, 255, 255, 255, 1, 0]);
}

#[test]
fn full_hd_preview_samples_the_center_and_its_own_chroma() {
    let profile = crate::RecordingProfile::FullHd30;
    let mut nv12 = vec![128; profile.nv12_bytes()];
    let luma = 1920 * 1080;
    nv12[..luma].fill(16);
    nv12[1920 * 3 + 3] = 63;
    nv12[luma + 1922..luma + 1924].copy_from_slice(&[102, 240]);
    nv12[1920 * 1077 + 1917] = 235;
    let control = crate::Control::preview_for(profile);
    control.show(0, (Nv12, &nv12), std::time::Instant::now(), || {
        std::time::Duration::ZERO
    });
    let pixels = control.take_preview().unwrap();
    assert_eq!(pixels.len(), 320 * 180 * 3);
    assert_eq!(&pixels[..6], &[255, 1, 0, 0, 0, 0]);
    assert_eq!(&pixels[pixels.len() - 3..], &[255; 3]);
    control.start();
    assert_eq!(control.profile(), profile);
}

#[test]
fn planar_and_interleaved_previews_match_with_distinct_chroma_and_cancellation() {
    use studio_platform::Yuv420Layout::{I420, Nv12};
    for profile in [
        crate::RecordingProfile::Hd30,
        crate::RecordingProfile::FullHd30,
    ] {
        let area = profile.width() * profile.height();
        let nv12: Vec<_> = (0..profile.nv12_bytes())
            .map(|i| ((i * 53) ^ (i >> 7)) as u8)
            .collect();
        let mut planar = nv12[..area].to_vec();
        for component in [0, 1] {
            planar.extend(nv12[area + component..].iter().step_by(2));
        }
        let reference = thumbnail(profile, (Nv12, &nv12), || false).unwrap();
        let rgb = thumbnail(profile, (I420, &planar), || false).unwrap();
        assert!(rgb == reference);
        let mut strips = 0;
        assert!(
            thumbnail(profile, (I420, &planar), || {
                strips += 1;
                strips == 3
            })
            .is_none()
        );
        assert_eq!(strips, 3);
    }
}

#[test]
fn thumbnail_clips_all_luma_levels_at_both_chroma_extremes() {
    use studio_platform::Yuv420Layout::I420;
    let profile = crate::RecordingProfile::Hd30;
    let area = profile.width() * profile.height();
    let mut picture = vec![0; profile.nv12_bytes()];
    for (i, y) in picture[..area].iter_mut().enumerate() {
        *y = (i % profile.width() / 4) as u8;
    }
    for (u, v) in [(0, 0), (0, 255), (255, 0), (255, 255), (128, 128)] {
        picture[area..area + area / 4].fill(u);
        picture[area + area / 4..].fill(v);
        let rgb = thumbnail(profile, (I420, &picture), || false).unwrap();
        let u = i32::from(u) - 128;
        let v = i32::from(v) - 128;
        for (y, pixel) in rgb.as_chunks::<3>().0.iter().take(256).enumerate() {
            let light = 298 * (y as i32 - 16);
            let expected = [light + 459 * v, light - 55 * u - 136 * v, light + 541 * u]
                .map(|c| ((c + 128) >> 8).clamp(0, 255) as u8);
            assert_eq!(*pixel, expected, "Y={y}, U={u}, V={v}");
        }
    }
}
