use studio_import_obs::{ImportError, index_scenes};

#[test]
fn extracts_only_scenes_and_locates_missing_names() {
    let index = index_scenes(include_bytes!("../../../tests/fixtures/obs-scenes.json")).unwrap();
    let names: Vec<_> = index.scenes.iter().map(|s| s.name.as_str()).collect();
    assert_eq!(names, ["開場", "Studio"]);
    assert_eq!(index.unnamed_scenes, [2]);
}

#[test]
fn rejects_invalid_collections() {
    assert_eq!(index_scenes(b"{"), Err(ImportError::InvalidJson));
    assert_eq!(index_scenes(b"{}"), Err(ImportError::MissingSources));
    assert_eq!(
        index_scenes(&vec![0; 1024 * 1024 + 1]),
        Err(ImportError::TooLarge)
    );
}

#[test]
fn uuid_takes_priority_and_never_falls_back_to_an_unrelated_source() {
    use studio_import_obs::{Reference::*, audit};
    let report = audit(include_bytes!(
        "../../../tests/fixtures/obs-references.json"
    ))
    .unwrap();
    assert_eq!(
        report[0].items,
        [
            Source(2),
            Ambiguous,
            Missing,
            Source(4),
            Source(1),
            GroupBackup
        ]
    );
    assert_eq!(report[1].items, [Source(2), Cycle(0)]);
}

#[test]
fn duplicate_ids_are_reported_even_if_names_are_unique() {
    use studio_import_obs::{Reference, audit};
    let report = audit(
        br#"{"sources":[
        {"id":"scene","uuid":"id","settings":{"items":[{"source_uuid":"id","name":"logo"}]}},
        {"id":"image_source","uuid":"id","name":"logo"}
    ]}"#,
    )
    .unwrap();
    assert!(report.iter().all(|s| s.duplicate_uuid));
    assert_eq!(report[0].items, [Reference::Ambiguous]);
}

