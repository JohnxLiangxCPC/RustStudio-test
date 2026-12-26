use serde_json::json;
use studio_import_obs::draft;

#[test]
fn source_uses_distinguish_hidden_parents_from_local_flags_and_keep_raw_indices() {
    use studio_core::scene::SourceId;
    use studio_import_obs::SourcePlacement;
    let import = draft(
        br#"{"scene_order":[{"name":"shown"},{"name":"hidden"}],"sources":[
        {"id":"scene","name":"hidden","settings":{"items":[{"name":"g","visible":false}]}},
        {"id":"scene","name":"shown","settings":{"items":[
            {"name":"g","visible":false},{"name":"g","visible":true},{"name":"g","visible":true}]}},
        {"id":"image_source","name":"logo"},
        {"id":"vendor","name":"unused"}
    ],"groups":[{"id":"group","name":"g","settings":{"items":[
        {"name":"logo","group_item_backup":true},{"name":"missing"},
        {"name":"logo","visible":true,"locked":true},{"name":"logo","visible":false}
    ]}}]}"#,
    )
    .unwrap();
    let uses = import.source_uses(SourceId(2)).unwrap();
    assert_eq!(uses.scenes.ranges().collect::<Vec<_>>(), [(0, 1)]);
    assert_eq!(uses.visible_paths.ranges().collect::<Vec<_>>(), [(0, 0)]);
    assert_eq!(
        uses.placements,
        [
            SourcePlacement {
                container: SourceId(4),
                item: 2,
                visible: true,
                locked: true
            },
            SourcePlacement {
                container: SourceId(4),
                item: 3,
                visible: false,
                locked: false
            },
        ]
    );
    assert!(
        import
            .source_uses(SourceId(3))
            .unwrap()
            .scenes
            .positions()
            .next()
            .is_none()
    );
    assert!(import.source_uses(SourceId(5)).is_none());
}

#[test]
fn source_uses_consistent_with_all_scene_impacts_including_cut_cycles_and_global_slots() {
    use studio_core::scene::SourceId;
    for data in [
        include_bytes!("../../../tests/fixtures/obs-references.json").as_slice(),
        include_bytes!("../../../tests/fixtures/obs-native/audio-linux-31.0.3.json").as_slice(),
        include_bytes!("../../../tests/fixtures/obs-video-placeholders.json").as_slice(),
    ] {
        let import = draft(data).unwrap();
        for (i, impact) in import.scene_impacts().iter().enumerate() {
            let uses = import.source_uses(SourceId(i)).unwrap();
            assert!(uses.scenes.positions().eq(impact.positions()));
            if uses.global_audio {
                assert!(uses.placements.is_empty());
                assert_eq!(uses.scenes.positions().count(), 2);
                assert_eq!(uses.visible_paths.positions().count(), 0);
            }
        }
    }
    let import = draft(include_bytes!(
        "../../../tests/fixtures/obs-references.json"
    ))
    .unwrap();
    assert!(
        import
            .source_uses(SourceId(0))
            .unwrap()
            .placements
            .is_empty()
    );
}

