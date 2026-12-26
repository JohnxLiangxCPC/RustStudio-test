use studio_core::scene::Canvas;
use studio_import_obs::{Format, ImportError, draft, draft_with_canvas};

#[test]
fn missing_canvas_requires_confirmation_and_never_uses_migration_metadata() {
    let input = br#"{"sources":[],"migration_resolution":{"x":800,"y":600}}"#;
    let result = draft(input).unwrap();
    assert_eq!(result.format, Format::Legacy);
    assert_eq!(result.project.canvas, None);
    let chosen = Canvas::new(1280, 720);
    assert_eq!(
        draft_with_canvas(input, chosen).unwrap().project.canvas,
        chosen
    );
}

#[test]
fn scene_dimensions_survive_overrides_and_group_sizes_are_local() {
    let input = br#"{
        "version":2, "resolution":{"x":1920,"y":1080},
        "sources":[{"id":"scene","settings":{"custom_size":true,"cx":640,"cy":480}}],
        "groups":[{"id":"group","settings":{"custom_size":true,"cx":20,"cy":30}}]
    }"#;
    let result = draft(input).unwrap();
    assert_eq!(result.format, Format::Relative);
    assert_eq!(result.project.canvas, Canvas::new(1920, 1080));
    let project = draft_with_canvas(input, Canvas::new(720, 1280))
        .unwrap()
        .project;
    assert_eq!(project.canvas, Canvas::new(720, 1280));
    assert_eq!(project.scenes[0].custom_canvas, Canvas::new(640, 480));
    assert_eq!(project.scenes[1].custom_canvas, None);
}

