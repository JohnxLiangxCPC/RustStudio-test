use serde_json::json;
use studio_core::scene::{SourceId, SourceKind, VideoInput, VideoRole};
use studio_import_obs::{ImportError, Status, Support, draft};

const INPUTS: &[u8] = include_bytes!("../../../tests/fixtures/obs-video-inputs.json");

#[test]
fn visible_membership_is_independent_of_canvas_order_and_unresolved_siblings() {
    let mut data: serde_json::Value = serde_json::from_slice(INPUTS).unwrap();
    data.as_object_mut().unwrap().remove("resolution");
    let import = draft(data.to_string().as_bytes()).unwrap();
    let ids = |pos| {
        import
            .scene_video(pos)
            .unwrap()
            .into_iter()
            .map(|(id, _)| id.0)
            .collect::<Vec<_>>()
    };
    assert_eq!(ids(0), [2, 3, 4]);
    assert_eq!(ids(1), [3]);
    assert!(import.scene_audio(0).unwrap().is_empty());
    assert_eq!(
        import.scene_video(2).unwrap_err(),
        studio_core::scene::PlanError::InvalidPosition(2)
    );
    // A backup cannot make a hidden group's window visible.
    data["sources"][1]["settings"]["items"][2]["visible"] = false.into();
    let hidden = draft(data.to_string().as_bytes()).unwrap();
    assert_eq!(hidden.scene_video(0).unwrap().len(), 2);
    assert_eq!(
        hidden.review(None).sources[4]
            .affected
            .positions()
            .collect::<Vec<_>>(),
        [0]
    );
}

#[test]
fn share_the_camera_preserve_each_placement_and_keep_devices_inert() {
    let import = draft(INPUTS).unwrap();
    let project = &import.project;
    let teaching = &project.scenes[project.order[0].0];
    let pause = &project.scenes[project.order[1].0];
    let first = &teaching.items[1];
    let second = &pause.items[0];
    assert_eq!(first.source, Some(SourceId(2)));
    assert_eq!(second.source, first.source);
    assert_ne!(first.layout, second.layout);
    assert!(first.visible && first.locked && !second.visible && !second.locked);
    assert!(!format!("{import:?}").contains("private-"));
    let review = import.review(None);
    for (id, role, cursor, hint) in [
        (2, VideoRole::Camera, None, "camera"),
        (3, VideoRole::Display, Some(false), "display"),
        (4, VideoRole::Window, Some(true), "window"),
    ] {
        assert_eq!(
            project.sources[id].kind,
            SourceKind::UnboundVideo(VideoInput { role, cursor })
        );
        let finding = &review.sources[id].findings[0];
        assert_eq!(finding.status, Status::Reassign);
        assert!(finding.action.contains(hint));
    }
    assert_eq!(
        review.sources[2].affected.positions().collect::<Vec<_>>(),
        [0, 1]
    );
    assert_eq!(project.sources[5].kind, SourceKind::Unsupported);
    assert!(import.static_preview(1).is_err());
    assert!(!format!("{review:?}").contains("講者"));
}

#[test]
fn translate_known_revisions_without_inferring_the_target_from_private_settings() {
    use VideoRole::*;
    for (kind, role, cursor) in [
        ("macos-avcapture", Camera, None),
        ("macos-avcapture-fast", Camera, None),
        ("v4l2_input", Camera, None),
        ("pipewire-camera-source", Camera, None),
        ("xshm_input", Display, Some(true)),
        ("xshm_input_v2", Display, Some(true)),
        ("xcomposite_input", Window, Some(true)),
        ("display_capture", Display, Some(true)),
        ("screen_capture", Display, Some(true)),
        ("pipewire-desktop-capture-source", Display, Some(false)),
        ("pipewire-window-capture-source", Window, Some(false)),
        (
            "pipewire-screen-capture-source",
            DisplayOrWindow,
            Some(false),
        ),
    ] {
        let source = json!({"id":kind,"versioned_id":kind,"settings":{
            "show_cursor":true,"ShowCursor":false,"RestoreToken":"private-token",
            "window":"private-title","device_id":"private-device"
        }});
        let bytes = serde_json::to_vec(&json!({"sources":[source]})).unwrap();
        let import = draft(&bytes).unwrap();
        assert_eq!(
            import.project.sources[0].kind,
            SourceKind::UnboundVideo(VideoInput { role, cursor }),
            "{kind}"
        );
        assert!(!format!("{import:?}").contains("private-"));
    }
}

#[test]
fn mac_application_window_and_crop_never_widen_to_an_entire_display() {
    for (kind, field, mode, role) in [
        ("screen_capture", "type", 0, VideoRole::Display),
        ("screen_capture", "type", 1, VideoRole::Window),
        ("screen_capture", "type", 2, VideoRole::Application),
        ("display_capture", "crop_mode", 1, VideoRole::DisplayRegion),
        ("display_capture", "crop_mode", 2, VideoRole::DisplayRegion),
        ("display_capture", "crop_mode", 3, VideoRole::DisplayRegion),
    ] {
        let input = json!({"sources":[{"id":kind,"settings":{field:mode}}]});
        let import = draft(input.to_string().as_bytes()).unwrap();
        assert_eq!(
            import.project.sources[0].kind,
            SourceKind::UnboundVideo(VideoInput { role, cursor: None })
        );
        assert_eq!(
            import.review(None).sources[0].review_before_output,
            role == VideoRole::DisplayRegion
        );
    }
}

#[test]
fn unknown_revisions_and_modes_never_turn_into_device_selections() {
    let input = json!({"sources":[
        {"id":"screen_capture","settings":{"type":3}},
        {"id":"display_capture","settings":{"crop_mode":4}},
        {"id":"xshm_input","versioned_id":"future"},
        {"id":"plugin","versioned_id":"dshow_input"},
        {"id":"game_capture"},
        {"id":"dshow_input","uuid":"dup"},
        {"id":"v4l2_input","uuid":"dup"}
    ],"AuxAudioDevice1":{"id":"window_capture"}});
    let import = draft(input.to_string().as_bytes()).unwrap();
    assert!(
        import.reports[..5]
            .iter()
            .all(|r| r.support == Support::Unsupported)
    );
    assert!(
        import
            .project
            .sources
            .iter()
            .all(|s| !matches!(s.kind, SourceKind::UnboundVideo(_)))
    );
    assert!(
        import.review(None).sources[7]
            .findings
            .iter()
            .any(|f| f.reason == "UnresolvedAudio")
    );
    for field in ["type", "show_cursor"] {
        let input = json!({"sources":[{"id":"screen_capture","settings":{field:"private"}}]});
        assert_eq!(
            draft(input.to_string().as_bytes()).unwrap_err(),
            ImportError::InvalidSetting(0, field)
        );
    }
}
