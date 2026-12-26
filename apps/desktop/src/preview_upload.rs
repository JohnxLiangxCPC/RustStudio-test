//! Keep the last delivered thumbnail on the UI side only. Never compare
//! against a capture lease, or use a pixel change to gate session progress.
use super::Desktop;
use eframe::egui::{Color32, ColorImage, Context, TextureOptions};
use studio_recorder::PREVIEW_SIZE;

const ROW_BYTES: usize = PREVIEW_SIZE[0] * 3;

#[derive(Debug, PartialEq, Eq)]
struct Region {
    x: std::ops::Range<usize>,
    y: std::ops::Range<usize>,
}

impl Region {
    /// Skip unchanged rows using byte comparisons. Once a change spans
    /// the width we only need the first and last affected rows.
    fn changed(previous: &[u8], current: &[u8]) -> Option<Self> {
        if previous == current {
            return None;
        }
        let before = previous.as_chunks::<ROW_BYTES>().0;
        let after = current.as_chunks::<ROW_BYTES>().0;
        let different = |(a, b)| a != b;
        let top = before.iter().zip(after).position(different)?;
        let bottom = before.iter().zip(after).rposition(different)? + 1;
        let mut left = PREVIEW_SIZE[0];
        let mut right = 0;
        for row in top..bottom {
            let a = &before[row];
            let b = &after[row];
            if a == b {
                continue;
            }
            let first = a.iter().zip(b).position(|(a, b)| a != b).unwrap();
            let last = a.iter().zip(b).rposition(|(a, b)| a != b).unwrap();
            left = left.min(first / 3);
            right = right.max(last / 3 + 1);
            if left == 0 && right == PREVIEW_SIZE[0] {
                break;
            }
        }
        Some(Self {
            x: left..right,
            y: top..bottom,
        })
    }

    fn image(&self, rgb: &[u8]) -> ColorImage {
        let size = [self.x.len(), self.y.len()];
        let mut pixels = Vec::with_capacity(size[0] * size[1]);
        let rows = rgb.as_chunks::<ROW_BYTES>().0;
        for row in &rows[self.y.clone()] {
            let colors = row.as_chunks::<3>().0;
            pixels.extend(
                colors[self.x.clone()]
                    .iter()
                    .map(|&[r, g, b]| Color32::from_rgb(r, g, b)),
            );
        }
        ColorImage::new(size, pixels)
    }
}

impl Desktop {
    pub(super) fn clear_preview(&mut self) {
        self.texture = None;
        self.poll = Default::default();
        self.previous_rgb = None;
    }

    pub(super) fn upload_preview(&mut self, ctx: &Context, rgb: Vec<u8>) {
        assert_eq!(rgb.len(), ROW_BYTES * PREVIEW_SIZE[1]);
        if let (Some(texture), Some(previous)) = (&mut self.texture, &self.previous_rgb) {
            let Some(change) = Region::changed(previous, &rgb) else {
                return;
            };
            if [change.x.len(), change.y.len()] != PREVIEW_SIZE {
                let origin = [change.x.start, change.y.start];
                texture.set_partial(origin, change.image(&rgb), TextureOptions::LINEAR);
                self.previous_rgb = Some(rgb);
                return;
            }
        }
        let image = ColorImage::from_rgb(PREVIEW_SIZE, &rgb);
        if let Some(texture) = &mut self.texture {
            texture.set(image, TextureOptions::LINEAR);
        } else {
            self.texture = Some(ctx.load_texture("live", image, TextureOptions::LINEAR));
        }
        self.previous_rgb = Some(rgb);
    }
}

/// Exercise a visible window whose event loop stops polling. Keep the real
/// worker and clock running, and resume only after producer-side expiry.
#[cfg(all(test, target_os = "linux", feature = "linux-recording"))]
pub(super) fn delay_reader(ctx: &Context, app: &mut Desktop) {
    use std::time::{Duration, Instant};
    let worker = app.recorder.control().unwrap().clone();
    let start = worker.frames();
    let skips = worker.preview_reader_skips();
    let expired = worker.expired_previews();
    let deadline = Instant::now() + Duration::from_secs(2);
    while worker.expired_previews() == expired {
        assert!(Instant::now() < deadline, "no producer-side expiry");
        assert!(worker.preview_enabled() && !worker.stop_requested());
        std::thread::sleep(Duration::from_millis(5));
    }
    let end = worker.frames();
    let skipped = worker.preview_reader_skips() - skips;
    let discarded = worker.expired_previews() - expired;
    assert!(end > start && skipped > 0);
    // Static mock pixels can be byte-identical. Require an actual upload
    // after the pause even if there was no change on the source screen.
    app.previous_rgb = None;
    while !super::draw(ctx, app, None, false).1 {
        assert!(Instant::now() < deadline, "no fresh texture after UI delay");
        std::thread::sleep(Duration::from_millis(10));
    }
    assert!(app.previous_rgb.is_some());
    println!(
        "Lite delayed display {start}..{end} frames, {skipped} busy, {discarded} expired, fresh texture at {}",
        app.recorder.frames
    );
}

#[cfg(test)]
mod tests {
    use super::*;
    use eframe::egui::epaint::ImageDelta;