#[test]
fn malformed_items_and_extreme_inputs_are_rejected() {
    use studio_import_obs::audit;
    assert_eq!(
        audit(br#"{"sources":[{"id":"scene","settings":{"items":{}}}]}"#).unwrap_err(),
        ImportError::InvalidItems(0)
    );
    let nested = format!("{}0{}", "[".repeat(49), "]".repeat(49));
    let long = format!(r#""{}""#, "a".repeat(65537));
    let many = format!("[{}0]", "0,".repeat(50_000));
    for input in [nested, long, many] {
        assert_eq!(
            audit(input.as_bytes()).unwrap_err(),
            ImportError::LimitExceeded
        );
    }
}

#[test]
fn ordered_scenes_share_an_unbound_device_with_independent_layer_state() {
    use studio_core::scene::{SceneId, SourceId, SourceKind};
    let input = include_bytes!("../../../tests/fixtures/obs-references.json");
    let project = studio_import_obs::draft(input).unwrap().project;
    assert_eq!(project.order, [SceneId(1), SceneId(0)]);
    assert!(
        matches!(project.sources[2].kind, SourceKind::UnboundVideo(input)
        if input.role == studio_core::scene::VideoRole::Camera && input.cursor.is_none())
    );
    let a = &project.scenes[0].items;
    let b = &project.scenes[1].items;
    assert_eq!(a.len(), 5); // No group backup in the editable layers.
    assert_eq!(a[0].source, Some(SourceId(2)));
    assert_eq!(a[0].source, b[0].source);
    assert_ne!(a[0].id, b[0].id);
    assert!(!a[0].visible && a[0].locked);
    assert!(b[0].visible && !b[0].locked);
    assert_eq!(a[1].source, None);
    assert_eq!(a[2].source, None);
    assert_eq!(a[3].source, Some(SourceId(4)));
    assert_eq!(b[1].source, None); // The cycle is broken.
    assert_eq!(index_scenes(input).unwrap().scenes[0].name, "休息");
}

#[test]
fn partial_order_keeps_each_scene_once_and_excludes_groups() {
    use studio_core::scene::SceneId;
    use studio_import_obs::{OrderIssue::*, draft};
    let import = draft(br#"{
        "scene_order":[{"uuid":"b"},{"name":"twins"},{"uuid":"b"},{"name":"group"},{"name":"other","uuid":"removed"}],
        "sources":[
          {"id":"scene","name":"twins","uuid":"a"},
          {"id":"group","name":"group"},
          {"id":"scene","name":"twins","uuid":"b"},
          {"id":"scene","name":"other"}
        ]
    }"#).unwrap();
    assert_eq!(import.project.order, [SceneId(2), SceneId(0), SceneId(3)]);
    assert_eq!(
        import.order_issues,
        [(1, Ambiguous), (2, Duplicate), (3, Missing), (4, Missing)]
    );
}

#[test]
fn malformed_visibility_never_defaults_to_visible() {
    let result = studio_import_obs::draft(
        br#"{"sources":[{"id":"scene","settings":{"items":[{"visible":"false"}]}}]}"#,
    );
    assert_eq!(result.unwrap_err(), ImportError::InvalidItem(0, 0));
    assert_eq!(
        studio_import_obs::draft(br#"{"sources":[],"scene_order":{}}"#).unwrap_err(),
        ImportError::InvalidSceneOrder
    );
}

#[test]
fn separate_groups_resolve_without_duplicating_backup_layers() {
    use studio_core::scene::{SceneId, SourceId, SourceKind};
    use studio_import_obs::{Origin, draft};
    let draft = draft(include_bytes!("../../../tests/fixtures/obs-groups.json")).unwrap();
    let project = draft.project;
    assert_eq!(draft.reports[2].origin, Origin::Group(0));
    assert_eq!(project.order, [SceneId(0)]);
    assert_eq!(project.scenes[0].items.len(), 1);
    assert_eq!(project.scenes[0].items[0].source, Some(SourceId(2)));
    assert_eq!(project.sources[2].kind, SourceKind::Group(SceneId(1)));
    assert_eq!(project.scenes[1].items[0].source, Some(SourceId(1)));
    assert!(project.scenes[1].items[0].locked);
}

#[test]
fn reject_non_group_entries_in_group_table() {
    let draft = studio_import_obs::draft(br#"{"sources":[],"groups":[{"id":"scene"}]}"#);
    assert_eq!(draft.unwrap_err(), ImportError::InvalidGroup(0));
}

#[test]
fn shared_global_audio_preserves_mute_and_gain_without_device_settings() {
    use studio_core::scene::{AudioRole, SourceId};
    let project = studio_import_obs::draft(include_bytes!(
        "../../../tests/fixtures/obs-global-audio.json"
    ))
    .unwrap()
    .project;
    let inputs: Vec<_> = project.global_audio().collect();
    assert_eq!(inputs.len(), 2);
    let (system_id, system) = inputs[0];
    assert_eq!(system_id, SourceId(2));
    assert_eq!(system.role, AudioRole::System);
    assert_eq!(system.gain, 1.0);
    assert!(!system.muted);
    let (mic_id, mic) = inputs[1];
    assert_eq!(mic.role, AudioRole::Microphone);
    assert_eq!(mic_id, SourceId(3));
    assert_eq!(mic.gain, 0.5);
    assert!(mic.muted);
    for scene in &project.scenes {
        assert_eq!(scene.items[0].source, Some(mic_id));
    }
    assert!(!format!("{project:?}").contains("private-device"));
}

#[test]
fn duplicate_or_unknown_global_audio_is_never_scheduled() {
    let draft = studio_import_obs::draft(
        br#"{
        "sources":[],
        "AuxAudioDevice1":{"id":"pulse_input_capture","uuid":"mic"},
        "AuxAudioDevice2":{"id":"pulse_input_capture","uuid":"mic"},
        "AuxAudioDevice3":{"id":"vendor_plugin"}
    }"#,
    )
    .unwrap();
    assert!(draft.project.global_audio().next().is_none());
    assert!(draft.reports[0].duplicate_uuid && draft.reports[1].duplicate_uuid);
    assert_eq!(
        draft.reports[2].support,
        studio_import_obs::Support::Unsupported
    );
}

#[test]
fn reject_invalid_global_audio_settings() {
    for field in [r#""volume":-1"#, r#""volume":1e100"#, r#""muted":"no""#] {
        let json = format!(
            r#"{{"sources":[],"AuxAudioDevice1":{{"id":"coreaudio_input_capture",{field}}}}}"#
        );
        assert_eq!(
            studio_import_obs::draft(json.as_bytes()).unwrap_err(),
            ImportError::InvalidAudio("AuxAudioDevice1")
        );
    }
}
