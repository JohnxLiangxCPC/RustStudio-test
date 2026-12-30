use studio_core::scene::*;

fn placement(id: usize, source: usize, x: f32) -> SceneItem {
    SceneItem {
        opacity: 255,
        blend: BlendMode::Normal,
        sampling: Sampling::default(),
        id: SceneItemId(id),
        source: Some(SourceId(source)),
        visible: true,
        locked: false,
        layout: LayerLayout::Placed(Transform {
            position: [x, 0.],
            scale: [1.; 2],
            rotation_degrees: 0.,
            anchor: [Alignment::Start; 2],
            crop: Crop::default(),
            bounds: None,
        }),
    }
}

fn project(n: usize) -> ProjectDraft {
    let mut project = ProjectDraft {
        canvas: Canvas::new(100, 75),
        order: vec![SceneId(0)],
        ..Default::default()
    };
    for i in 0..n {
        project.sources.push(DraftSource {
            name: None,
            kind: SourceKind::Scene(SceneId(i)),
        });
        project.scenes.push(SceneDraft {
            custom_canvas: None,
            name: String::new(),
            source: SourceId(i),
            items: vec![placement(i, i + 1, 0.)],
        });
    }
    project.sources.push(DraftSource {
        name: None,
        kind: SourceKind::Color(SolidColor {
            size: Canvas::new(20, 10).unwrap(),
            rgba: [1, 2, 3, 175],
        }),
    });
    project
}

#[test]
fn shared_pass_keeps_separate_placements_in_user_order() {
    let mut project = project(2);
    project.order.insert(0, SceneId(1));
    project.scenes[1].custom_canvas = Canvas::new(25, 12);
    let parent = &mut project.scenes[0];
    parent.items[0].locked = true;
    parent.items.push(placement(2, 2, 5.));
    parent.items.push(placement(3, 1, 40.));
    parent.items.push(placement(4, 2, 0.));
    parent.items[3].visible = false;
    let plan = project.render_plan(1).unwrap();
    assert_eq!(plan.passes().len(), 2);
    assert_eq!(plan.passes()[0].scene, SceneId(1));
    let commands = &plan.root().commands;
    assert_eq!(
        commands.iter().map(|c| c.item.0).collect::<Vec<_>>(),
        [0, 2, 3]
    );
    for (index, x) in [(0, 0.), (2, 40.)] {
        let DrawKind::Nested { pass, quad } = commands[index].kind else {
            panic!()
        };
        assert_eq!(pass, 0);
        assert_eq!(quad.corners[2], [x + 25., 12.]);
    }
    assert!(matches!(
        commands[1].kind,
        DrawKind::Solid {
            rgba: [1, 2, 3, 175],
            ..
        }
    ));
    assert_eq!(project.render_plan(0).unwrap().passes().len(), 1);
}

#[test]
fn explicit_placeholders_keep_unresolved_layers_in_position() {
    let mut project = project(1);
    project.sources.push(DraftSource {
        name: None,
        kind: SourceKind::UnboundDevice,
    });
    let items = &mut project.scenes[0].items;
    items[0].source = None;
    items.push(placement(1, 2, 0.));
    items.push(placement(2, 1, 0.));
    items[2].layout = LayerLayout::UnsupportedBounds(77);
    items.push(placement(3, 1, 0.));
    if let LayerLayout::Placed(t) = &mut items[3].layout {
        t.crop.bottom = 10;
    }
    let plan = project.render_plan(0).unwrap();
    for (command, reason) in plan.root().commands.iter().zip([
        Placeholder::MissingSource,
        Placeholder::UnsupportedSource,
        Placeholder::UnsupportedBounds(77),
        Placeholder::Geometry(GeometryError::EmptyCrop),
    ]) {
        assert_eq!(command.kind, DrawKind::Placeholder(reason));
    }
    assert_eq!(plan.root().commands.len(), 4);
}

