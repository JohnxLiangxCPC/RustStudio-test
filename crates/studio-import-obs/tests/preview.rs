use studio_core::scene::{PlanError, SourceId};
use studio_import_obs::{PreviewError, draft};

#[test]
fn chat_log_requires_review_only_on_visible_preview_paths() {
    let import = draft(
        br#"{"resolution":{"x":1,"y":1},"sources":[
        {"id":"scene","settings":{"items":[{"name":"chat","visible":false}]}},
        {"id":"scene","settings":{"items":[{"name":"chat","visible":true}]}},
        {"id":"text_gdiplus","name":"chat","settings":{"chatlog":true,"text":"past\ncurrent"}}
    ]}"#,
    )
    .unwrap();
    assert_eq!(import.static_preview(0).unwrap().pixels, [[0; 4]]);
    assert_eq!(
        import.preview_images(1),
        Err(PreviewError::TextSources(vec![SourceId(2)]))
    );
    let review = import.review(None);
    assert!(review.sources[2].review_before_output);
    assert_eq!(
        review.sources[2].affected.positions().collect::<Vec<_>>(),
        [0, 1]
    );
}

#[test]
fn omitted_visibility_preserves_the_repair_but_never_loads_the_image() {
    let import = draft(
        br#"{"resolution":{"x":1,"y":1},"sources":[
        {"id":"scene","settings":{"items":[{"name":"logo"}]}},
        {"id":"image_source","name":"logo","settings":{"file":"unused.png"}}
    ]}"#,
    )
    .unwrap();
    assert!(import.preview_images(0).unwrap().is_empty());
    assert_eq!(import.static_preview(0).unwrap().pixels, [[0; 4]]);
    assert_eq!(
        import.review(None).sources[1]
            .affected
            .positions()
            .collect::<Vec<_>>(),
        [0]
    );
}

#[test]
fn exclude_unreachable_effects_but_stop_on_filtered_root_child_and_solid() {
    for filtered in 1..=3 {
        let mut json = serde_json::json!({
            "resolution":{"x":20,"y":10},
            "sources":[
                {"id":"scene","name":"clean","settings":{"items":[{"name":"child","visible":false}]}},
                {"id":"scene","name":"parent","settings":{"items":[{"visible":true,"name":"child"}]}},
                {"id":"scene","name":"child","settings":{"items":[{"visible":true,"name":"solid"}]}},
                {"id":"color_source","name":"solid"}
            ]
        });
        json["sources"][filtered]["filters"] = serde_json::json!([{"id":"mask_filter"}]);
        let import = draft(&serde_json::to_vec(&json).unwrap()).unwrap();
        assert!(
            import
                .static_preview(0)
                .unwrap()
                .pixels
                .iter()
                .all(|p| *p == [0; 4])
        );
        assert_eq!(
            import.static_preview(1).unwrap_err(),
            PreviewError::ReviewRequired(SourceId(filtered))
        );
    }
}

#[test]
fn native_scene_order_and_review_are_independent_of_source_order() {
    let import = draft(include_bytes!(
        "../../../tests/fixtures/obs-native/linux-31.0.3-relative.json"
    ))
    .unwrap();
    assert_eq!(
        import.static_preview(0).unwrap_err(),
        PreviewError::ReviewRequired(SourceId(2))
    );
    let picture = import.static_preview(1).unwrap();
    assert_eq!(picture.pixels[80 * 1280 + 96], [16, 32, 64, 255]);
    assert_eq!(
        import.static_preview(2).unwrap_err(),
        PreviewError::Plan(PlanError::InvalidPosition(2))
    );
}

