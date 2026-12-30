use serde_json::json;
use studio_core::scene::{AudioInput, AudioRole, AudioScope, SourceId, SourceKind};
use studio_import_obs::{ImportError, Support, draft};

const COLLECTION: &[u8] = include_bytes!("../../../tests/fixtures/obs-scene-audio.json");

#[test]
fn switch_compares_each_source_once_even_when_roles_match() {
    use studio_core::scene::PlanError;
    use studio_import_obs::{InputChange::*, SceneInput};

    let input = json!({"sources":[
        {"id":"scene","name":"first","settings":{"items":[
            {"name":"cam","visible":true},{"name":"cam","visible":true},
            {"name":"first mic","visible":true},{"name":"second mic","visible":false}
        ]}},
        {"id":"scene","name":"second","settings":{"items":[
            {"name":"group","visible":true},{"name":"first mic","visible":true,"group_item_backup":true}
        ]}},
        {"id":"dshow_input","name":"cam","settings":{"video_device_id":"private-camera"}},
        {"id":"pulse_input_capture","name":"first mic","muted":true},
        {"id":"pulse_input_capture","name":"second mic"},
        {"id":"window_capture","name":"unused"},
        {"id":"browser_source","name":"unknown"}
    ],"groups":[{"id":"group","name":"group","settings":{"items":[
        {"name":"cam","visible":true},{"name":"second mic","visible":true},
        {"name":"unknown","visible":true}
    ]}}],"DesktopAudioDevice1":{"id":"wasapi_output_capture"}});
    let import = draft(input.to_string().as_bytes()).unwrap();
    let pairs = |from, to| {
        import
            .scene_switch(from, to)
            .unwrap()
            .into_iter()
            .map(|entry| (entry.id.0, entry.change))
            .collect::<Vec<_>>()
    };
    assert_eq!(
        pairs(0, 1),
        [(2, Shared), (3, Leaving), (4, Entering), (8, Shared)]
    );
    assert_eq!(
        pairs(1, 0),
        [(2, Shared), (3, Entering), (4, Leaving), (8, Shared)]
    );
    assert_eq!(pairs(0, 0), [(2, Shared), (3, Shared), (8, Shared)]);
    let rows = import.scene_switch(0, 1).unwrap();
    assert!(matches!(rows[0].input, SceneInput::Video(_)));
    assert!(matches!(rows[1].input, SceneInput::Audio(a) if a.muted));
    assert!(matches!(rows[3].input, SceneInput::Audio(a) if a.scope == AudioScope::Global));
    for (from, to) in [(0, 2), (2, 0)] {
        assert_eq!(
            import.scene_switch(from, to),
            Err(PlanError::InvalidPosition(2))
        );
    }
}

#[test]
fn scene_audio_deduplicates_by_source_across_visible_groups_and_nested_scenes() {
    let import = draft(COLLECTION).unwrap();
    let ids = |i| {
        import
            .scene_audio(i)
            .unwrap()
            .into_iter()
            .map(|(id, _)| id.0)
            .collect::<Vec<_>>()
    };
    assert_eq!(ids(0), [2, 3, 6]);
    assert!(import.scene_audio(0).unwrap()[0].1.muted);
    assert_eq!(ids(1), [6]);
    assert_eq!(
        import.scene_audio(2).unwrap_err(),
        studio_core::scene::PlanError::InvalidPosition(2)
    );
}

#[test]
fn audio_inventory_needs_no_canvas_and_ignores_cut_cycles_backups_and_hidden_paths() {
    let input = json!({"sources":[
        {"id":"scene","name":"first","settings":{"items":[
            {"name":"second","visible":false}, {"name":"mic","group_item_backup":true},
            {"name":"global","visible":false},{"visible":true,"name":"removed"}
        ]}},
        {"id":"scene","name":"second","settings":{"items":[
            {"visible":true,"name":"first"}, {"visible":true,"name":"mic"}, {"visible":true,"name":"mic"}, {"visible":true,"name":"another"}
        ]}},
        {"id":"pulse_input_capture","name":"mic"},
        {"id":"pulse_input_capture","name":"another"}
    ],"AuxAudioDevice1":{"id":"coreaudio_input_capture","name":"global"},
      "AuxAudioDevice2":{"id":"unknown"}});
    let import = draft(input.to_string().as_bytes()).unwrap();
    let ids = |i| {
        import
            .scene_audio(i)
            .unwrap()
            .into_iter()
            .map(|(id, _)| id.0)
            .collect::<Vec<_>>()
    };
    assert_eq!(ids(0), [4]);
    assert_eq!(ids(1), [2, 3, 4]);
}

#[test]
fn audio_layers_have_no_pixels_and_do_not_change_group_dimensions() {
    let import = draft(COLLECTION).unwrap();
    for position in 0..2 {
        let preview = import.static_preview(position).unwrap();
        assert_eq!(preview.pixels, vec![[255, 0, 0, 255]; 48]);
    }
    let plan = import.project.render_plan(0).unwrap();
    assert_eq!(plan.root().commands.len(), 2);
    assert!(
        plan.passes()
            .iter()
            .flat_map(|pass| &pass.commands)
            .all(|cmd| { !matches!(cmd.source, Some(SourceId(2 | 3 | 6))) })
    );
}