#[test]
fn reject_bad_roots_and_visible_cycles_without_following_hidden_branches() {
    let mut project = project(2);
    project.scenes[1].items[0].source = Some(SourceId(0));
    assert_eq!(
        project.render_plan(0).unwrap_err(),
        PlanError::Cycle(SceneId(0))
    );
    project.scenes[0].items[0].visible = false;
    assert!(project.render_plan(0).unwrap().root().commands.is_empty());
    project.canvas = None;
    assert_eq!(
        project.render_plan(0).unwrap_err(),
        PlanError::CanvasRequired
    );
    assert_eq!(
        project.render_plan(1).unwrap_err(),
        PlanError::InvalidPosition(1)
    );
    project.order[0] = SceneId(10);
    assert_eq!(
        project.render_plan(0).unwrap_err(),
        PlanError::InvalidScene(SceneId(10))
    );
}

#[test]
fn limit_deep_or_exponential_reuse_even_with_a_cached_first_branch() {
    assert_eq!(
        project(MAX_PLAN_DEPTH)
            .render_plan(0)
            .unwrap()
            .passes()
            .len(),
        MAX_PLAN_DEPTH
    );
    let mut deep = project(MAX_PLAN_DEPTH + 1);
    deep.scenes[0].items.insert(0, placement(100, 2, 0.));
    assert_eq!(deep.render_plan(0).unwrap_err(), PlanError::DepthLimit);
    let mut shared = project(20);
    for (i, scene) in shared.scenes.iter_mut().enumerate() {
        scene.items.push(placement(100 + i, i + 1, 0.));
    }
    assert_eq!(shared.render_plan(0).unwrap_err(), PlanError::LayerLimit);
}

#[test]
fn nested_group_extents_include_hidden_layers_without_drawing_them() {
    let mut project = project(3);
    for i in [1, 2] {
        project.sources[i].kind = SourceKind::Group(SceneId(i));
    }
    let mut hidden = placement(5, 3, 12.5);
    hidden.visible = false;
    project.scenes[2].items.push(hidden);
    let plan = project.render_plan(0).unwrap();
    assert_eq!(plan.passes().len(), 3);
    for pass in &plan.passes()[..2] {
        assert_eq!(pass.commands.len(), 1);
        assert_eq!(pass.canvas, Canvas::new(33, 10).unwrap());
    }
    let DrawKind::Nested { quad, .. } = plan.root().commands[0].kind else {
        panic!()
    };
    assert_eq!(quad.corners[2], [33., 10.]);
}

#[test]
fn unresolved_or_off_origin_group_geometry_stays_a_placeholder() {
    let mut project = project(2);
    project.sources[1].kind = SourceKind::Group(SceneId(1));
    project.scenes[1].items[0] = placement(1, 2, 1.);
    for unknown in [false, true] {
        if unknown {
            project.scenes[1].items[0].source = None;
        }
        let plan = project.render_plan(0).unwrap();
        assert_eq!(plan.passes().len(), 1);
        assert_eq!(
            plan.root().commands[0].kind,
            DrawKind::Placeholder(Placeholder::UnknownSize)
        );
    }
}

fn solid(width: u32, height: u32, rgba: [u8; 4]) -> DraftSource {
    DraftSource {
        name: None,
        kind: SourceKind::Color(SolidColor {
            size: Canvas::new(width, height).unwrap(),
            rgba,
        }),
    }
}

#[test]
fn blend_straight_alpha_back_to_front_and_clip_to_canvas() {
    let mut p = project(1);
    p.canvas = Canvas::new(4, 1);
    p.sources[1] = solid(3, 1, [0, 0, 255, 128]);
    p.sources.push(solid(2, 1, [255, 0, 0, 128]));
    p.scenes[0].items = vec![placement(0, 1, -1.), placement(1, 2, 1.)];
    let frame = p.render_plan(0).unwrap().render_reference().unwrap();
    assert_eq!(
        frame.pixels,
        [
            [0, 0, 255, 128],
            [170, 0, 85, 192],
            [255, 0, 0, 128],
            [0; 4]
        ]
    );
}

