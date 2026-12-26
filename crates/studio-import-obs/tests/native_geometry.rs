//! Geometry measured with libobs 30.2.3 and 31.0.3 on Linux.
//! See docs/obs-compatibility.md for the capture setup and column meanings.
use serde_json::{Value, json};
use studio_core::scene::LayerQuad;
use studio_import_obs::draft;

fn import_quad(row: &Value) -> LayerQuad {
    let source = json!({
        "name":"solid","id":"color_source","versioned_id":"color_source_v3",
        "settings":{"width":137,"height":83}
    });
    let layer = json!({
        "name":"solid", "pos":{"x":960,"y":540}, "rot":row["rot"],
        "scale":{"x":row["scale"][0],"y":row["scale"][1]},
        "crop_left":5, "crop_right":9, "crop_top":7, "crop_bottom":3,
        "align":row["align"], "bounds_align":row["bounds_align"],
        "bounds_type":row["bounds_type"], "bounds_crop":row.get("pixels").is_some(),
        "bounds":{"x":row["bounds"][0],"y":row["bounds"][1]}
    });
    let collection = json!({
        "version":1,"resolution":{"x":1920,"y":1080},
        "sources":[source,{"id":"scene","settings":{"items":[layer]}}]
    });
    let project = draft(&serde_json::to_vec(&collection).unwrap())
        .unwrap()
        .project;
    let item = &project.scenes[0].items[0];
    project
        .local_quad(item)
        .unwrap()
        .expect("known solid geometry")
}

fn check_corners(quad: LayerQuad, row: &Value, width: f64, height: f64) {
    let [tx, ty, xx, xy, yx, yy]: [f64; 6] = serde_json::from_value(row["draw"].clone()).unwrap();
    let texture = [[0., 0.], [width, 0.], [width, height], [0., height]];
    for ([x, y], [u, v]) in quad.corners.into_iter().zip(texture) {
        let dx = f64::from(x) - (tx + xx * u + yx * v);
        let dy = f64::from(y) - (ty + xy * u + yy * v);
        assert!(
            dx.hypot(dy) <= 1.,
            "corner ({x}, {y}) differs by ({dx}, {dy}) in {row}"
        );
    }
}

#[test]
fn compare_source_ordered_corners_with_two_native_draw_matrices() {
    let rows: Vec<Value> =
        serde_json::from_str(include_str!("../../../tests/fixtures/obs-geometry.json")).unwrap();
    assert_eq!(rows.len(), 14);
    for row in &rows {
        // 137×83 input after manual crop. No bounds clipping in these cases.
        check_corners(import_quad(row), row, 123., 73.);
    }
}

#[test]
fn compare_clipped_corners_with_native_raster_coverage() {
    let rows: Vec<Value> = serde_json::from_str(include_str!(
        "../../../tests/fixtures/obs-geometry-clipped.json"
    ))
    .unwrap();
    assert_eq!(rows.len(), 13);
    for row in &rows {
        let [left, top, right, bottom]: [f64; 4] =
            serde_json::from_value(row["pixels"].clone()).unwrap();
        let [_, _, xx, xy, yx, yy]: [f64; 6] = serde_json::from_value(row["draw"].clone()).unwrap();
        // These axis-aligned cases have >2 canvas pixels per source pixel.
        // The two raster edges therefore identify a unique integer texel count.
        let (w, h) = if xx.abs() > xy.abs() {
            (right - left, bottom - top)
        } else {
            (bottom - top, right - left)
        };
        let (sx, sy) = (xx.hypot(xy), yx.hypot(yy));
        assert!(sx > 2. && sy > 2.);
        let (width, height) = ((w / sx).round(), (h / sy).round());
        let quad = import_quad(row);
        check_corners(quad, row, width, height);
        for (axis, size, count) in [(0, 137., width), (1, 83., height)] {
            let sampled = f64::from(quad.uv[1][axis] - quad.uv[0][axis]) * size;
            assert!((sampled - count).abs() < 0.001, "{row}");
        }
    }
}
