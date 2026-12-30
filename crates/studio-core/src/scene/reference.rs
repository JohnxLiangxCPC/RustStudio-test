//! CPU reference for small static comparisons. Sample at pixel centers with
//! nearest, bilinear, bicubic, Lanczos or area filtering. Both blending paths return straight RGBA8.
use super::{
    BlendMode, Canvas, DrawKind, LayerQuad, Placeholder, RenderPlan, Sampling, SceneItemId,
};
mod rows;
mod sampling;
mod srgb;

#[derive(Clone, Copy)]
enum Transfer {
    Encoded,
    Linear,
    EncodedImageAlpha,
}

#[derive(Clone, Copy)]
struct Blend {
    opacity: u8,
    transfer: Transfer,
    mode: BlendMode,
}

impl Blend {
    const ENCODED: Self = Self {
        opacity: 255,
        transfer: Transfer::Encoded,
        mode: BlendMode::Normal,
    };
    const LINEAR: Self = Self {
        opacity: 255,
        transfer: Transfer::Linear,
        mode: BlendMode::Normal,
    };
    const IMAGE: Self = Self {
        opacity: 255,
        transfer: Transfer::EncodedImageAlpha,
        mode: BlendMode::Normal,
    };

    fn encoded(self) -> bool {
        matches!(self.transfer, Transfer::Encoded)
    }

    fn linear_alpha(self) -> bool {
        matches!(self.transfer, Transfer::Linear)
    }
}

const MAX_PIXELS: u64 = 16 * 1024 * 1024;
const MAX_SAMPLES: u64 = 64 * 1024 * 1024;

#[derive(Debug, PartialEq, Eq)]
pub enum ReferenceError {
    PixelLimit,
    SampleLimit,
    Unresolved(SceneItemId, Placeholder),
    Degenerate(SceneItemId),
}

#[derive(Debug, PartialEq, Eq)]
pub struct ReferenceFrame {
    pub canvas: Canvas,
    /// Row-major straight RGBA8, transparent outside rendered layers.
    pub pixels: Vec<[u8; 4]>,
}

fn over(dst: &mut [u8; 4], src: [u8; 4]) {
    let a = u32::from(src[3]);
    if a == 0 {
        return;
    }
    if a == 255 || dst[3] == 0 {
        *dst = src;
        return;
    }
    let background = u32::from(dst[3]) * (255 - a);
    let alpha = a * 255 + background;
    for channel in 0..3 {
        let value = u32::from(src[channel]) * a * 255 + u32::from(dst[channel]) * background;
        dst[channel] = ((value + alpha / 2) / alpha) as u8;
    }
    dst[3] = ((alpha + 127) / 255) as u8;
}

// Flat overlays often repeat the same pair for a whole scanline. Keep
// just one exact result per draw. Transparent sources always bypass the cache.
struct Compositor {
    blend: Blend,
    source: [u8; 4],
    background: [u8; 4],
    result: [u8; 4],
}

impl Compositor {
    fn new(blend: Blend) -> Self {
        Self {
            blend,
            source: [0; 4],
            background: [0; 4],
            result: [0; 4],
        }
    }

    fn apply(&mut self, dst: &mut [u8; 4], src: [u8; 4]) {
        if self.blend.opacity == 0 {
            return;
        }
        match src[3] {
            0 if self.blend.opacity == 255 => {
                // Minimum alpha clears only pixels inside the projected quad.
                if self.blend.mode == BlendMode::Darken {
                    *dst = [0; 4];
                }
                return;
            }
            255 if self.blend.mode == BlendMode::Normal && self.blend.opacity == 255 => {
                *dst = src;
                return;
            }
            _ => (),
        }
        if src == self.source && *dst == self.background {
            *dst = self.result;
            return;
        }
        self.source = src;
        self.background = *dst;
        match (self.blend.mode, self.blend.transfer) {
            (BlendMode::Normal, Transfer::Encoded) if self.blend.opacity == 255 => over(dst, src),
            (BlendMode::Normal, _) if self.blend.opacity == 255 => {
                srgb::over(dst, src, self.blend.linear_alpha())
            }
            _ => srgb::blend_pixel(dst, src, self.blend),
        }
        self.result = *dst;
    }
}