#[test]
fn nested_placements_sample_independent_crops_flips_and_rotation() {
    let mut p = project(2);
    let red = [255, 0, 0, 255];
    let blue = [0, 0, 255, 255];
    p.canvas = Canvas::new(5, 2);
    p.sources[2] = solid(1, 1, red);
    p.sources.push(solid(1, 1, blue));
    p.scenes[1].custom_canvas = Canvas::new(2, 1);
    p.scenes[1].items.push(placement(2, 3, 1.));
    let mut flipped = placement(3, 1, 4.);
    if let LayerLayout::Placed(t) = &mut flipped.layout {
        t.scale[0] = -1.;
    }
    let mut rotated = placement(4, 1, 5.);
    if let LayerLayout::Placed(t) = &mut rotated.layout {
        t.rotation_degrees = 90.;
    }
    let mut cropped = placement(5, 1, 0.);
    if let LayerLayout::Placed(t) = &mut cropped.layout {
        t.position[1] = 1.;
        t.crop.left = 1;
        t.scale[0] = 2.;
    }
    p.scenes[0].items.extend([flipped, rotated, cropped]);
    let frame = p.render_plan(0).unwrap().render_reference().unwrap();
    assert_eq!(
        frame.pixels,
        [red, blue, blue, red, red, blue, blue, [0; 4], [0; 4], blue]
    );
}

#[test]
fn reference_rejects_placeholders_and_excessive_surfaces_or_work() {
    let mut p = project(1);
    p.scenes[0].items[0].source = None;
    let render = |p: &ProjectDraft| p.render_plan(0).unwrap().render_reference().unwrap_err();
    assert_eq!(
        render(&p),
        ReferenceError::Unresolved(SceneItemId(0), Placeholder::MissingSource)
    );
    p.canvas = Canvas::new(u32::MAX, u32::MAX);
    assert_eq!(render(&p), ReferenceError::PixelLimit);
    p.canvas = Canvas::new(4096, 4096);
    p.sources[1] = solid(4096, 4096, [255; 4]);
    p.scenes[0].items = (0..5).map(|n| placement(n, 1, 0.)).collect();
    assert_eq!(render(&p), ReferenceError::SampleLimit);
    let mut nested = project(2);
    nested.canvas = Canvas::new(3000, 3000);
    assert_eq!(render(&nested), ReferenceError::PixelLimit);
}

#[test]
fn shared_image_snapshot_samples_independent_crops_and_alpha() {
    let mut p = project(1);
    p.canvas = Canvas::new(4, 1);
    let id = SourceId(1);
    p.sources[1].kind = SourceKind::Image {
        hint: ImageHint::Missing,
        linear_alpha: false,
    };
    p.sources.push(solid(4, 1, [0, 0, 255, 255]));
    let mut flip = placement(2, 1, 4.);
    if let LayerLayout::Placed(t) = &mut flip.layout {
        t.scale[0] = -1.;
        t.crop.left = 1;
    }
    p.scenes[0].items = vec![placement(0, 2, 0.), placement(1, 1, 0.), flip];
    let layer = &p.scenes[0].items[1];
    assert_eq!(p.local_quad(layer), Ok(None));
    let red = [255, 0, 0, 128];
    let green = [0, 255, 0, 255];
    let image =
        StaticImage::new(Canvas::new(3, 1).unwrap(), vec![red, green, [255, 0, 0, 0]]).unwrap();
    p.bind_image(id, image).unwrap();
    let plan = p.render_plan(0).unwrap();
    let original = p.unbind_image(id).unwrap();
    for command in &plan.root().commands[1..] {
        let DrawKind::Image { image, .. } = &command.kind else {
            panic!()
        };
        assert_eq!(image.pixels().as_ptr(), original.pixels().as_ptr());
    }
    assert_eq!(
        p.render_plan(0).unwrap().render_reference(),
        Err(ReferenceError::Unresolved(
            SceneItemId(1),
            Placeholder::UnknownSize
        ))
    );
    assert_eq!(
        plan.render_reference().unwrap().pixels,
        [[128, 0, 127, 255], green, [0, 0, 255, 255], green]
    );
}

#[test]
fn normalized_group_uses_bound_image_dimensions() {
    let mut p = project(2);
    p.sources[1].kind = SourceKind::Group(SceneId(1));
    p.sources[2].kind = SourceKind::Image {
        hint: ImageHint::Missing,
        linear_alpha: false,
    };
    assert_eq!(p.render_plan(0).unwrap().passes().len(), 1);
    let size = Canvas::new(1, 2).unwrap();
    p.bind_image(
        SourceId(2),
        StaticImage::new(size, vec![[255; 4], [42; 4]]).unwrap(),
    )
    .unwrap();
    let plan = p.render_plan(0).unwrap();
    assert_eq!(plan.passes()[0].canvas, size);
    assert_eq!(plan.render_reference().unwrap().pixels[100], [42; 4]);
}

