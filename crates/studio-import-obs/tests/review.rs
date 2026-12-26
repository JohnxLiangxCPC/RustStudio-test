use studio_import_obs::{ImageCatalog, Part, Status, draft};

#[test]
fn locate_independent_reference_and_layout_issues_after_backups() {
    let review = draft(
        br#"{
        "scene_order":[{"name":"lost"}],
        "sources":[
            {"id":"scene","name":"parent","settings":{"items":[
                {"group_item_backup":true},
                {"visible":true,"name":"lost","bounds_type":99},
                {"visible":true,"name":"parent"},
                {"visible":true,"source_uuid":"shared"}
            ]}},
            {"id":"color_source","uuid":"shared"},
            {"id":"browser_source","uuid":"shared"}
        ]
    }"#,
    )
    .unwrap()
    .review(None);
    assert_eq!(review.collection[0].part, Part::Canvas);
    assert_eq!(review.collection[1].part, Part::SceneOrder(0));
    let issues = &review.sources[0].findings;
    assert_eq!(
        issues
            .iter()
            .map(|f| (f.part.clone(), f.status, f.reason))
            .collect::<Vec<_>>(),
        [
            (Part::Source, Status::Converted, "SceneStructure"),
            (Part::Item(1), Status::Reassign, "MissingReference"),
            (Part::Item(1), Status::Unsupported, "Bounds"),
            (Part::Item(2), Status::Unsupported, "Cycle"),
            (Part::Item(3), Status::Reassign, "AmbiguousReference"),
        ]
    );
    for source in &review.sources[1..] {
        assert_eq!(source.findings[1].reason, "DuplicateUUID");
        assert!(source.affected.positions().next().is_none());
    }
}

#[test]
fn broken_or_unplaceable_visible_items_flag_their_container_in_both_reports() {
    use serde_json::json;
    for (mut layer, reason) in [
        (json!({"name":"gone"}), "MissingReference"),
        (json!({"name":"same"}), "AmbiguousReference"),
        (json!({"name":"parent"}), "Cycle"),
        (json!({"name":"solid","bounds_type":99}), "Bounds"),
    ] {
        for visible in [false, true] {
            layer["visible"] = visible.into();
            let data = json!({"resolution":{"x":4,"y":4},"sources":[
                {"id":"scene","name":"parent","settings":{"items":[
                    {"group_item_backup":true,"visible":true,"name":"missing"},layer
                ]}},
                {"id":"color_source","name":"solid"},
                {"id":"color_source","name":"same"},
                {"id":"color_source","name":"same"}
            ]});
            let review = draft(data.to_string().as_bytes()).unwrap().review(None);
            let parent = &review.sources[0];
            assert_eq!(parent.review_before_output, visible, "{reason}");
            assert_eq!(parent.findings.len(), 2);
            assert_eq!(parent.findings[1].reason, reason);
            assert_eq!(parent.findings[1].part, Part::Item(1));
            assert!(review.sources[1..].iter().all(|s| !s.review_before_output));
            let mut raw = Vec::new();
            review.write_json(&mut raw).unwrap();
            let saved: serde_json::Value = serde_json::from_slice(&raw).unwrap();
            assert_eq!(saved["sources"][0]["review_before_output"], visible);
        }
    }
}

#[test]
fn changing_candidate_count_does_not_bind_or_mutate_the_original() {
    let draft = draft(include_bytes!(
        "../../../tests/fixtures/obs-references.json"
    ))
    .unwrap();
    let root = tempfile::tempdir().unwrap();
    let initial = draft.review(None);
    assert_eq!(initial.sources[4].findings[0].reason, "UncheckedImage");
    assert_eq!(initial.sources[2].findings[0].status, Status::Reassign);
    assert_eq!(initial.sources[3].findings[0].status, Status::Unsupported);
    for (n, reason) in ["MissingImage", "UnconfirmedImage", "DuplicateImageName"]
        .into_iter()
        .enumerate()
    {
        if n > 0 {
            let sub = root.path().join(n.to_string());
            std::fs::create_dir(&sub).unwrap();
            std::fs::write(sub.join("private-path.png"), b"").unwrap();
        }
        let catalog = ImageCatalog::scan(root.path()).unwrap();
        let review = draft.review(Some(&catalog));
        assert_eq!(review.sources[4].candidates, Some(n));
        assert_eq!(review.sources[4].findings[0].reason, reason);
        assert_eq!(review.sources[4].findings[0].status, Status::Reassign);
        assert!(!format!("{review:?}").contains("private-path"));
    }
    assert_eq!(draft.review(None).sources[4].candidates, None);
}

#[test]
fn review_static_text_and_audio_without_copying_private_fields() {
    let review = draft(include_bytes!("../../../tests/fixtures/obs-static.json"))
        .unwrap()
        .review(None);
    assert!(review.collection.is_empty());
    for (source, status) in review.sources.iter().zip([
        Status::Converted,
        Status::Converted,
        Status::Approximate,
        Status::Approximate,
        Status::Reassign,
    ]) {
        assert_eq!(source.findings[0].status, status);
        assert!(!source.findings[0].action.is_empty());
    }
    let input = br#"{"sources":[{"id":"scene"}],"AuxAudioDevice1":{"id":"unknown","settings":{"device_id":"private-device"}}}"#;
    let review = draft(input).unwrap().review(None);
    assert_eq!(review.sources[1].findings[1].reason, "UnresolvedAudio");
    assert_eq!(
        review.sources[1].affected.positions().collect::<Vec<_>>(),
        [0]
    );
    assert!(!format!("{review:?}").contains("private-device"));
}

