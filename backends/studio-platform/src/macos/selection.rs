//! Only metadata crosses from the system callback to the CLI.
use std::io;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum SourceKind {
    Display,
    Window,
}

#[derive(Debug, Clone, Copy)]
pub struct Source {
    pub kind: SourceKind,
    pub width: u32,
    pub height: u32,
    pub scale: f32,
}

impl Source {
    pub(super) fn check_image_size(&self) -> io::Result<()> {
        if u64::from(self.width) * u64::from(self.height) > 64 * 1024 * 1024 {
            return Err(io::Error::new(
                io::ErrorKind::Unsupported,
                "Source exceeds the 67,108,864 pixel probe limit. Select a smaller source.",
            ));
        }
        Ok(())
    }

    pub(super) fn from_points(
        kind: SourceKind,
        width: f64,
        height: f64,
        scale: f32,
    ) -> io::Result<Self> {
        let pixels = |points: f64| {
            let size = (points * f64::from(scale)).round();
            if scale > 0.0 && (1.0..=f64::from(u32::MAX)).contains(&size) {
                Ok(size as u32)
            } else {
                Err(io::Error::new(
                    io::ErrorKind::InvalidData,
                    "ScreenCaptureKit returned invalid source dimensions. Select the source again.",
                ))
            }
        };
        Ok(Self {
            kind,
            width: pixels(width)?,
            height: pixels(height)?,
            scale,
        })
    }
}

#[test]
fn retina_dimensions_apply_the_filter_scale_once() {
    let window = Source::from_points(SourceKind::Window, 839.5, 600.0, 2.0).unwrap();
    assert_eq!((window.width, window.height), (1679, 1200));
    let display = Source::from_points(SourceKind::Display, 1080.0, 1920.0, 1.0).unwrap();
    assert_eq!((display.width, display.height), (1080, 1920));
}

#[test]
fn unusable_source_geometry_fails_before_capture() {
    for invalid in [0.0, -1.0, f64::INFINITY, f64::NAN, f64::from(u32::MAX)] {
        for (w, h) in [(invalid, 1.0), (1.0, invalid)] {
            assert!(Source::from_points(SourceKind::Window, w, h, 2.0).is_err());
        }
    }
    for scale in [-1.0, 0.0, f32::NAN, f32::INFINITY] {
        assert!(Source::from_points(SourceKind::Window, -1.0, -1.0, scale).is_err());
    }
}