#[test]
fn srgb_blends_each_image_mode_once_across_nested_passes() {
    for (linear_alpha, red) in [(false, 128), (true, 188)] {
        let mut p = project(2);
        p.canvas = Canvas::new(1, 1);
        p.sources[2].kind = SourceKind::Image {
            hint: ImageHint::Missing,
            linear_alpha,
        };
        p.sources.push(solid(1, 1, [0, 0, 255, 255]));
        p.scenes[0].items.insert(0, placement(3, 3, 0.));
        p.bind_image(
            SourceId(2),
            StaticImage::new(p.canvas.unwrap(), vec![[255, 0, 0, 128]]).unwrap(),
        )
        .unwrap();
        let plan = p.render_plan(0).unwrap();
        assert_eq!(
            plan.render_reference().unwrap().pixels,
            [[128, 0, 127, 255]]
        );
        let nested = plan.render_srgb_reference().unwrap().pixels[0];
        assert!(nested[0].abs_diff(red) <= 1);
        assert_eq!(&nested[1..], &[0, 187, 255]);
        p.scenes[0].items[1] = placement(4, 2, 0.);
        let direct = p
            .render_plan(0)
            .unwrap()
            .render_srgb_reference()
            .unwrap()
            .pixels[0];
        assert_eq!(direct, [red, 0, 187, 255]);
    }
}

#[test]
fn point_sampling_is_local_to_each_image_or_child_placement() {
    for depth in [1, 2] {
        let mut p = project(depth);
        p.canvas = Canvas::new(8, 1);
        if depth == 2 {
            p.scenes[1].custom_canvas = Canvas::new(2, 1);
        }
        p.sources[depth].kind = SourceKind::Image {
            hint: ImageHint::Missing,
            linear_alpha: true,
        };
        let image = StaticImage::new(
            Canvas::new(2, 1).unwrap(),
            vec![[255, 0, 0, 128], [0, 255, 0, 255]],
        )
        .unwrap();
        p.bind_image(SourceId(depth), image).unwrap();
        p.sources.push(solid(8, 1, [0, 0, 255, 255]));
        let mut layers = vec![placement(2, depth + 1, 0.)];
        for (i, sampling) in [Sampling::Point, Sampling::Bilinear]
            .into_iter()
            .enumerate()
        {
            let mut layer = placement(3 + i, 1, 4. * i as f32);
            layer.sampling = sampling;
            if let LayerLayout::Placed(t) = &mut layer.layout {
                t.scale[0] = 2.;
            }
            layers.push(layer);
        }
        p.scenes[0].items = layers;
        let plan = p.render_plan(0).unwrap();
        assert_eq!(plan.passes().len(), depth);
        let pixels = plan.render_srgb_reference().unwrap().pixels;
        let red_over_blue = [188, 0, 187, 255];
        let green = [0, 255, 0, 255];
        assert_eq!(pixels[..4], [red_over_blue, red_over_blue, green, green]);
        assert_eq!(pixels[4], red_over_blue);
        assert_eq!(pixels[7], green);
        assert!(pixels[5][1] > 0 && pixels[5][1] < pixels[6][1] && pixels[6][1] < 255);
        let legacy = plan.render_reference().unwrap().pixels;
        assert_eq!(legacy[..4], legacy[4..]);
    }
}