#[test]
fn reject_unresolved_content_and_unknown_canvas_before_creating_a_picture() {
    let import = draft(br#"{"sources":[{"id":"scene"}]}"#).unwrap();
    assert_eq!(
        import.static_preview(0).unwrap_err(),
        PreviewError::Plan(PlanError::CanvasRequired)
    );
    let import=draft(br#"{"resolution":{"x":20,"y":10},"sources":[{"id":"scene","settings":{"items":[{"visible":true,"name":"missing"}]}}]}"#).unwrap();
    assert_eq!(
        import.static_preview(0).unwrap_err(),
        PreviewError::BrokenReference {
            container: SourceId(0),
            item: 0,
            reference: studio_import_obs::Reference::Missing,
        }
    );
}

#[test]
fn reject_nonstandard_blending_and_keep_original_indices_without_raw_values() {
    use studio_import_obs::{BlendField, Part, Status};
    let input = br#"{
      "resolution":{"x":10,"y":10},
      "sources":[
        {"id":"scene","settings":{"items":[
          {"group_item_backup":true,"blend_type":"ignored"},
          {"visible":true,"name":"card","blend_method":"srgb_off","blend_type":"private-blend"}
        ]}},
        {"id":"color_source","name":"card"},
        {"id":"scene","settings":{"items":[
          {"visible":true,"name":"card","blend_type":"NORMAL","blend_method":"Default"}
        ]}}
      ]
    }"#;
    let import = draft(input).unwrap();
    assert_eq!(
        import.static_preview(0).unwrap_err(),
        PreviewError::ReviewRequired(SourceId(0))
    );
    assert!(import.static_preview(1).is_ok());
    let review = import.review(None);
    assert!(review.sources[0].review_before_output);
    for field in [BlendField::Type, BlendField::Method] {
        assert!(
            review.sources[0]
                .findings
                .iter()
                .any(|f| f.part == Part::Blend(1, field) && f.status == Status::Unsupported)
        );
    }
    let summary = import.summary(None);
    assert_eq!(summary["reasons"]["LayerBlending"], 2);
    assert!(!summary.to_string().contains("private-blend"));
}

#[test]
fn invalid_blend_fields_locate_the_damaged_item() {
    assert_eq!(
        draft(br#"{"sources":[{"id":"scene","settings":{"items":[{},{"blend_type":2}]}}]}"#)
            .unwrap_err(),
        studio_import_obs::ImportError::InvalidTransform(0, 1, "blend_type")
    );
}

#[test]
fn image_preflight_follows_only_visible_edges_including_unsized_groups() {
    use studio_core::scene::{Canvas, StaticImage};
    let mut import = draft(
        br#"{
        "resolution":{"x":8,"y":4},
        "sources":[
          {"id":"scene","name":"root","settings":{"items":[
            {"visible":true,"name":"child"},{"visible":true,"name":"group"},{"visible":true,"name":"group"},
            {"name":"unrelated","visible":false},
            {"name":"hidden","group_item_backup":true}
          ]}},
          {"id":"scene","name":"child","settings":{"items":[{"visible":true,"name":"logo"}]}},
          {"id":"image_source","name":"photo"},
          {"id":"image_source","name":"logo"},
          {"id":"image_source","name":"hidden","filters":[{"id":"mask_filter"}]},
          {"id":"scene","name":"unrelated","settings":{"items":[{"visible":true,"name":"hidden"}]}}
        ],
        "groups":[{"id":"group","name":"group","settings":{"items":[
          {"visible":true,"name":"photo"},{"visible":true,"name":"logo"},{"name":"hidden","visible":false}
        ]}}]
    }"#,
    )
    .unwrap();
    assert_eq!(
        import.preview_images(0).unwrap(),
        [SourceId(2), SourceId(3)]
    );
    assert_eq!(import.preview_images(1).unwrap(), [SourceId(3)]);
    assert_eq!(
        import.preview_images(2),
        Err(PreviewError::ReviewRequired(SourceId(4)))
    );
    let logo = StaticImage::new(Canvas::new(2, 1).unwrap(), vec![[255; 4]; 2]).unwrap();
    import.project.bind_image(SourceId(3), logo).unwrap();
    assert_eq!(import.preview_images(0).unwrap(), [SourceId(2)]);
    assert!(import.preview_images(1).unwrap().is_empty());
    assert_eq!(
        import.preview_images(3),
        Err(PreviewError::Plan(PlanError::InvalidPosition(3)))
    );
}

#[test]
fn preflight_refuses_effects_inside_unsized_groups_and_unknown_canvases() {
    let import = draft(br#"{"sources":[{"id":"scene"}]}"#).unwrap();
    assert_eq!(
        import.preview_images(0),
        Err(PreviewError::Plan(PlanError::CanvasRequired))
    );
    let import = draft(
        br#"{
        "resolution":{"x":1,"y":1},
        "sources":[
          {"id":"scene","settings":{"items":[{"visible":true,"name":"group"}]}},
          {"id":"image_source","name":"logo","filters":[{"id":"mask_filter"}]}
        ],
        "groups":[{"id":"group","name":"group","settings":{"items":[{"visible":true,"name":"logo"}]}}]
    }"#,
    )
    .unwrap();
    assert_eq!(
        import.preview_images(0),
        Err(PreviewError::ReviewRequired(SourceId(1)))
    );
    assert_eq!(
        import.static_preview(0),
        Err(PreviewError::ReviewRequired(SourceId(1)))
    );
}

#[test]
fn unsupported_scale_filters_require_review_in_the_affected_scene_only() {
    use studio_import_obs::{Part, Status};
    let mut data = serde_json::json!({
        "resolution":{"x":10,"y":10},
        "sources":[
            {"id":"scene","settings":{"items":[
                {"group_item_backup":true,"scale_filter":false},
                {"name":"card","visible":false}
            ]}},
            {"id":"color_source","name":"card"},
            {"id":"scene","settings":{"items":[{"visible":true,"name":"card","scale_filter":"DISABLE"}]}}
        ]
    });
    for name in [
        "point ",
        "bilinear ",
        "bicubic ",
        "lanczos ",
        "area ",
        "private-value",
    ] {
        data["sources"][0]["settings"]["items"][1]["scale_filter"] = name.into();
        let import = draft(&serde_json::to_vec(&data).unwrap()).unwrap();
        assert_eq!(
            import.static_preview(0).unwrap_err(),
            PreviewError::ReviewRequired(SourceId(0))
        );
        assert!(import.static_preview(1).is_ok());
        let review = import.review(None);
        assert!(review.sources[0].review_before_output);
        assert!(
            review.sources[0]
                .findings
                .iter()
                .any(|f| f.part == Part::ScaleFilter(1) && f.status == Status::Unsupported)
        );
        let summary = import.summary(None);
        assert_eq!(summary["reasons"]["ScaleFilter"], 1);
        assert!(!summary.to_string().contains("private-value"));
    }
    data["sources"][0]["settings"]["items"][1]["scale_filter"] = false.into();
    assert_eq!(
        draft(&serde_json::to_vec(&data).unwrap()).unwrap_err(),
        studio_import_obs::ImportError::InvalidTransform(0, 1, "scale_filter")
    );
}

#[test]
fn point_sampling_tracks_original_item_numbers_without_blocking_preview() {
    use studio_core::scene::Sampling;
    use studio_import_obs::{Part, Status};
    let import = draft(
        br#"{
        "resolution":{"x":12,"y":2},
        "sources":[
            {"id":"scene","settings":{"items":[
                {"group_item_backup":true,"scale_filter":"point"},
                {"name":"card","visible":false,"scale_filter":"PoInT"},
                {"visible":true,"name":"card","scale_filter":"DISABLE"},
                {"visible":true,"name":"card","scale_filter":"point"},
                {"visible":true,"name":"card"}
            ]}},
            {"id":"color_source","name":"card"}
        ]
    }"#,
    )
    .unwrap();
    let items = &import.project.scenes[0].items;
    assert_eq!(
        items.iter().map(|layer| layer.sampling).collect::<Vec<_>>(),
        [
            Sampling::Point,
            Sampling::Bilinear,
            Sampling::Point,
            Sampling::Bilinear
        ]
    );
    assert!(import.static_preview(0).is_ok());
    let review = import.review(None);
    assert!(!review.sources[0].review_before_output);
    let warnings: Vec<_> = review.sources[0]
        .findings
        .iter()
        .filter(|f| f.reason == "PointSampling")
        .map(|f| (f.part.clone(), f.status))
        .collect();
    assert_eq!(
        warnings,
        [
            (Part::ScaleFilter(1), Status::Approximate),
            (Part::ScaleFilter(3), Status::Approximate)
        ]
    );
    assert_eq!(import.summary(None)["reasons"]["PointSampling"], 2);
}

