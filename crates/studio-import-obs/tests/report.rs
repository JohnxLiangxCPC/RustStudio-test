use serde_json::{Value, json};
use studio_import_obs::draft;

fn report(input: &[u8]) -> Value {
    let import = draft(input).unwrap();
    let mut bytes = Vec::new();
    import.review(None).write_json(&mut bytes).unwrap();
    assert!(bytes.ends_with(b"\n"));
    let text = std::str::from_utf8(&bytes).unwrap();
    assert_eq!(text.lines().count(), 1);
    for private in [
        "Private",
        "never-open",
        "custom_slide",
        "遮罩",
        "mask_filter",
    ] {
        assert!(!text.contains(private));
    }
    let output: Value = serde_json::from_slice(&bytes).unwrap();
    assert_eq!(output["schema"], 1);
    assert_eq!(output["type"], "obs-repairs");
    let mut reasons = json!({});
    let mut counts = json!({"converted":0,"reassign":0,"unsupported":0,"approximate":0});
    let issues = output["collection"].as_array().unwrap().iter().chain(
        output["sources"]
            .as_array()
            .unwrap()
            .iter()
            .flat_map(|s| s["findings"].as_array().unwrap()),
    );
    for issue in issues {
        let status = issue["status"].as_str().unwrap();
        counts[status] = json!(counts[status].as_u64().unwrap() + 1);
        let reason = issue["reason"].as_str().unwrap();
        reasons[reason] = json!(reasons[reason].as_u64().unwrap_or(0) + 1);
        assert!(!issue["action"].as_str().unwrap().is_empty());
    }
    let summary = import.summary(None);
    assert_eq!(counts, summary["findings"]);
    assert_eq!(reasons, summary["reasons"]);
    output
}

#[test]
fn transitions_keep_review_flags_and_original_positions_across_backups() {
    let value = report(include_bytes!(
        "../../../tests/fixtures/obs-transitions.json"
    ));
    let parts: Vec<_> = value["collection"]
        .as_array()
        .unwrap()
        .iter()
        .map(|f| &f["part"])
        .collect();
    assert_eq!(parts[0], &json!({"kind":"transition","index":0}));
    assert_eq!(
        parts[1],
        &json!({"kind":"current_transition","review_before_output":true})
    );
    assert_eq!(parts[2], &json!({"kind":"quick_transition","index":0}));
    assert_eq!(
        parts[5],
        &json!({"kind":"scene_override","index":0,"review_before_output":true})
    );
    let source = &value["sources"][0];
    assert_eq!(source["review_before_output"], true);
    for (i, field) in [(1, "show_transition"), (2, "hide_transition")] {
        assert_eq!(
            source["findings"][i]["part"],
            json!({"kind":"item","index":2,"field":field})
        );
    }
}

#[test]
fn nested_filter_paths_and_shared_scene_ranges_survive_export() {
    let filters = report(include_bytes!("../../../tests/fixtures/obs-filters.json"));
    assert!(
        filters["sources"][2]["findings"]
            .as_array()
            .unwrap()
            .iter()
            .any(|f| f["part"] == json!({"kind":"filter","path":[1,0]}))
    );
    let mut sources = vec![json!({"id":"dshow_input","uuid":"camera"})];
    for i in 0..131 {
        let items = if [0, 63, 64, 129, 130].contains(&i) {
            json!([{"source_uuid":"camera","visible":false}])
        } else {
            json!([])
        };
        sources.push(json!({"id":"scene","settings":{"items":items}}));
    }
    let data = json!({"sources":sources,"AuxAudioDevice1":{"id":"wasapi_input_capture"}});
    let output = report(&serde_json::to_vec(&data).unwrap());
    assert_eq!(
        output["sources"][0]["scene_ranges"],
        json!([[0, 0], [63, 64], [129, 130]])
    );
    assert_eq!(output["sources"][132]["scene_ranges"], json!([[0, 130]]));
}

#[test]
fn incomplete_writes_are_errors() {
    let import = draft(include_bytes!("../../../tests/fixtures/obs-teaching.json")).unwrap();
    let mut short = [0; 16];
    assert!(
        import
            .review(None)
            .write_json(&mut short.as_mut_slice())
            .is_err()
    );
}