#[test]
fn eight_samples_average_visible_texels_before_compositing() {
    let mut p = project(1);
    p.canvas = Canvas::new(1, 1);
    p.sources[1].kind = SourceKind::Image {
        hint: ImageHint::Missing,
        linear_alpha: true,
    };
    // One tap at the center of each kept texel. Ignore both red margins
    // and all RGB in the transparent half, even when reflected.
    let mut pixels = vec![[255, 0, 0, 255]; 16];
    pixels[4..8].fill([0, 255, 0, 128]);
    pixels[8..12].fill([0, 0, 255, 0]);
    p.bind_image(
        SourceId(1),
        StaticImage::new(Canvas::new(16, 1).unwrap(), pixels).unwrap(),
    )
    .unwrap();
    for scale in [0.125, -0.125] {
        let layer = &mut p.scenes[0].items[0];
        layer.sampling = Sampling::Bilinear8;
        let LayerLayout::Placed(t) = &mut layer.layout else {
            unreachable!()
        };
        t.crop.left = 4;
        t.crop.right = 4;
        t.scale[0] = scale;
        t.position[0] = if scale < 0. { 1. } else { 0. };
        let plan = p.render_plan(0).unwrap();
        assert_eq!(
            plan.render_srgb_reference().unwrap().pixels,
            [[0, 255, 0, 64]]
        );
        assert_eq!(plan.render_reference().unwrap().pixels, [[0; 4]]);
    }
}

#[test]
fn supersampling_charges_each_nested_tap_before_allocating() {
    let mut p = project(2);
    p.canvas = Canvas::new(2048, 2048);
    p.scenes[0].items = (0..3)
        .map(|i| {
            let mut layer = placement(i, 1, 0.);
            layer.sampling = Sampling::Bilinear8;
            layer
        })
        .collect();
    assert_eq!(
        p.render_plan(0).unwrap().render_srgb_reference(),
        Err(ReferenceError::SampleLimit)
    );
}

#[test]
fn adaptive_filter_uses_signed_scale_after_crop_and_bounds() {
    let mut p = project(2);
    p.scenes[1].custom_canvas = Canvas::new(20, 10);
    for (scale, bounds, expected) in [
        ([0.5, 0.5], None, Sampling::Bilinear),
        ([1., 0.49999], None, Sampling::Bilinear8),
        ([-2., 1.], None, Sampling::Bilinear8),
        ([1., -2.], None, Sampling::Bilinear8),
        ([0.1, 1.], Some([8., 5.]), Sampling::Bilinear),
        ([2., 2.], Some([7., 5.]), Sampling::Bilinear8),
        ([-2., 2.], Some([16., 10.]), Sampling::Bilinear8),
    ] {
        let item = &mut p.scenes[0].items[0];
        item.sampling = Sampling::AdaptiveBilinear;
        let LayerLayout::Placed(t) = &mut item.layout else {
            unreachable!()
        };
        t.scale = scale;
        t.crop.left = 4;
        t.rotation_degrees = 59.;
        t.bounds = bounds.map(|size| Bounds {
            mode: BoundsMode::Stretch,
            size,
            alignment: [Alignment::Start; 2],
            clip: false,
        });
        let plan = p.render_plan(0).unwrap();
        assert_eq!(plan.root().commands[0].sampling, expected);
        assert_eq!(p.scenes[0].items[0].sampling, Sampling::AdaptiveBilinear);
        for sampling in [Sampling::Bicubic, Sampling::Lanczos, Sampling::Area] {
            p.scenes[0].items[0].sampling = sampling;
            let resolved = p.render_plan(0).unwrap();
            assert_eq!(
                resolved.root().commands[0].sampling,
                if expected == Sampling::Bilinear8 {
                    Sampling::Bilinear8
                } else {
                    sampling
                }
            );
            assert_eq!(p.scenes[0].items[0].sampling, sampling);
        }
    }
}

#[test]
fn scaled_sampling_is_bounded_before_allocating_nested_frames() {
    for (sampling, count) in [
        (Sampling::Bicubic, 5),
        (Sampling::Lanczos, 2),
        (Sampling::Area, 6),
    ] {
        let mut p = project(2);
        p.canvas = Canvas::new(2048, 2048);
        p.scenes[0].items = (0..count)
            .map(|i| {
                let mut layer = placement(i, 1, 0.);
                layer.sampling = sampling;
                let LayerLayout::Placed(t) = &mut layer.layout else {
                    unreachable!()
                };
                t.scale = [1.25, 1.25];
                layer
            })
            .collect();
        assert!(matches!(
            p.render_plan(0).unwrap().render_srgb_reference(),
            Err(ReferenceError::SampleLimit)
        ));
    }
}