#[test]
fn nested_audio_only_groups_can_be_silent_but_unknown_visuals_still_block() {
    let mut data = json!({
        "resolution":{"x":2,"y":1},
        "sources":[
            {"id":"scene","settings":{"items":[{"visible":true,"name":"outer"}]}},
            {"id":"pulse_input_capture","name":"mic"}
        ],
        "groups":[
            {"id":"group","name":"outer","settings":{"items":[{"visible":true,"name":"inner"}]}},
            {"id":"group","name":"inner","settings":{"items":[{"visible":true,"name":"mic"}]}}
        ]
    });
    let render = |value: &serde_json::Value| {
        draft(value.to_string().as_bytes())
            .unwrap()
            .static_preview(0)
    };
    assert_eq!(render(&data).unwrap().pixels, vec![[0; 4]; 2]);
    data["sources"][1]["id"] = json!("dshow_input");
    assert_eq!(
        render(&data).unwrap_err(),
        studio_import_obs::PreviewError::UnboundVideo {
            container: SourceId(3),
            item: 0,
            source: SourceId(1),
            role: studio_core::scene::VideoRole::Camera,
        }
    );
    data["sources"][1]["id"] = json!("browser_source");
    assert_eq!(
        render(&data).unwrap_err(),
        studio_import_obs::PreviewError::Browser {
            container: SourceId(3),
            item: 0,
            source: SourceId(1),
        }
    );
    data["sources"][1]["id"] = json!("vendor");
    assert_eq!(
        render(&data).unwrap_err(),
        studio_import_obs::PreviewError::Layer {
            container: SourceId(3),
            item: 0,
            source: SourceId(1),
            reason: studio_core::scene::Placeholder::UnsupportedSource,
        }
    );
    data["groups"][1]["settings"]["items"] = json!([]);
    assert!(render(&data).is_err());
}

#[test]
fn filtering_an_audio_input_still_requires_review_before_preview() {
    let mut data: serde_json::Value = serde_json::from_slice(COLLECTION).unwrap();
    data["sources"][2]["filters"] = json!([{"id":"plugin"}]);
    let import = draft(data.to_string().as_bytes()).unwrap();
    assert_eq!(
        import.static_preview(0).unwrap_err(),
        studio_import_obs::PreviewError::ReviewRequired(SourceId(2))
    );
    assert!(import.static_preview(1).is_ok());
}

#[test]
fn shared_audio_belongs_to_the_source_and_has_no_device_identity() {
    let import = draft(COLLECTION).unwrap();
    let project = &import.project;
    let mic = SourceId(2);
    assert_eq!(
        project.sources[mic.0].kind,
        SourceKind::UnboundAudio(AudioInput {
            role: AudioRole::Microphone,
            scope: AudioScope::Scene,
            gain: 0.25,
            muted: true,
        })
    );
    for (scene, item) in [(0, 0), (1, 1), (2, 0)] {
        assert_eq!(project.scenes[scene].items[item].source, Some(mic));
    }
    assert_eq!(
        project.global_audio().map(|(id, _)| id).collect::<Vec<_>>(),
        [SourceId(6)]
    );
    assert!(!format!("{project:?}").contains("private-"));
    assert_eq!(
        import.review(None).sources[2]
            .affected
            .positions()
            .collect::<Vec<_>>(),
        [0, 1]
    );
}

#[test]
fn capture_backends_share_roles_and_defaults_across_host_platforms() {
    for backend in ["wasapi", "coreaudio", "pulse"] {
        for (direction, role) in [
            ("input", AudioRole::Microphone),
            ("output", AudioRole::System),
        ] {
            let id = format!("{backend}_{direction}_capture");
            let data = json!({"sources":[{"id":id,"versioned_id":id,"settings":{"volume":9,"muted":true}}]});
            let import = draft(data.to_string().as_bytes()).unwrap();
            assert_eq!(
                import.project.sources[0].kind,
                SourceKind::UnboundAudio(AudioInput {
                    role,
                    scope: AudioScope::Scene,
                    gain: 1.0,
                    muted: false,
                })
            );
            assert!(import.project.global_audio().next().is_none());
        }
    }
}

#[test]
fn reject_bad_mix_fields_without_echoing_their_values() {
    for (field, value) in [
        ("muted", json!(1)),
        ("volume", json!("private")),
        ("volume", json!(-1e-80)),
        ("volume", json!(1e100)),
        ("volume", json!(null)),
    ] {
        let input = json!({"sources":[{"id":"scene"},{"id":"pulse_input_capture",field:value}]});
        assert_eq!(
            draft(input.to_string().as_bytes()).unwrap_err(),
            ImportError::InvalidSetting(1, field)
        );
    }
}

#[test]
fn unknown_revisions_and_duplicate_identities_stay_out_of_audio() {
    let input = json!({"sources":[
        {"id":"coreaudio_input_capture","uuid":"same"},
        {"id":"pulse_input_capture","versioned_id":"vendor"},
        {"id":"vendor","versioned_id":"wasapi_input_capture"}
    ], "AuxAudioDevice1":{"id":"wasapi_input_capture","uuid":"same"}});
    let import = draft(input.to_string().as_bytes()).unwrap();
    assert!(
        import
            .project
            .sources
            .iter()
            .all(|s| !matches!(s.kind, SourceKind::UnboundAudio(_)))
    );
    assert!(import.reports[0].duplicate_uuid && import.reports[3].duplicate_uuid);
    assert_eq!(import.reports[1].support, Support::Unsupported);
    assert_eq!(import.reports[2].support, Support::Unsupported);
    assert!(
        import.review(None).sources[3]
            .findings
            .iter()
            .any(|f| f.reason == "UnresolvedAudio")
    );
}