#[test]
fn preview_inventory_follows_visible_nested_edges_and_marks_blockers_once() {
    use studio_core::scene::{Canvas, SourceId, StaticImage};
    use studio_import_obs::PreviewNeed::*;
    let mut import = draft(
        br#"{"sources":[
        {"id":"scene","settings":{"items":[
            {"name":"group","visible":true},{"name":"group","visible":true},
            {"name":"missing","visible":true},{"name":"title","visible":false}]}},
        {"id":"scene","settings":{"custom_size":true,"cx":640,"cy":360,
            "items":[{"name":"group","visible":false}]},"filters":[{"id":"filter"}]},
        {"id":"image_source","name":"logo"},
        {"id":"browser_source","name":"web","filters":[{"id":"color"}]},
        {"id":"vendor","name":"other"},
        {"id":"text_gdiplus","name":"title"}
    ],"groups":[{"id":"group","name":"group","settings":{"items":[
        {"name":"title","visible":true,"group_item_backup":true},
        {"name":"web","visible":true},{"name":"logo","visible":true},{"name":"other","visible":true}
    ]}}]}"#,
    )
    .unwrap();
    let first = import.scene_preview(0).unwrap();
    assert_eq!(first.canvas, None);
    assert_eq!(
        first.sources,
        [
            (SourceId(0), BrokenReference),
            (SourceId(2), Image),
            (SourceId(3), ReviewEffects),
            (SourceId(4), UnknownSource)
        ]
    );
    let second = import.scene_preview(1).unwrap();
    assert_eq!(second.canvas, Canvas::new(640, 360));
    assert_eq!(second.sources, [(SourceId(1), ReviewEffects)]);
    import
        .project
        .bind_image(
            SourceId(2),
            StaticImage::new(Canvas::new(1, 1).unwrap(), vec![[0; 4]]).unwrap(),
        )
        .unwrap();
    assert_eq!(import.scene_preview(0).unwrap().sources.len(), 3);
}

fn positions(input: &[u8]) -> Vec<Vec<usize>> {
    draft(input)
        .unwrap()
        .scene_impacts()
        .iter()
        .map(|set| set.positions().collect())
        .collect()
}

#[test]
fn retain_order_and_hidden_membership_but_do_not_follow_cut_cycles() {
    let impact = positions(include_bytes!(
        "../../../tests/fixtures/obs-references.json"
    ));
    // User-facing order is Rest then Tutorial. Only Tutorial references Rest.
    assert_eq!(impact[0], [1]);
    assert_eq!(impact[1], [0, 1]);
    assert_eq!(impact[2], [0, 1]);
    assert!(impact[3].is_empty());
    assert_eq!(impact[4], [1]);
}

#[test]
fn propagate_shared_groups_once_even_through_a_hidden_scene() {
    let impact = positions(br#"{"sources":[
        {"id":"image_source","name":"logo"},
        {"id":"image_source","name":"backup"},
        {"id":"scene","name":"nested","settings":{"items":[{"name":"group"},{"name":"group"}]}},
        {"id":"scene","name":"parent","settings":{"items":[{"name":"nested","visible":false},{"name":"backup","group_item_backup":true}]}},
        {"id":"scene","name":"other","settings":{"items":[{"name":"group"}]}}
    ],"groups":[{"id":"group","name":"group","settings":{"items":[{"name":"logo"}]}}]}"#);
    assert_eq!(impact[0], [0, 1, 2]);
    assert!(impact[1].is_empty());
    assert_eq!(impact[2], [0, 1]);
    assert_eq!(impact[5], [0, 1, 2]);
}

#[test]
fn share_global_audio_across_full_and_partial_blocks_and_skip_unrelated_scenes() {
    let mut sources = vec![json!({"id":"dshow_input","uuid":"camera"})];
    for i in 0..131 {
        let items = if [0, 63, 64, 129, 130].contains(&i) {
            json!([{"source_uuid":"camera"}])
        } else {
            json!([])
        };
        sources.push(json!({"id":"scene","settings":{"items":items}}));
    }
    let input = json!({"sources":sources,"AuxAudioDevice1":{"id":"wasapi_input_capture"}});
    let impact = positions(&serde_json::to_vec(&input).unwrap());
    assert_eq!(impact[0], [0, 63, 64, 129, 130]);
    let import = draft(&serde_json::to_vec(&input).unwrap()).unwrap();
    let uses = import.source_uses(studio_core::scene::SourceId(0)).unwrap();
    assert_eq!(
        uses.scenes.ranges().collect::<Vec<_>>(),
        [(0, 0), (63, 64), (129, 130)]
    );
    assert_eq!(uses.visible_paths.positions().count(), 0);
    assert_eq!(impact.last().unwrap(), &(0..131).collect::<Vec<_>>());
    assert!(
        positions(br#"{"sources":[],"AuxAudioDevice1":{"id":"wasapi_input_capture"}}"#)[0]
            .is_empty()
    );
}
