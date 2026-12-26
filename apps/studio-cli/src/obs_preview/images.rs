//! Only command-line paths enter this module. Imported filenames and matches
//! from inspect-obs are never used to select a file.
use image::{
    DynamicImage, ImageDecoder, ImageFormat, Limits,
    codecs::{jpeg::JpegDecoder, png::PngDecoder},
};
use std::{
    fs,
    io::{self, Cursor, Read},
    path::Path,
};
use studio_core::scene::{
    Canvas, MAX_BOUND_PIXELS, ProjectDraft, SourceId, SourceKind, StaticImage,
};

const MAX_FILE_BYTES: u64 = 16 << 20;
const MAX_INPUT_BYTES: u64 = 64 << 20;
const MAX_SIDE: u32 = 16384;
const INVALID: &str = "expected a readable static PNG or JPEG within decoder limits";
const LOCAL: &str = "select a regular local file";
const TOO_LARGE: &str = "image input exceeds the file or session limit";

fn read(path: &Path, remaining: &mut u64) -> Result<Vec<u8>, &'static str> {
    if !crate::obs_assets::local_path(path) {
        return Err(LOCAL);
    }
    let meta = path.symlink_metadata().map_err(|_| LOCAL)?;
    if !meta.is_file() {
        return Err(LOCAL);
    }
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        if meta.file_attributes() & 0x0400 != 0 {
            return Err(LOCAL);
        }
    }
    let limit = MAX_FILE_BYTES.min(*remaining);
    if meta.len() > limit {
        return Err(TOO_LARGE);
    }
    let file = fs::File::open(path).map_err(|_| LOCAL)?;
    if !file.metadata().map_err(|_| LOCAL)?.is_file() {
        return Err(LOCAL);
    }
    let mut bytes = Vec::with_capacity(meta.len() as usize);
    file.take(limit + 1)
        .read_to_end(&mut bytes)
        .map_err(|_| LOCAL)?;
    if bytes.len() as u64 > limit {
        return Err(TOO_LARGE);
    }
    *remaining -= bytes.len() as u64;
    Ok(bytes)
}

fn pixels(mut decoder: impl ImageDecoder, remaining: usize) -> Result<StaticImage, &'static str> {
    let (w, h) = decoder.dimensions();
    if w > MAX_SIDE || h > MAX_SIDE || u64::from(w) * u64::from(h) > remaining as u64 {
        return Err("image dimensions exceed the preview budget");
    }
    let orientation = decoder.orientation().map_err(|_| INVALID)?;
    let mut image = DynamicImage::from_decoder(decoder).map_err(|_| INVALID)?;
    image.apply_orientation(orientation);
    let size = Canvas::new(image.width(), image.height()).ok_or(INVALID)?;
    let rgba = image.into_rgba8();
    StaticImage::new(size, rgba.pixels().map(|pixel| pixel.0).collect()).map_err(|_| INVALID)
}

fn decode(bytes: &[u8], remaining: usize) -> Result<StaticImage, &'static str> {
    let mut limits = Limits::default();
    limits.max_image_width = Some(MAX_SIDE);
    limits.max_image_height = Some(MAX_SIDE);
    limits.max_alloc = Some(128 << 20);
    let input = Cursor::new(bytes);
    match image::guess_format(bytes) {
        Ok(ImageFormat::Png) => {
            let decoder = PngDecoder::with_limits(input, limits).map_err(|_| INVALID)?;
            if decoder.is_apng().map_err(|_| INVALID)? {
                return Err("animated PNG is unsupported");
            }
            pixels(decoder, remaining)
        }
        Ok(ImageFormat::Jpeg) => {
            let mut decoder = JpegDecoder::new(input).map_err(|_| INVALID)?;
            decoder.set_limits(limits).map_err(|_| INVALID)?;
            pixels(decoder, remaining)
        }
        _ => Err(INVALID),
    }
}

pub(super) fn bind(
    project: &mut ProjectDraft,
    selections: Vec<(SourceId, std::path::PathBuf)>,
) -> io::Result<()> {
    let mut remaining = MAX_INPUT_BYTES;
    for (id, path) in selections {
        let error = |reason: &str| io::Error::other(format!("source[{}]: {reason}", id.0));
        let bytes = read(&path, &mut remaining).map_err(error)?;
        let image =
            decode(&bytes, MAX_BOUND_PIXELS - project.images.pixel_count()).map_err(error)?;
        project.bind_image(id, image).map_err(|_| error(INVALID))?;
        if matches!(
            project.sources[id.0].kind,
            SourceKind::Image {
                linear_alpha: true,
                ..
            }
        ) {
            eprintln!(
                "source[{}]: linear alpha applied with per-layer sampling and 8-bit rounding",
                id.0
            );
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn session_budgets_apply_across_small_files_and_before_pixel_decode() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("pair.png");
        image::save_buffer(&path, &[0, 255], 2, 1, image::ColorType::L8).unwrap();
        let mut remaining = path.metadata().unwrap().len();
        let bytes = read(&path, &mut remaining).unwrap();
        assert_eq!(remaining, 0);
        assert_eq!(read(&path, &mut remaining), Err(TOO_LARGE));
        assert!(decode(&bytes, 1).is_err());
        assert_eq!(
            decode(&bytes, 2).unwrap().pixels(),
            [[0, 0, 0, 255], [255; 4]]
        );
    }

    #[test]
    fn jpeg_orientation_rotates_before_placing_the_layer() {
        let mut bytes = Vec::new();
        image::codecs::jpeg::JpegEncoder::new(&mut bytes)
            .encode(&[0, 255], 2, 1, image::ExtendedColorType::L8)
            .unwrap();
        // APP1 with a little-endian TIFF orientation tag of 6 (90° clockwise).
        let exif=b"\xff\xe1\x00\x22Exif\0\0II\x2a\0\x08\0\0\0\x01\0\x12\x01\x03\0\x01\0\0\0\x06\0\0\0\0\0\0\0";
        bytes.splice(2..2, exif.iter().copied());
        let image = decode(&bytes, 2).unwrap();
        assert_eq!(image.size(), Canvas::new(1, 2).unwrap());
        assert!(image.pixels()[0][0] < image.pixels()[1][0]);
    }
}