#[test]
fn native_size_bypasses_scale_filters_even_with_fractional_positions() {
    for sampling in [Sampling::Bicubic, Sampling::Lanczos, Sampling::Area] {
        let mut p = project(2);
        for (scale, expected) in [
            ([1., 1.], Sampling::Bilinear),
            ([1., 1.25], sampling),
            ([0.8, 1.], sampling),
        ] {
            let item = &mut p.scenes[0].items[0];
            item.sampling = sampling;
            let LayerLayout::Placed(t) = &mut item.layout else {
                unreachable!()
            };
            t.scale = scale;
            t.position = [0.25, 0.5];
            assert_eq!(
                p.render_plan(0).unwrap().root().commands[0].sampling,
                expected
            );
        }
    }
}

fn grouped_tile(mode: BoundsMode) -> ProjectDraft {
    let mut p = project(2);
    p.sources[1].kind = SourceKind::Group(SceneId(1));
    let LayerLayout::Placed(t) = &mut p.scenes[1].items[0].layout else {
        unreachable!()
    };
    t.bounds = Some(Bounds {
        mode,
        size: [32., 32.],
        alignment: [Alignment::Center; 2],
        clip: false,
    });
    p
}

#[test]
fn fitted_group_keeps_empty_margins_when_centered_or_flipped() {
    for sign in [-1., 1.] {
        let mut p = grouped_tile(BoundsMode::Fit);
        let LayerLayout::Placed(t) = &mut p.scenes[1].items[0].layout else {
            unreachable!()
        };
        t.scale[0] = sign;
        t.position = [16., 16.];
        t.anchor = [Alignment::Center; 2];
        let plan = p.render_plan(0).unwrap();
        assert_eq!(plan.passes()[0].canvas, Canvas::new(32, 32).unwrap());
        let frame = plan.render_srgb_reference().unwrap();
        for (index, pixel) in frame.pixels.iter().enumerate() {
            let covered = index % 100 < 32 && (8..24).contains(&(index / 100));
            assert_eq!(pixel[3], if covered { 175 } else { 0 });
        }
    }
}

#[test]
fn group_measures_rotated_boxes_and_hidden_children() {
    let mut p = grouped_tile(BoundsMode::Stretch);
    let item = &mut p.scenes[1].items[0];
    let LayerLayout::Placed(t) = &mut item.layout else {
        unreachable!()
    };
    t.bounds.as_mut().unwrap().size = [32., 20.];
    t.position = [20., 0.];
    t.rotation_degrees = 90.;
    let plan = p.render_plan(0).unwrap();
    assert_eq!(plan.passes()[0].canvas, Canvas::new(20, 32).unwrap());
    p.scenes[1].items[0].visible = false;
    p.scenes[1].items.push(placement(3, 2, 0.));
    let plan = p.render_plan(0).unwrap();
    assert_eq!(plan.passes()[0].canvas, Canvas::new(20, 32).unwrap());
    assert_eq!(plan.passes()[0].commands.len(), 1);
}

#[test]
fn group_never_silently_cuts_off_content_outside_its_box() {
    let mut p = grouped_tile(BoundsMode::Fill);
    let plan = p.render_plan(0).unwrap();
    assert_eq!(
        plan.root().commands[0].kind,
        DrawKind::Placeholder(Placeholder::GroupOverflow {
            group: SourceId(1),
            child: 0
        })
    );
    let LayerLayout::Placed(t) = &mut p.scenes[1].items[0].layout else {
        unreachable!()
    };
    t.bounds.as_mut().unwrap().clip = true;
    let plan = p.render_plan(0).unwrap();
    assert_eq!(plan.passes()[0].canvas, Canvas::new(32, 32).unwrap());
    assert_eq!(
        plan.render_reference()
            .unwrap()
            .pixels
            .iter()
            .filter(|p| p[3] != 0)
            .count(),
        32 * 32
    );
}

