use serde_json::json;
use studio_import_obs::draft;

#[test]
fn count_saved_layers_and_separate_unresolved_placeholders_from_backups() {
    let summary = draft(include_bytes!(
        "../../../tests/fixtures/obs-references.json"
    ))
    .unwrap()
    .summary(None);
    assert_eq!(
        summary,
        json!({
            "schema": 1, "format": "legacy", "canvas_known": false,
            "findings": {"approximate":0,"converted":2,"reassign":5,"unsupported":2},
            "global_audio_slots":0, "group_backups":1, "groups":0, "hidden":1, "layers":7,
            "locked":1, "multi_scene_sources":2, "scenes":2, "sources":5, "unresolved":3,
            "reasons":{"AmbiguousReference":1, "Cycle":1, "LocalDevice":1,
                "MissingReference":1, "SceneStructure":2, "UncheckedImage":1,
                "UnknownCanvas":1, "BrowserSource":1}
        })
    );
}

#[test]
fn global_slots_are_distinct_from_layers_and_include_unresolved_devices() {
    let input = br#"{"sources":[{"id":"scene"},{"id":"scene"}],
        "DesktopAudioDevice1":{"id":"private-plugin","settings":{"device_id":"secret"}}}"#;
    let summary = draft(input).unwrap().summary(None);
    assert_eq!(summary["global_audio_slots"], 1);
    assert_eq!(summary["layers"], 0);
    assert_eq!(summary["multi_scene_sources"], 1);
    assert_eq!(summary["sources"], 3);
    assert!(!summary.to_string().contains("private-plugin"));
    assert!(!summary.to_string().contains("secret"));
}