    fn upload(app: &mut Desktop, ctx: &Context, rgb: &[u8]) -> Vec<ImageDelta> {
        let mut output = ctx.run_ui(Default::default(), |_| {
            app.upload_preview(ctx, rgb.to_vec())
        });
        let id = app.texture.as_ref().unwrap().id();
        let updates = output
            .textures_delta
            .set
            .remove(&id)
            .unwrap_or_default()
            .into_vec();
        output.textures_delta.clear();
        updates
    }

    #[test]
    fn identical_frames_keep_the_texture_until_restore_or_new_selection() {
        let mut app = Desktop::new(false);
        let ctx = Context::default();
        let mut rgb = vec![42; PREVIEW_SIZE[0] * PREVIEW_SIZE[1] * 3];
        let first = upload(&mut app, &ctx, &rgb);
        assert_eq!(first.len(), 1);
        assert!(first[0].pos.is_none());
        let id = app.texture.as_ref().unwrap().id();
        assert!(upload(&mut app, &ctx, &rgb).is_empty());
        *rgb.last_mut().unwrap() += 1;
        assert_eq!(upload(&mut app, &ctx, &rgb).len(), 1);
        assert!(upload(&mut app, &ctx, &rgb).is_empty());
        assert_eq!(app.texture.as_ref().unwrap().id(), id);
        app.previous_rgb = None;
        let restored = upload(&mut app, &ctx, &rgb);
        assert_eq!(restored.len(), 1);
        assert!(restored[0].pos.is_none());
        app.clear_preview();
        assert!(app.previous_rgb.is_none());
        assert!(app.texture.is_none());
        assert_eq!(upload(&mut app, &ctx, &rgb).len(), 1);
        app.update_session(&ctx);
        assert!(app.previous_rgb.is_none());
        assert!(app.texture.is_none());
    }

    #[test]
    fn texture_patches_reconstruct_the_entire_preview() {
        use eframe::egui::ImageData;
        let mut app = Desktop::new(false);
        let ctx = Context::default();
        let [width, height] = PREVIEW_SIZE;
        let mut target = vec![Color32::BLACK; width * height];
        let mut rgb = vec![0; ROW_BYTES * height];
        upload(&mut app, &ctx, &rgb);
        let id = app.texture.as_ref().unwrap().id();
        for (x, y, w, h) in [
            (width - 1, height - 1, 1, 1),
            (0, 0, 1, 1),
            (97, 52, 13, 17),
            (0, 30, width, 1),
            (19, 0, 1, height),
            (0, 0, width, height),
        ] {
            // Different channels at opposing corners. Interior pixels
            // must retain all prior updates, including earlier patches.
            rgb[y * ROW_BYTES + x * 3 + 2] ^= 91;
            rgb[(y + h - 1) * ROW_BYTES + (x + w - 1) * 3] ^= 139;
            let updates = upload(&mut app, &ctx, &rgb);
            assert_eq!(updates.len(), 1);
            let update = &updates[0];
            assert_eq!(update.pos, ([w, h] != PREVIEW_SIZE).then_some([x, y]));
            assert_eq!(update.options, TextureOptions::LINEAR);
            let ImageData::Color(image) = &update.image;
            assert_eq!(image.resolution(), [w, h]);
            for row in 0..h {
                let start = (y + row) * width + x;
                target[start..start + w].copy_from_slice(&image.pixels()[row * w..(row + 1) * w]);
            }
            assert_eq!(target, ColorImage::from_rgb(PREVIEW_SIZE, &rgb).pixels());
            assert_eq!(app.texture.as_ref().unwrap().id(), id);
            assert!(upload(&mut app, &ctx, &rgb).is_empty());
        }
    }

    #[test]
    fn measure_lite_texture_payload_for_three_seconds_at_ten_fps() {
        const UPDATES: usize = 30;
        let [width, height] = PREVIEW_SIZE;
        let full = width * height;
        for (name, expected) in [("still", 0), ("pointer", 15 * 16), ("motion", full)] {
            let mut app = Desktop::new(false);
            let ctx = Context::default();
            let mut rgb = vec![0; ROW_BYTES * height];
            let mut total = 0;
            for step in 0..=UPDATES {
                match name {
                    "pointer" => {
                        // Move a 12x16 marker three pixels horizontally.
                        // Both the vacated and newly occupied strips change.
                        rgb.fill(0);
                        for row in 80..96 {
                            let offset = row * ROW_BYTES + (50 + step * 3) * 3;
                            rgb[offset..offset + 12 * 3].fill(255);
                        }
                    }
                    "motion" => rgb.fill(step as u8),
                    _ => {}
                }
                let updates = upload(&mut app, &ctx, &rgb);
                assert!(updates.len() <= 1);
                let pixels: usize = updates
                    .iter()
                    .map(|delta| {
                        let [w, h] = delta.image.resolution();
                        w * h
                    })
                    .sum();
                assert_eq!(
                    pixels,
                    if step == 0 { full } else { expected },
                    "{name} {step}"
                );
                total += pixels;
            }
            assert_eq!(total, full + UPDATES * expected);
            println!("{name} submitted {total} pixels ({} RGBA bytes)", total * 4);
        }
    }
}