#[test]
fn shared_nested_overflow_retains_the_original_group_and_editable_item() {
    let mut p = project(3);
    p.sources[1].kind = SourceKind::Group(SceneId(1));
    p.sources[2].kind = SourceKind::Group(SceneId(2));
    p.scenes[0].items.push(placement(4, 1, 50.));
    let mut wide = placement(5, 3, 20.);
    let LayerLayout::Placed(t) = &mut wide.layout else {
        unreachable!()
    };
    t.bounds = Some(Bounds {
        mode: BoundsMode::Fill,
        size: [20., 20.],
        alignment: [Alignment::Start; 2],
        clip: false,
    });
    p.scenes[2].items.push(wide);
    let plan = p.render_plan(0).unwrap();
    assert_eq!(plan.root().commands.len(), 2);
    for command in &plan.root().commands {
        assert_eq!(
            command.kind,
            DrawKind::Placeholder(Placeholder::GroupOverflow {
                group: SourceId(2),
                child: 1,
            })
        );
    }
    // The same content fits once the group also has a wider hidden box.
    let mut spacer = placement(6, 3, 40.);
    spacer.visible = false;
    p.scenes[2].items.push(spacer);
    let plan = p.render_plan(0).unwrap();
    assert_eq!(plan.passes()[0].canvas, Canvas::new(60, 20).unwrap());
    assert!(plan.render_reference().is_ok());
}

#[test]
fn shared_blends_are_independent_and_preserve_background_even_with_opaque_input() {
    let mut p = project(1);
    p.canvas = Canvas::new(3, 1);
    p.sources[1] = solid(1, 1, [64, 128, 250, 255]);
    p.sources.push(solid(3, 1, [16, 48, 96, 255]));
    let mut add = placement(2, 1, 1.);
    add.blend = BlendMode::Additive;
    let mut screen = placement(3, 1, 2.);
    screen.blend = BlendMode::Screen;
    p.scenes[0].items = vec![placement(0, 2, 0.), placement(1, 1, 0.), add, screen];
    let plan = p.render_plan(0).unwrap();
    p.scenes[0].items[2].blend = BlendMode::Normal;
    assert_eq!(
        plan.render_reference().unwrap().pixels,
        [
            [64, 128, 250, 255],
            [80, 176, 255, 255],
            [76, 152, 252, 255]
        ]
    );
    for (pixel, expected) in plan.render_srgb_reference().unwrap().pixels.iter().zip([
        [64, 128, 250, 255],
        [68, 136, 255, 255],
        [67, 134, 251, 255],
    ]) {
        for c in 0..4 {
            assert!(pixel[c].abs_diff(expected[c]) <= 1, "{pixel:?}");
        }
    }
}

#[test]
fn blend_alpha_covers_images_nested_passes_and_filtered_edges() {
    for (mode, expected) in [
        (BlendMode::Additive, 192),
        (BlendMode::Screen, 160),
        (BlendMode::Multiply, 64),
        (BlendMode::Lighten, 128),
        (BlendMode::Darken, 64),
    ] {
        for depth in [1, 2] {
            let mut p = project(depth);
            p.canvas = Canvas::new(10, 4);
            p.sources[depth].kind = SourceKind::Image {
                hint: ImageHint::Missing,
                linear_alpha: true,
            };
            let size = Canvas::new(4, 4).unwrap();
            p.bind_image(
                SourceId(depth),
                StaticImage::new(size, vec![[0, 0, 255, 128]; 16]).unwrap(),
            )
            .unwrap();
            if depth == 2 {
                p.scenes[1].custom_canvas = Some(size);
            }
            p.sources.push(solid(10, 4, [255, 0, 0, 64]));
            p.scenes[0].items.insert(0, placement(5, depth + 1, 0.));
            for sampling in [
                Sampling::Point,
                Sampling::Bilinear,
                Sampling::Bilinear8,
                Sampling::Bicubic,
                Sampling::Lanczos,
                Sampling::Area,
            ] {
                let layer = &mut p.scenes[0].items[1];
                layer.blend = mode;
                layer.sampling = sampling;
                let LayerLayout::Placed(t) = &mut layer.layout else {
                    unreachable!()
                };
                t.scale = [2., 1.];
                let frame = p.render_plan(0).unwrap().render_srgb_reference().unwrap();
                let pixel = frame.pixels[14];
                assert_eq!(pixel[3], expected, "{mode:?} {sampling:?}");
                assert_eq!(pixel[1], 0);
                match mode {
                    BlendMode::Multiply => assert_eq!(pixel, [187, 0, 0, 64]),
                    BlendMode::Darken => assert_eq!(pixel, [0, 0, 0, 64]),
                    _ => assert!(pixel[0] > 0 && pixel[2] > pixel[0]),
                }
                assert_eq!(frame.pixels[19], [255, 0, 0, 64]);
            }
        }
    }
}