#[test]
fn explicit_bilinear_survives_review_and_resolves_per_placement() {
    use studio_core::scene::Sampling;
    use studio_import_obs::{Part, Status};
    let import = draft(
        br#"{
        "resolution":{"x":12,"y":4},
        "sources":[
            {"id":"scene","settings":{"items":[
                {"group_item_backup":true,"scale_filter":"bilinear"},
                {"visible":true,"name":"child","scale_filter":"BiLiNeAr","scale":{"x":0.5,"y":1}},
                {"visible":true,"name":"child","scale_filter":"bilinear","scale":{"x":1,"y":0.25}},
                {"visible":true,"name":"child","scale_filter":"disable","scale":{"x":1,"y":0.25}}
            ]}},
            {"id":"scene","name":"child","settings":{"items":[]}}
        ]
    }"#,
    )
    .unwrap();
    let review = import.review(None);
    assert!(!review.sources[0].review_before_output);
    let findings: Vec<_> = review.sources[0]
        .findings
        .iter()
        .filter(|f| f.reason == "BilinearSampling")
        .map(|f| (f.part.clone(), f.status))
        .collect();
    assert_eq!(
        findings,
        [
            (Part::ScaleFilter(1), Status::Approximate),
            (Part::ScaleFilter(2), Status::Approximate),
        ]
    );
    assert_eq!(import.summary(None)["reasons"]["BilinearSampling"], 2);
    let plan = import.project.render_plan(0).unwrap();
    assert_eq!(
        plan.root()
            .commands
            .iter()
            .map(|c| c.sampling)
            .collect::<Vec<_>>(),
        [Sampling::Bilinear, Sampling::Bilinear8, Sampling::Bilinear]
    );
    assert!(import.static_preview(0).is_ok());
}

