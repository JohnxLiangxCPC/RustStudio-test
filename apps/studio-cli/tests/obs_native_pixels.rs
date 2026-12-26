//! Raw BGRA frames from libobs 30.2.3.1-3 and 31.0.3 on Linux llvmpipe.
//! See benches/obs_render.c and docs/obs-compatibility.md for provenance.
use std::{path::Path, process::Command};

fn compare(collection: &str, reference: &str, scaled: bool) -> image::RgbaImage {
    compare_filter(collection, reference, scaled, None)
}

fn compare_filter(
    collection: &str,
    reference: &str,
    scaled: bool,
    filter: Option<&str>,
) -> image::RgbaImage {
    let fixtures = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/fixtures/obs-render");
    let dir = tempfile::tempdir().unwrap();
    let output = dir.path().join("actual.png");
    let source = fixtures.join(collection);
    let mut command = Command::new(env!("CARGO_BIN_EXE_studio-cli"));
    command.arg("preview-obs");
    let partial = matches!(reference, "blends-alpha.png" | "contrast-alpha.png");
    let contrast = matches!(reference, "contrast.png" | "contrast-alpha.png");
    let mode = if partial || contrast {
        let mut data: serde_json::Value =
            serde_json::from_slice(&std::fs::read(&source).unwrap()).unwrap();
        if partial {
            data["sources"][2]["settings"]["color"] = 0x40603010u32.into();
        }
        if contrast {
            let items = data["sources"][0]["settings"]["items"]
                .as_array_mut()
                .unwrap();
            assert_eq!(items.len(), 19);
            for (index, item) in items[1..].iter_mut().enumerate() {
                item["blend_type"] = ["multiply", "lighten", "darken"][index % 3].into();
            }
        }
        let copy = dir.path().join("partial.json");
        std::fs::write(&copy, serde_json::to_vec(&data).unwrap()).unwrap();
        command.arg(copy).arg("0").arg(&output);
        if contrast { "contrast" } else { "blends" }
    } else if let Some(filter) = filter {
        // Preserve both releases' original placements. Filter only the
        // ten image placements and use a private copy for this invocation.
        let mut data: serde_json::Value =
            serde_json::from_slice(&std::fs::read(&source).unwrap()).unwrap();
        let items = data["sources"][0]["settings"]["items"]
            .as_array_mut()
            .unwrap();
        assert_eq!(items.len(), 11);
        for item in &mut items[1..] {
            item["scale_filter"] = filter.into();
        }
        let copy = dir.path().join("filtered.json");
        std::fs::write(&copy, serde_json::to_vec(&data).unwrap()).unwrap();
        command.arg(copy).arg("0").arg(&output);
        for index in ["2", "3"] {
            command
                .args(["--image", index])
                .arg(fixtures.join("fine.png"));
        }
        filter
    } else {
        command
            .arg(source)
            .arg("0")
            .arg(&output)
            .arg("--asset-root")
            .arg(&fixtures)
            .arg("--use-matches");
        collection.trim_end_matches(".json")
    };
    let result = command.output().unwrap();
    assert!(
        result.status.success(),
        "{:?}",
        String::from_utf8_lossy(&result.stderr)
    );
    let warnings = String::from_utf8_lossy(&result.stderr);
    for (reason, expected) in [
        (
            "AdditiveBlending",
            matches!(mode, "blends" | "blend-images"),
        ),
        ("ScreenBlending", matches!(mode, "blends" | "blend-images")),
        ("MultiplyBlending", contrast),
        ("LightenBlending", contrast),
        ("DarkenBlending", contrast),
        ("PointSampling", mode == "point"),
        (
            "BilinearSampling",
            matches!(mode, "bilinear" | "bicubic" | "lanczos" | "area"),
        ),
        ("BicubicSampling", mode == "bicubic"),
        ("LanczosSampling", mode == "lanczos"),
        ("AreaSampling", mode == "area"),
    ] {
        assert_eq!(
            warnings.matches(reason).count(),
            usize::from(expected),
            "{reference}: {warnings}"
        );
    }
    let actual = image::open(output).unwrap().into_rgba8();
    let expected = image::open(fixtures.join(reference)).unwrap().into_rgba8();
    assert_eq!(expected.dimensions(), (256, 208));
    assert_eq!(actual.dimensions(), expected.dimensions());
    let background = if partial {
        [4, 21, 48, 64]
    } else {
        [16, 48, 96, 255]
    };
    for (x, y, pixel) in actual.enumerate_pixels() {
        let mut pixel = *pixel;
        if partial || contrast {
            let alpha = f64::from(pixel[3]) / 255.;
            for c in &mut pixel.0[..3] {
                let value = f64::from(*c) / 255.;
                let linear = if value <= 0.04045 {
                    value / 12.92
                } else {
                    ((value + 0.055) / 1.055).powf(2.4)
                } * alpha;
                let code = if linear <= 0.0031308 {
                    12.92 * linear
                } else {
                    1.055 * linear.powf(1. / 2.4) - 0.055
                };
                *c = (code * 255.).round() as u8;
            }
        }
        let native = expected.get_pixel(x, y);
        if mode == "blend-images" {
            // A source alpha of 1/255 can round to the backdrop even
            // without scaling. Verify the projected rectangles independently.
            let inside = matches!(
                (x % 128, y),
                (16..112, 8..40) | (24..112, 56..80) | (4..124, 96..144) | (8..68, 160..184)
            );
            if !inside {
                assert_eq!(native.0, background);
                assert_eq!(pixel.0, background, "outside at {x},{y}");
            }
        } else if scaled {
            // An interpolated alpha near zero may round to the background.
            // Check all pixels outside the measured rectangles exactly.
            let inside = matches!(
                (x % 128, y),
                (4..124, 4..52)
                    | (8..68, 60..84)
                    | (10..120, 92..134)
                    | (8..104, 144..176)
                    | (8..56, 184..200)
            );
            if !inside {
                assert_eq!(native.0, background);
                assert_eq!(pixel.0, background, "outside at {x},{y}");
            }
        } else {
            assert_eq!(
                pixel.0 == background,
                native.0 == background,
                "coverage at {x},{y}"
            );
        }
        assert_eq!(pixel[3], native[3], "alpha at {x},{y}");
        for c in 0..3 {
            assert!(
                pixel[c].abs_diff(native[c]) <= 1,
                "{reference} RGB at {x},{y} was {pixel:?}, expected {native:?}"
            );
        }
    }
    expected
}