fn coverage(quad: &LayerQuad, canvas: Canvas) -> [std::ops::Range<u32>; 2] {
    let range = |axis: usize, limit: u32| {
        let values = quad.corners.map(|point| point[axis]);
        let low = values.into_iter().fold(f32::INFINITY, f32::min).floor() as u32;
        let high = values.into_iter().fold(f32::NEG_INFINITY, f32::max).ceil() as u32;
        low.min(limit)..high.min(limit)
    };
    let xs = range(0, canvas.width.get());
    let ys = range(1, canvas.height.get());
    [xs, ys]
}

impl ReferenceFrame {
    fn draw(
        &mut self,
        id: SceneItemId,
        quad: &LayerQuad,
        blend: Blend,
        sample: impl Fn([f64; 2]) -> [u8; 4],
    ) -> Result<(), ReferenceError> {
        let mut compositor = Compositor::new(blend);
        self.rasterize(id, quad, |dst, uv, _, _| compositor.apply(dst, sample(uv)))
    }

    fn rasterize(
        &mut self,
        id: SceneItemId,
        quad: &LayerQuad,
        mut shade: impl FnMut(&mut [u8; 4], [f64; 2], [f64; 2], usize),
    ) -> Result<(), ReferenceError> {
        let [ox, oy] = quad.corners[0].map(f64::from);
        let [xx, xy] = quad.corners[1].map(f64::from);
        let [yx, yy] = quad.corners[3].map(f64::from);
        let (xx, xy, yx, yy) = (xx - ox, xy - oy, yx - ox, yy - oy);
        let det = xx * yy - xy * yx;
        if !det.is_finite() || det == 0. {
            return Err(ReferenceError::Degenerate(id));
        }
        let [xs, ys] = coverage(quad, self.canvas);
        if xs.is_empty() || ys.is_empty() {
            return Ok(());
        }
        let [lo, hi] = quad.uv.map(|pair| pair.map(f64::from));
        // Diagonal derivatives of texture coordinates in screen space.
        let step = [(hi[0] - lo[0]) * yy / det, (hi[1] - lo[1]) * xx / det];
        for y in ys {
            let dy = f64::from(y) + 0.5 - oy;
            let row = y as usize * self.canvas.width.get() as usize;
            for x in xs.clone() {
                let dx = f64::from(x) + 0.5 - ox;
                let u = (dx * yy - dy * yx) / det;
                let v = (dy * xx - dx * xy) / det;
                if (0.0..1.0).contains(&u) && (0.0..1.0).contains(&v) {
                    shade(
                        &mut self.pixels[row + x as usize],
                        [lo[0] + u * (hi[0] - lo[0]), lo[1] + v * (hi[1] - lo[1])],
                        step,
                        (x - xs.start) as usize,
                    );
                }
            }
        }
        Ok(())
    }
}

impl RenderPlan {
    /// Draw each reachable scene once. A partial picture is never returned
    /// when a visible placeholder remains or a resource limit is exceeded.
    pub fn render_reference(&self) -> Result<ReferenceFrame, ReferenceError> {
        self.render(Blend::ENCODED)
    }

    /// Sample each placement and blend in linear light, honoring when images
    /// premultiply alpha. A child pass is already composited and always
    /// contributes its straight sRGB result to its parent.
    pub fn render_srgb_reference(&self) -> Result<ReferenceFrame, ReferenceError> {
        self.render(Blend::LINEAR)
    }

