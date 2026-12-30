//! Compare the private frame copy and static Rec.709 blending in isolation.
//! Run with --release. No capture, file access, user data or GPU is involved.
use std::{hint::black_box, time::Instant};
use studio_media::codec::RecordingMode;
use studio_platform::{Yuv420Layout, overlay::Overlay};

const WARMUP: usize = 10;
const SAMPLES: usize = 100;

fn layer(width: usize, height: usize, alpha: u8) -> Overlay {
    let mut pixels = vec![[0; 4]; 320 * 180];
    for y in 0..height {
        pixels[y * 320..y * 320 + width].fill([88, 217, 186, alpha]);
    }
    Overlay::new(&pixels).unwrap()
}

fn main() {
    let layers = [
        ("copy", None),
        ("quarter", Some(layer(160, 90, 255))),
        ("opaque", Some(layer(320, 180, 255))),
        ("half", Some(layer(320, 180, 128))),
        ("quarter_half", Some(layer(160, 90, 128))),
    ];
    for mode in [RecordingMode::Hd30, RecordingMode::FullHd30] {
        // Rotate through distinct source buffers. Timing includes allocation
        // and writing all output bytes, excluding destruction and validation.
        let sources: Vec<Vec<u8>> = (0..4)
            .map(|i| {
                let mut pixels = vec![128 + i; mode.nv12_bytes()];
                pixels[..mode.width() * mode.height()].fill(24 + i);
                pixels
            })
            .collect();
        for layout in [Yuv420Layout::Nv12, Yuv420Layout::I420] {
            let mut timings = vec![Vec::with_capacity(SAMPLES); layers.len()];
            for n in 0..WARMUP + SAMPLES {
                let source = &sources[n % sources.len()];
                // Each workload occupies each order position equally often.
                for j in 0..layers.len() {
                    let i = (j + n) % layers.len();
                    let (name, overlay) = &layers[i];
                    let start = Instant::now();
                    let output = black_box(match overlay {
                        None => source.clone(),
                        Some(layer) => layer.compose(mode, layout, source).unwrap(),
                    });
                    let elapsed = start.elapsed().as_nanos();
                    assert_eq!(output.len(), source.len());
                    if overlay.is_some() {
                        assert_ne!(output[0], source[0]);
                    }
                    if overlay.is_none() || name.starts_with("quarter") {
                        assert_eq!(output.last(), source.last());
                    }
                    if n >= WARMUP {
                        timings[i].push(elapsed);
                    }
                }
            }
            for ((name, _), mut data) in layers.iter().zip(timings) {
                data.sort_unstable();
                println!(
                    "overlay_ns {} {layout:?} {name} {} {} {} {}",
                    mode.height(),
                    data.len(),
                    data[49],
                    data[94],
                    data[99]
                );
            }
        }
    }
}