#[test]
fn explicit_filters_are_approximations_per_placement() {
    use studio_core::scene::Sampling;
    use studio_import_obs::{Part, Status};
    for (name, sampling, reason) in [
        ("BiCuBiC", Sampling::Bicubic, "BicubicSampling"),
        ("LaNcZoS", Sampling::Lanczos, "LanczosSampling"),
        ("ArEa", Sampling::Area, "AreaSampling"),
    ] {
        let input = serde_json::json!({
            "resolution":{"x":12,"y":4},
            "sources":[
                {"id":"scene","settings":{"items":[
                    {"group_item_backup":true,"scale_filter":name},
                    {"visible":true,"name":"child","scale_filter":name,"scale":{"x":0.5,"y":1}},
                    {"visible":true,"name":"child","scale_filter":name,"scale":{"x":1,"y":0.25}},
                    {"visible":true,"name":"child","scale_filter":"disable"}
                ]}},
                {"id":"scene","name":"child","settings":{"items":[]}},
                {"id":"scene","settings":{"items":[
                    {"name":"child","scale_filter":name,"visible":false}
                ]}}
            ]
        });
        let import = draft(&serde_json::to_vec(&input).unwrap()).unwrap();
        let review = import.review(None);
        assert!(!review.sources[0].review_before_output);
        let findings: Vec<_> = review.sources[0]
            .findings
            .iter()
            .filter(|f| f.reason == reason)
            .map(|f| (f.part.clone(), f.status))
            .collect();
        assert_eq!(
            findings,
            [
                (Part::ScaleFilter(1), Status::Approximate),
                (Part::ScaleFilter(2), Status::Approximate),
            ]
        );
        assert_eq!(import.summary(None)["reasons"][reason], 3);
        let plan = import.project.render_plan(0).unwrap();
        assert_eq!(
            plan.root()
                .commands
                .iter()
                .map(|c| c.sampling)
                .collect::<Vec<_>>(),
            [sampling, Sampling::Bilinear8, Sampling::Bilinear]
        );
        let preview = import.static_preview_with_notes(0).unwrap();
        assert_eq!(preview.uses_bicubic, sampling == Sampling::Bicubic);
        assert_eq!(preview.uses_lanczos, sampling == Sampling::Lanczos);
        assert_eq!(preview.uses_area, sampling == Sampling::Area);
        assert!(preview.uses_bilinear8);
        let hidden = import.static_preview_with_notes(2).unwrap();
        assert!(
            !hidden.uses_bicubic
                && !hidden.uses_lanczos
                && !hidden.uses_area
                && !hidden.uses_bilinear8
        );
    }
}