#[test]
fn both_alpha_modes_match_linux_reference_at_every_placement() {
    let expected = compare("sample.json", "reference.png", false);
    // Both halves use the same source pixels with different premultiplication.
    assert_eq!(expected.get_pixel(64, 8).0, [129, 32, 69, 255]);
    assert_eq!(expected.get_pixel(192, 8).0, [188, 32, 69, 255]);
}

#[test]
fn three_solid_revisions_match_direct_and_nested_native_layers() {
    let expected = compare("solids.json", "solids.png", false);
    for x in [8, 48, 88] {
        assert_eq!(expected.get_pixel(x, 88).0, [29, 98, 176, 255]);
        assert_eq!(expected.get_pixel(x + 128, 88).0, [28, 99, 175, 255]);
    }
}

#[test]
fn group_uses_fitted_boxes_to_center_the_shared_source() {
    let native = compare("bounded.json", "bounded.png", false);
    // Group box 208 x 96 centered at (128, 104). Child boxes are 64,
    // 64 and 96 high, but all visible strips are only 32 pixels high.
    for (x, y) in [(24, 72), (96, 72), (168, 88)] {
        assert_eq!(native.get_pixel(x, y - 1).0, [16, 48, 96, 255]);
        assert_eq!(native.get_pixel(x, y).0, [37, 128, 224, 255]);
        assert_eq!(native.get_pixel(x + 63, y + 31).0, [37, 128, 224, 255]);
        assert_eq!(native.get_pixel(x + 63, y + 32).0, [16, 48, 96, 255]);
    }
}

#[test]
fn point_and_default_sampling_match_both_linux_releases() {
    compare("point.json", "point.png", false);
}

#[test]
fn scaled_cropped_and_subpixel_layers_match_each_linux_release() {
    compare("scaled30.json", "scaled30.png", true);
    compare("scaled31.json", "scaled31.png", true);
}

#[test]
fn bilinear_reduction_and_mirrored_crops_match_both_linux_releases() {
    compare("bilinear.json", "bilinear.png", false);
}

#[test]
fn mixed_bicubic_mirrored_and_default_placements_match_both_linux_releases() {
    compare("bicubic.json", "bicubic.png", false);
}

#[test]
fn lanczos_and_area_match_mixed_placements() {
    compare("lanczos.json", "lanczos.png", false);
    compare("area.json", "area.png", false);
}

#[test]
fn explicit_filters_match_all_native_placements_for_each_linux_version() {
    for version in ["30", "31"] {
        for filter in ["bilinear", "bicubic", "lanczos", "area"] {
            compare_filter(
                &format!("scaled{version}.json"),
                &format!("{filter}{version}.png"),
                true,
                Some(filter),
            );
        }
    }
}

#[test]
fn additive_and_screen_preserve_native_alpha_and_cropped_child_color() {
    compare("blends.json", "blends.png", false);
    let partial = compare("blends.json", "blends-alpha.png", false);
    for x in [8, 136] {
        assert_eq!(partial.get_pixel(x, 88)[3], 160);
        assert_eq!(partial.get_pixel(x + 40, 88)[3], 192);
        assert_eq!(partial.get_pixel(x + 80, 88)[3], 160);
    }
}

#[test]
fn additive_and_screen_match_mirrored_and_scaled_images_in_both_alpha_modes() {
    let native = compare("blend-images.json", "blend-images.png", false);
    for y in [8, 56, 96, 160] {
        assert_ne!(native.get_pixel(56, y), native.get_pixel(184, y));
    }
}

#[test]
fn multiply_lighten_and_darken_match_both_linux_versions_including_child_gaps() {
    for (file, backdrop) in [("contrast.png", 255), ("contrast-alpha.png", 64)] {
        let native = compare("blends.json", file, false);
        for x in [8, 136] {
            assert_eq!(native.get_pixel(x, 88)[3], backdrop);
            assert_eq!(native.get_pixel(x + 40, 88)[3], backdrop.max(128));
            assert_eq!(native.get_pixel(x + 80, 88)[3], backdrop.min(128));
        }
        assert_eq!(native.get_pixel(88, 42)[3], backdrop);
        assert_eq!(native.get_pixel(216, 42).0, [0; 4]);
    }
}