#[test]
fn identify_all_unsupported_filters_without_running_them() {
    let imported = draft(include_bytes!("../../../tests/fixtures/obs-filters.json")).unwrap();
    let filters = &imported.reports[2].filters;
    assert_eq!(filters.len(), 3);
    assert_eq!(filters[0].kind, "mask_filter");
    assert_eq!(filters[0].name.as_deref(), Some("遮罩"));
    assert!(filters[0].enabled && filters[0].active);
    assert!(!filters[1].enabled && !filters[1].active);
    assert!(filters[2].enabled && !filters[2].active);
    assert_eq!(filters[2].path, [1, 0]);
    let review = imported.review(None);
    let image = &review.sources[2];
    assert!(image.review_before_output);
    assert_eq!(image.affected.positions().collect::<Vec<_>>(), [0, 1]);
    assert_eq!(image.findings.len(), 4);
    assert!(
        image.findings[1..]
            .iter()
            .all(|f| f.status == Status::Unsupported)
    );
    assert_eq!(image.findings[3].part, Part::Filter(vec![1, 0]));
    assert!(!review.sources[3].review_before_output);
    let report = format!("{imported:?}");
    for setting in ["private-mask.png", "never-open", "not-a-filter"] {
        assert!(!report.contains(setting));
    }
}

#[test]
fn malformed_filter_fields_report_the_original_numeric_path() {
    use studio_import_obs::ImportError;
    for (filters, path) in [
        (serde_json::json!({}), vec![]),
        (serde_json::json!([{"id":"one"},null]), vec![1]),
        (
            serde_json::json!([{"id":"one","filters":[{"id":"two","enabled":"yes"}]}]),
            vec![0, 0],
        ),
    ] {
        let input =
            serde_json::json!({"sources":[{"id":"scene"},{"id":"color_source","filters":filters}]});
        assert_eq!(
            draft(&serde_json::to_vec(&input).unwrap()).unwrap_err(),
            ImportError::InvalidFilter(1, path)
        );
    }
}

#[test]
fn diagnose_empty_and_unrepresentable_placements_without_losing_valid_siblings() {
    let import = draft(
        br#"{
        "resolution":{"x":1280,"y":720},
        "sources":[
            {"id":"scene","name":"parent","settings":{"items":[
                {"group_item_backup":true},
                {"name":"solid","crop_left":4,"visible":false},
                {"visible":true,"name":"solid","bounds_type":5,"bounds_crop":true,"bounds":{"x":1,"y":500}},
                {"visible":true,"name":"solid","scale":{"x":1e38,"y":1}},
                {"visible":true,"name":"solid","crop_left":3},
                {"visible":true,"name":"child","crop_right":10},
                {"visible":true,"name":"photo","crop_left":5000},
                {"visible":true,"name":"photo","scale":{"x":0,"y":1}}
            ]}},
            {"id":"color_source","name":"solid","settings":{"width":4,"height":4}},
            {"id":"scene","name":"child","settings":{"custom_size":true,"cx":10,"cy":20}},
            {"id":"image_source","name":"photo"}
        ]
    }"#,
    )
    .unwrap();
    let review = import.review(None);
    assert!(review.sources[0].review_before_output);
    assert!(!review.sources[1].review_before_output);
    assert!(!review.sources[2].review_before_output);
    let errors: Vec<_> = review.sources[0]
        .findings
        .iter()
        .filter_map(|finding| {
            if let Part::Item(index) = finding.part {
                assert_eq!(finding.status, Status::Reassign);
                Some((index, finding.reason))
            } else {
                None
            }
        })
        .collect();
    assert_eq!(
        errors,
        [
            (1, "EmptyCrop"),
            (2, "EmptyCrop"),
            (3, "GeometryOverflow"),
            (5, "EmptyCrop"),
            (7, "DegenerateLayer")
        ]
    );
    let summary = import.summary(None);
    assert_eq!(summary["reasons"]["EmptyCrop"], 3);
    assert_eq!(summary["unresolved"], 0);
}

#[test]
fn defer_nested_scene_crop_checks_until_canvas_size_is_known() {
    let input = br#"{"sources":[
        {"id":"scene","settings":{"items":[{"visible":true,"name":"nested","crop_top":200}]}},
        {"id":"scene","name":"nested"}
    ]}"#;
    let unknown = draft(input).unwrap().review(None);
    assert!(!unknown.sources[0].review_before_output);
    let confirmed =
        studio_import_obs::draft_with_canvas(input, studio_core::scene::Canvas::new(320, 200))
            .unwrap()
            .review(None);
    assert!(confirmed.sources[0].review_before_output);
    assert_eq!(confirmed.sources[0].findings[1].reason, "EmptyCrop");
}
