use studio_import_obs::{ImportError, Part, Status, Visibility, draft};

const FIXTURE: &[u8] = include_bytes!("../../../tests/fixtures/obs-transitions.json");

#[test]
fn retain_show_and_hide_separately_on_repeated_hidden_layer() {
    let draft = draft(FIXTURE).unwrap();
    let effects = &draft.reports[0].transitions;
    assert_eq!(effects.len(), 2);
    assert_eq!(effects[0].name.as_deref(), Some("Private intro"));
    assert_eq!(effects[0].kind, "custom_slide");
    assert_eq!(effects[0].duration_ms, 350);
    assert_eq!(effects[1].duration_ms, 125);
    let review = draft.review(None);
    assert!(review.sources[0].review_before_output);
    assert!(!review.sources[1].review_before_output);
    for visibility in [Visibility::Show, Visibility::Hide] {
        assert!(review.sources[0].findings.iter().any(|issue| {
            issue.part == Part::ItemTransition(2, visibility) && issue.status == Status::Unsupported
        }));
    }
}

#[test]
fn reject_invalid_visibility_effect_at_its_original_position() {
    for value in [
        r#"{"id":123}"#,
        r#"{"id":"x","duration":-1}"#,
        r#"{"id":"x","duration":4294967296}"#,
        "[]",
    ] {
        let json = format!(
            r#"{{"sources":[{{"id":"scene","settings":{{"items":[{{"hide_transition":{value}}}]}}}}]}}"#
        );
        assert_eq!(
            draft(json.as_bytes()).unwrap_err(),
            ImportError::InvalidItemTransition(0, 0, Visibility::Hide)
        );
    }
}

#[test]
fn resolve_configured_transition_by_exact_unique_name() {
    use studio_import_obs::TransitionTarget::*;
    let draft = draft(FIXTURE).unwrap();
    let transitions = &draft.transitions;
    assert_eq!(transitions.configured[0].kind, "custom_wipe");
    let current = transitions.current.as_ref().unwrap();
    assert_eq!(current.target, Configured(0));
    assert_eq!(current.duration_ms, 425);
    let review = draft.review(None);
    assert!(
        review
            .collection
            .iter()
            .any(|f| f.part == Part::Transition(0) && f.status == Status::Unsupported)
    );
    assert!(
        review
            .collection
            .iter()
            .any(|f| f.part == Part::CurrentTransition && f.status == Status::Reassign)
    );
}

#[test]
fn unlisted_and_duplicate_names_never_guess_an_effect() {
    use studio_import_obs::TransitionTarget::*;
    let duplicate = draft(br#"{"sources":[],"transitions":[{"id":"a","name":"X"},{"id":"b","name":"X"}],"current_transition":"X","transition_duration":0}"#).unwrap();
    let current = duplicate.transitions.current.unwrap();
    assert_eq!(current.target, Ambiguous);
    assert_eq!(current.duration_ms, 300);
    let builtin = draft(br#"{"sources":[],"current_transition":"Fade"}"#).unwrap();
    let current = builtin.transitions.current.unwrap();
    assert_eq!(current.target, Unlisted);
    assert_eq!(current.duration_ms, 300);
    assert!(
        draft(br#"{"sources":[],"current_transition":""}"#)
            .unwrap()
            .transitions
            .current
            .is_none()
    );
}

#[test]
fn reject_malformed_collection_effects_without_returning_settings() {
    for (raw, error) in [
        (r#""transitions":{}"#, ImportError::InvalidTransitions),
        (
            r#""transitions":[{"id":"a"},{}]"#,
            ImportError::InvalidTransition(1),
        ),
        (
            r#""current_transition":"x","transition_duration":-1"#,
            ImportError::InvalidCurrentTransition,
        ),
    ] {
        let json = format!(r#"{{"sources":[],{raw}}}"#);
        assert_eq!(draft(json.as_bytes()).unwrap_err(), error);
    }
}

#[test]
fn quick_transitions_keep_local_duration_and_black_output_intent() {
    use studio_import_obs::TransitionTarget::*;
    let import = draft(FIXTURE).unwrap();
    let quick = &import.transitions.quick;
    assert_eq!(quick.len(), 2);
    assert_eq!(quick[0].selection.target, Configured(0));
    assert_eq!(quick[0].selection.duration_ms, 154);
    assert!(!quick[0].fade_to_black);
    assert!(quick[1].fade_to_black);
    assert_eq!(quick[1].selection.target, Unlisted);
    assert!(
        import
            .review(None)
            .collection
            .iter()
            .any(|f| f.part == Part::QuickTransition(1) && f.reason == "FadeToBlack")
    );
}

#[test]
fn diagnose_unbound_quick_effects_and_reject_invalid_flags() {
    let import =
        draft(br#"{"sources":[],"quick_transitions":[{"name":"x"},{"name":"y","id":0}]}"#).unwrap();
    assert_eq!(
        import
            .review(None)
            .collection
            .iter()
            .filter(|f| f.reason == "MissingShortcutId")
            .count(),
        2
    );
    assert_eq!(
        draft(
            br#"{"sources":[],"quick_transitions":[{"name":"ok"},{"name":"x","fade_to_black":1}]}"#
        )
        .unwrap_err(),
        ImportError::InvalidQuickTransition(1)
    );
    assert_eq!(
        draft(br#"{"sources":[],"quick_transitions":true}"#).unwrap_err(),
        ImportError::InvalidQuickTransitions
    );
}

#[test]
fn scene_overrides_follow_scene_order_without_spreading_to_parent_scenes() {
    use studio_core::scene::SourceId;
    use studio_import_obs::TransitionTarget::*;
    let import = draft(br#"{
        "scene_order":[{"name":"parent"},{"name":"nested"}],
        "transitions":[{"id":"custom","name":"X"}],
        "sources":[
            {"id":"scene","name":"nested","private_settings":{"transition":"X","transition_duration":0}},
            {"id":"scene","name":"parent","settings":{"items":[{"name":"nested"}]},"private_settings":{"transition":""}},
            {"id":"scene","name":"last","private_settings":{"transition":"Fade"}},
            {"id":"plugin","private_settings":{"transition":false}}
        ],
        "groups":[{"id":"group","private_settings":{"transition":"X"}}]
    }"#).unwrap();
    let overrides = &import.transitions.overrides;
    assert_eq!(overrides.len(), 2);
    assert_eq!(overrides[&SourceId(0)].duration_ms, 0);
    assert_eq!(overrides[&SourceId(0)].target, Configured(0));
    assert_eq!(overrides[&SourceId(2)].duration_ms, 300);
    assert_eq!(overrides[&SourceId(2)].target, Unlisted);
    let review = import.review(None);
    let positions = review
        .collection
        .iter()
        .filter_map(|f| match f.part {
            Part::SceneOverride(pos) => Some(pos),
            _ => None,
        })
        .collect::<Vec<_>>();
    assert_eq!(positions, [1, 2]);
}

#[test]
fn malformed_scene_override_reports_the_source_position() {
    for raw in [
        r#"{"transition":true}"#,
        r#"{"transition":"x","transition_duration":1.5}"#,
    ] {
        let json = format!(
            r#"{{"sources":[{{"id":"plugin"}},{{"id":"scene","private_settings":{raw}}}]}}"#
        );
        assert_eq!(
            draft(json.as_bytes()).unwrap_err(),
            ImportError::InvalidTransitionOverride(1)
        );
    }
}