#[test]
fn contrast_blends_use_premultiplied_channels_and_respect_coverage() {
    for (mode, expected) in [
        (BlendMode::Multiply, [72, 120, 48, 64]),
        (BlendMode::Lighten, [64, 128, 255, 128]),
        (BlendMode::Darken, [64, 160, 48, 64]),
    ] {
        let mut p = project(1);
        p.canvas = Canvas::new(4, 1);
        let bg = [128, 160, 48, 64];
        p.sources[1] = solid(2, 1, [32, 128, 255, 128]);
        p.sources.push(solid(2, 1, bg));
        p.sources.push(solid(1, 1, [255, 255, 255, 0]));
        let mut tile = placement(1, 1, 1.);
        let mut gap = placement(2, 3, 0.);
        tile.blend = mode;
        gap.blend = mode;
        p.scenes[0].items = vec![placement(0, 2, 0.), tile, gap];
        let plan = p.render_plan(0).unwrap();
        let frame = plan.render_reference().unwrap();
        assert_eq!(frame.pixels[1], expected, "{mode:?}");
        for pixels in [frame.pixels, plan.render_srgb_reference().unwrap().pixels] {
            assert_eq!(
                pixels[0],
                if mode == BlendMode::Darken {
                    [0; 4]
                } else {
                    bg
                }
            );
            assert_eq!(
                pixels[2],
                if mode == BlendMode::Lighten {
                    [32, 128, 255, 128]
                } else {
                    [0; 4]
                }
            );
            assert_eq!(pixels[3], [0; 4]);
        }
    }
}

#[test]
fn placement_opacity_applies_after_image_or_child_filtering() {
    for depth in [1, 2] {
        let mut p = project(depth);
        p.canvas = Canvas::new(4, 1);
        if depth == 2 {
            p.scenes[1].custom_canvas = Canvas::new(2, 1);
        }
        p.sources[depth].kind = SourceKind::Image {
            hint: ImageHint::Missing,
            linear_alpha: false,
        };
        p.bind_image(
            SourceId(depth),
            StaticImage::new(
                Canvas::new(2, 1).unwrap(),
                vec![[255, 0, 0, 255], [0, 255, 0, 0]],
            )
            .unwrap(),
        )
        .unwrap();
        let layer = &mut p.scenes[0].items[0];
        layer.opacity = 128;
        if let LayerLayout::Placed(t) = &mut layer.layout {
            t.scale[0] = 2.;
        }
        let plan = p.render_plan(0).unwrap();
        assert_eq!(
            plan.render_srgb_reference().unwrap().pixels,
            [[255, 0, 0, 128], [255, 0, 0, 96], [255, 0, 0, 32], [0; 4]]
        );
        assert_eq!(
            plan.render_reference().unwrap().pixels,
            [[255, 0, 0, 128], [255, 0, 0, 128], [0; 4], [0; 4]]
        );
    }
}

#[test]
fn minimum_blend_fades_toward_unchanged_background() {
    let mut p = project(1);
    p.canvas = Canvas::new(3, 1);
    p.sources[1] = solid(3, 1, [30, 60, 90, 255]);
    p.sources.push(solid(1, 1, [0; 4]));
    for (i, opacity) in [0, 128, 255].into_iter().enumerate() {
        let mut layer = placement(i + 1, 2, i as f32);
        layer.blend = BlendMode::Darken;
        layer.opacity = opacity;
        p.scenes[0].items.push(layer);
    }
    let plan = p.render_plan(0).unwrap();
    for frame in [
        plan.render_reference().unwrap(),
        plan.render_srgb_reference().unwrap(),
    ] {
        assert_eq!(frame.pixels, [[30, 60, 90, 255], [30, 60, 90, 127], [0; 4]]);
    }
}