#[test]
fn distinguish_unknown_format_from_malformed_metadata() {
    for (field, expected) in [
        (r#""version":3"#, ImportError::UnsupportedVersion(3)),
        (r#""version":"2""#, ImportError::InvalidVersion),
        (r#""resolution":{"x":10,"y":0}"#, ImportError::InvalidCanvas),
        (
            r#""resolution":{"x":4294967296,"y":1}"#,
            ImportError::InvalidCanvas,
        ),
        (r#""resolution":{"x":1280}"#, ImportError::InvalidCanvas),
    ] {
        assert_eq!(
            draft(format!(r#"{{"sources":[],{field}}}"#).as_bytes()).unwrap_err(),
            expected
        );
    }
    assert_eq!(
        draft(br#"{"sources":[{"id":"scene","settings":{"custom_size":true}}]}"#).unwrap_err(),
        ImportError::InvalidSceneCanvas(0)
    );
}

use studio_core::scene::{Alignment, LayerLayout, Transform};

const LAYOUT: &[u8] = include_bytes!("../../../tests/fixtures/obs-layout.json");

fn placed(layout: LayerLayout) -> Transform {
    let LayerLayout::Placed(value) = layout else {
        panic!("{layout:?}")
    };
    value
}

#[test]
fn relative_position_scale_and_group_precision_use_the_local_canvas() {
    let project = draft(LAYOUT).unwrap().project;
    let logo = placed(project.scenes[0].items[0].layout);
    assert_eq!(logo.position, [420.0, 270.0]);
    assert_eq!(logo.scale, [-0.75, 1.5]);
    assert_eq!(logo.anchor, [Alignment::End; 2]);
    assert_eq!(logo.rotation_degrees, 90.0);
    assert_eq!((logo.crop.left, logo.crop.bottom), (8, 3));
    let group = placed(project.scenes[0].items[1].layout);
    assert_eq!(group.scale, [1.0; 2]);
    assert_eq!(group.position, [960.0, 540.0]);
    let child = placed(project.scenes[1].items[0].layout);
    assert!((child.position[0] - 960.54).abs() < 0.001);
    let resized = draft_with_canvas(LAYOUT, Canvas::new(1280, 720))
        .unwrap()
        .project;
    let logo = placed(resized.scenes[0].items[0].layout);
    assert_eq!(logo.position, [280.0, 180.0]);
    assert_eq!(logo.scale, [-0.5, 1.0]);
}

fn item(field: &str, version: u32) -> Result<LayerLayout, ImportError> {
    let input = format!(
        r#"{{"version":{version},"sources":[{{"id":"scene","settings":{{"items":[{{{field}}}]}}}}]}}"#
    );
    Ok(draft(input.as_bytes())?.project.scenes[0].items[0].layout)
}

#[test]
fn absolute_layout_keeps_fractional_pixels_and_relative_requires_canvas() {
    let fields = r#""pos":{"x":12.125,"y":-3},"pos_rel":{"x":0,"y":0},"scale_rel":{"x":1,"y":1},"scale_ref":{"x":10,"y":10}"#;
    assert_eq!(placed(item(fields, 1).unwrap()).position, [12.125, -3.0]);
    assert_eq!(item(fields, 2).unwrap(), LayerLayout::NeedsCanvas);
}

#[test]
fn reject_malformed_transforms_at_the_original_item_index() {
    for (field, key) in [
        (r#""align":3"#, "align"),
        (r#""crop_top":-1"#, "crop_top"),
        (r#""pos":{"x":4}"#, "pos"),
        (r#""rot":1e100"#, "rot"),
        (r#""pos_rel":{"x":1,"y":2}"#, "scale_rel"),
        (
            r#""pos_rel":{"x":0,"y":0},"scale_rel":{"x":1,"y":1},"scale_ref":{"x":1,"y":0}"#,
            "scale_ref",
        ),
    ] {
        assert_eq!(
            item(field, 2),
            Err(ImportError::InvalidTransform(0, 0, key))
        );
    }
}

#[test]
fn ordinary_layers_round_to_half_pixels_in_custom_scenes() {
    let input = br#"{"version":2,"sources":[
        {"id":"scene","settings":{"custom_size":true,"cx":800,"cy":600,"items":[
            {"name":"logo","pos_rel":{"x":0.002,"y":-0.004},"scale_rel":{"x":1,"y":1},"scale_ref":{"x":1600,"y":1200}}
        ]}},{"id":"image_source","name":"logo"}
    ]}"#;
    let project = draft(input).unwrap().project;
    let layer = placed(project.scenes[0].items[0].layout);
    assert_eq!(layer.position, [400.5, 299.0]);
    assert_eq!(layer.scale, [0.5, 0.5]);
}

#[test]
fn import_each_known_bounds_mode_and_locate_unsupported_modes() {
    use studio_core::scene::BoundsMode::*;
    for (id, mode) in [Stretch, Fit, Fill, Width, Height, ShrinkOnly]
        .iter()
        .enumerate()
    {
        let fields = format!(
            r#""bounds_type":{},"bounds":{{"x":420.5,"y":301}},"bounds_align":6,"bounds_crop":true"#,
            id + 1
        );
        let bounds = placed(item(&fields, 1).unwrap()).bounds.unwrap();
        assert_eq!(bounds.mode, *mode);
        assert_eq!(bounds.size, [420.5, 301.0]);
        assert_eq!(bounds.alignment, [Alignment::End, Alignment::Start]);
        assert!(bounds.clip);
    }
    assert_eq!(
        item(r#""bounds_type":7"#, 2).unwrap(),
        LayerLayout::UnsupportedBounds(7)
    );
    for field in [
        r#""bounds_type":2"#,
        r#""bounds_type":1,"bounds":{"x":0,"y":1}"#,
    ] {
        assert_eq!(
            item(field, 1),
            Err(ImportError::InvalidTransform(0, 0, "bounds"))
        );
    }
}

#[test]
fn relative_bounds_use_height_even_for_landscape_canvases() {
    let input = br#"{"version":2,"sources":[{"id":"scene","settings":{"items":[
        {"bounds_type":3, "bounds_rel":{"x":1.25,"y":0.5}, "bounds":{"x":20,"y":40}}
    ]}}]}"#;
    assert_eq!(
        draft(input).unwrap().project.scenes[0].items[0].layout,
        LayerLayout::NeedsCanvas
    );
    let project = draft_with_canvas(input, Canvas::new(1280, 720))
        .unwrap()
        .project;
    let bounds = placed(project.scenes[0].items[0].layout).bounds.unwrap();
    assert_eq!(bounds.size, [450.0, 180.0]);
    assert_eq!(bounds.alignment, [Alignment::Center; 2]);
}

#[test]
fn imported_rotated_logo_matches_all_four_reference_corners() {
    let project = draft(LAYOUT).unwrap().project;
    let logo = placed(project.scenes[0].items[0].layout);
    // After cropping, a 320 by 180 rectangle flips and scales to 240 by 270.
    // Its bottom-right anchor is (420,270) before the clockwise rotation.
    let quad = logo.quad(Canvas::new(328, 183).unwrap()).unwrap();
    let expected = [[690., 510.], [690., 270.], [420., 270.], [420., 510.]];
    for ([x, y], [ex, ey]) in quad.corners.into_iter().zip(expected) {
        assert!((x - ex).hypot(y - ey) <= 1.0);
    }
}
