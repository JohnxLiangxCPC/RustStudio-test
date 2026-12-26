use studio_core::scene::{
    Alignment::*, Bounds, BoundsMode::*, Canvas, Crop, GeometryError, Transform,
};

fn layer() -> Transform {
    Transform {
        bounds: None,
        crop: Crop::default(),
        rotation_degrees: 0.0,
        position: [0.0; 2],
        anchor: [Start; 2],
        scale: [1.0; 2],
    }
}

#[test]
fn cropped_and_rotated_center_stays_fixed() {
    let mut t = layer();
    t.position = [100.0, 80.0];
    t.rotation_degrees = 90.0;
    t.anchor = [Center; 2];
    t.crop.left = 20;
    t.crop.bottom = 10;
    let quad = t.quad(Canvas::new(100, 50).unwrap()).unwrap();
    assert_eq!(
        quad.corners,
        [[120., 40.], [120., 120.], [80., 120.], [80., 40.]]
    );
    assert_eq!(quad.uv, [[0.2, 0.], [1., 0.8]]);
}

#[test]
fn each_box_mode_places_wide_content_in_a_square() {
    let mut t = layer();
    t.anchor = [Center; 2];
    for (mode, half) in [
        (Stretch, [50., 50.]),
        (Fit, [50., 25.]),
        (Fill, [100., 50.]),
        (Width, [50., 25.]),
        (Height, [100., 50.]),
        (ShrinkOnly, [40., 20.]),
    ] {
        t.bounds = Some(Bounds {
            mode,
            size: [100.; 2],
            alignment: [Center; 2],
            clip: false,
        });
        let quad = t.quad(Canvas::new(80, 40).unwrap()).unwrap();
        assert_eq!(quad.corners[0], half.map(|v| -v), "{mode:?}");
        assert_eq!(quad.corners[2], half, "{mode:?}");
        assert_eq!(quad.uv, [[0., 0.], [1., 1.]]);
    }
}

#[test]
fn clipping_mirrored_content_selects_the_opposite_texture_edge() {
    let mut t = layer();
    t.bounds = Some(Bounds {
        mode: Fill,
        size: [100.; 2],
        alignment: [Start; 2],
        clip: true,
    });
    let size = Canvas::new(200, 100).unwrap();
    assert_eq!(t.quad(size).unwrap().uv, [[0., 0.], [0.5, 1.]]);
    t.scale[0] = -1.;
    let flipped = t.quad(size).unwrap();
    assert_eq!(flipped.uv, [[0.5, 0.], [1., 1.]]);
    assert_eq!(
        flipped.corners,
        [[100., 0.], [0., 0.], [0., 100.], [100., 100.]]
    );
}

#[test]
fn empty_crops_invalid_scales_and_overflow_do_not_reach_rendering() {
    use GeometryError::*;
    let size = Canvas::new(640, 480).unwrap();
    let mut t = layer();
    t.crop.left = u32::MAX;
    t.crop.right = 1;
    assert_eq!(t.quad(size), Err(EmptyCrop));
    t.crop = Crop::default();
    t.scale = [0., 1.];
    assert_eq!(t.quad(size), Err(Degenerate));
    t.scale = [f32::MAX, 1.];
    assert_eq!(t.quad(size), Err(NonFinite));
    t.scale = [1.; 2];
    t.rotation_degrees = f32::NAN;
    assert_eq!(t.quad(size), Err(NonFinite));
    t.bounds = Some(Bounds {
        mode: Fit,
        size: [0., 1.],
        alignment: [Start; 2],
        clip: false,
    });
    assert_eq!(t.quad(size), Err(InvalidBounds));
}

#[test]
fn clip_rounds_each_source_edge_before_scaling() {
    let mut t = layer();
    t.crop = Crop {
        left: 5,
        top: 7,
        right: 9,
        bottom: 3,
    };
    t.bounds = Some(Bounds {
        mode: Fill,
        size: [250., 187.],
        alignment: [Center; 2],
        clip: true,
    });
    let quad = t.quad(Canvas::new(137, 83).unwrap()).unwrap();
    // The 123-pixel cropped input loses 13 texels at each edge.
    assert_eq!(quad.uv, [[18. / 137., 7. / 83.], [115. / 137., 80. / 83.]]);
    assert!((quad.corners[1][0] - 97. * 187. / 73.).abs() < 0.001);
    t.scale[0] = -1.;
    t.bounds.as_mut().unwrap().alignment[0] = Start;
    let flipped = t.quad(Canvas::new(137, 83).unwrap()).unwrap();
    assert_eq!(
        flipped.uv,
        [[30. / 137., 7. / 83.], [128. / 137., 80. / 83.]]
    );
    assert_eq!(flipped.corners[0], [250., 0.]);
}

#[test]
fn bounds_crop_cannot_leave_less_than_one_source_pixel() {
    let mut t = layer();
    t.bounds = Some(Bounds {
        mode: Height,
        size: [1., 500.],
        alignment: [Center; 2],
        clip: true,
    });
    assert_eq!(
        t.quad(Canvas::new(4, 4).unwrap()),
        Err(GeometryError::EmptyCrop)
    );
}