#[test]
fn shared_blends_keep_original_indices_and_only_visible_layers_affect_the_preview() {
    use studio_import_obs::{BlendField, Part, Status};
    let import = draft(
        br#"{
        "resolution":{"x":4,"y":2},
        "sources":[
          {"id":"scene","settings":{"items":[
            {"group_item_backup":true,"blend_type":"additive"},
            {"visible":true,"name":"tile","blend_type":"AdDiTiVe"},
            {"name":"tile","blend_type":"SCREEN","visible":false}
          ]}},
          {"id":"color_source","name":"tile","settings":{"width":2,"height":1}},
          {"id":"scene","settings":{"items":[
            {"visible":true,"name":"tile","blend_type":"screen","blend_method":"srgb_off"}
          ]}},
          {"id":"scene","settings":{"items":[{"visible":true,"name":"tile","blend_type":"SCREEN"}]}}
        ]}"#,
    )
    .unwrap();
    let preview = import.static_preview_with_notes(0).unwrap();
    assert!(preview.uses_additive && !preview.uses_screen);
    let review = import.review(None);
    assert!(!review.sources[0].review_before_output);
    for (index, reason) in [(1, "AdditiveBlending"), (2, "ScreenBlending")] {
        assert!(
            review.sources[0]
                .findings
                .iter()
                .any(|f| f.part == Part::Blend(index, BlendField::Type)
                    && f.status == Status::Approximate
                    && f.reason == reason)
        );
    }
    assert_eq!(import.summary(None)["reasons"]["AdditiveBlending"], 1);
    assert_eq!(
        import.static_preview(1).unwrap_err(),
        PreviewError::ReviewRequired(SourceId(2))
    );
    let preview = import.static_preview_with_notes(2).unwrap();
    assert!(preview.uses_screen && !preview.uses_additive);
}

#[test]
fn contrast_notices_keep_source_indices_and_follow_visible_nested_commands() {
    use studio_import_obs::{BlendField, Part, Status};
    let import = draft(
        br#"{
        "resolution":{"x":2,"y":2},
        "sources":[
            {"id":"scene","settings":{"items":[
                {"group_item_backup":true,"blend_type":"multiply"},
                {"visible":true,"name":"child","blend_type":"MULTIPLY","blend_method":"DEFAULT"},
                {"visible":true,"name":"child","blend_type":"multiply"},
                {"name":"tile","blend_type":"Lighten","visible":false}
            ]}},
            {"id":"scene","name":"child","settings":{"items":[
                {"visible":true,"name":"tile","blend_type":"DaRkEn"}
            ]}},
            {"id":"color_source","name":"tile","settings":{"width":2,"height":2}},
            {"id":"scene","settings":{"items":[{"visible":true,"name":"tile","blend_type":"lighten"}]}}
        ]}"#,
    )
    .unwrap();
    let review = import.review(None);
    for (source, index, reason) in [
        (0, 1, "MultiplyBlending"),
        (0, 2, "MultiplyBlending"),
        (0, 3, "LightenBlending"),
        (1, 0, "DarkenBlending"),
    ] {
        assert!(!review.sources[source].review_before_output);
        assert!(
            review.sources[source]
                .findings
                .iter()
                .any(|f| f.part == Part::Blend(index, BlendField::Type)
                    && f.status == Status::Approximate
                    && f.reason == reason)
        );
    }
    assert_eq!(import.summary(None)["reasons"]["MultiplyBlending"], 2);
    let notices = |scene| {
        import
            .static_preview_with_notes(scene)
            .unwrap()
            .blend_notices()
            .map(|(reason, _)| reason)
            .collect::<Vec<_>>()
    };
    assert_eq!(notices(0), ["MultiplyBlending", "DarkenBlending"]);
    assert_eq!(notices(1), ["DarkenBlending"]);
    assert_eq!(notices(2), ["LightenBlending"]);
}