    fn render(&self, blend: Blend) -> Result<ReferenceFrame, ReferenceError> {
        let mut remaining = MAX_PIXELS;
        let mut samples = MAX_SAMPLES;
        for pass in self.passes() {
            let area = u64::from(pass.canvas.width.get()) * u64::from(pass.canvas.height.get());
            remaining = remaining
                .checked_sub(area)
                .ok_or(ReferenceError::PixelLimit)?;
            for command in &pass.commands {
                let quad = match &command.kind {
                    DrawKind::Placeholder(reason) => {
                        return Err(ReferenceError::Unresolved(command.item, *reason));
                    }
                    DrawKind::Image { quad, .. }
                    | DrawKind::Solid { quad, .. }
                    | DrawKind::Nested { quad, .. } => quad,
                };
                let [xs, ys] = coverage(quad, pass.canvas);
                let cost = u64::from(xs.end - xs.start) * u64::from(ys.end - ys.start);
                let rate = match (&command.kind, blend.transfer, command.sampling) {
                    (DrawKind::Solid { .. }, _, _) | (_, Transfer::Encoded, _) => 1,
                    (_, _, Sampling::Bilinear8) => 8,
                    // Four times as many texels as one bilinear sample.
                    (_, _, Sampling::Bicubic) => 4,
                    (_, _, Sampling::Lanczos) => 9,
                    // Nine candidate texels, rounded up in groups of four.
                    (_, _, Sampling::Area) => 3,
                    _ => 1,
                };
                samples = samples
                    .checked_sub(cost * rate)
                    .ok_or(ReferenceError::SampleLimit)?;
            }
        }
        let mut frames: Vec<ReferenceFrame> = Vec::with_capacity(self.passes().len());
        for pass in self.passes() {
            let canvas = pass.canvas;
            let count = canvas.width.get() as usize * canvas.height.get() as usize;
            let mut frame = ReferenceFrame {
                canvas,
                pixels: vec![[0; 4]; count],
            };
            for command in &pass.commands {
                let blend = Blend {
                    mode: command.blend,
                    opacity: command.opacity,
                    ..blend
                };
                match &command.kind {
                    DrawKind::Image {
                        quad,
                        image,
                        linear_alpha,
                    } => {
                        let mode = match (blend.transfer, *linear_alpha) {
                            (Transfer::Linear, false) => Blend {
                                mode: blend.mode,
                                opacity: blend.opacity,
                                ..Blend::IMAGE
                            },
                            _ => blend,
                        };
                        frame.draw_frame(command.item, quad, mode, command.sampling, &image.0)?
                    }
                    DrawKind::Solid { quad, rgba } => {
                        frame.draw(command.item, quad, blend, |_| *rgba)?
                    }
                    DrawKind::Nested { quad, pass } => frame.draw_frame(
                        command.item,
                        quad,
                        blend,
                        command.sampling,
                        &frames[*pass],
                    )?,
                    DrawKind::Placeholder(_) => unreachable!("validated before allocation"),
                }
            }
            frames.push(frame);
        }
        Ok(frames.pop().expect("a render plan always has a root pass"))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn repeated_pairs_match_uncached_blending_across_alpha_and_color_changes() {
        for mode in [Blend::ENCODED, Blend::LINEAR, Blend::IMAGE] {
            let mut compositor = Compositor::new(mode);
            for a in 0..=255 {
                let pixel = [80, 120, 220, a];
                for background in [
                    [0; 4],
                    [12, 90, 255, 255],
                    [12, 90, 255, 128],
                    [10, 90, 255, 128],
                ] {
                    let mut expected = background;
                    match mode.transfer {
                        Transfer::Encoded => over(&mut expected, pixel),
                        Transfer::Linear => srgb::over(&mut expected, pixel, true),
                        Transfer::EncodedImageAlpha => srgb::over(&mut expected, pixel, false),
                    }
                    for sample in [pixel, [99, 42, 9, 0], [255; 4], pixel, pixel] {
                        let mut dst = background;
                        compositor.apply(&mut dst, sample);
                        let result = match sample[3] {
                            0 => background,
                            255 => sample,
                            _ => expected,
                        };
                        assert_eq!(dst, result);
                    }
                }
            }
        }
    }
}
