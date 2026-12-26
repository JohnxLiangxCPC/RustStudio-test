use serde_json::json;
use studio_core::scene::SourceKind;
use studio_import_obs::{Status, VideoPlaceholder, draft};

const COLLECTION: &[u8] = include_bytes!("../../../tests/fixtures/obs-video-placeholders.json");

#[test]
fn preview_checks_only_visible_placements_and_uses_the_original_nested_index() {
    use studio_core::scene::SourceId;
    use studio_import_obs::{PreviewError, PreviewNeed};
    let mut import = draft(COLLECTION).unwrap();
    let game = (
        SourceId(2),
        PreviewNeed::VideoPlaceholder(VideoPlaceholder::GameCapture),
    );
    let media = (
        SourceId(3),
        PreviewNeed::VideoPlaceholder(VideoPlaceholder::Media),
    );
    let playlist = (
        SourceId(4),
        PreviewNeed::VideoPlaceholder(VideoPlaceholder::Playlist),
    );
    assert_eq!(
        import.scene_preview(0).unwrap().sources,
        [game, media, playlist]
    );
    assert_eq!(import.scene_preview(1).unwrap().sources, [media]);
    assert_eq!(
        import.preview_images(0),
        Err(PreviewError::VideoPlaceholder {
            container: SourceId(0),
            item: 2,
            source: SourceId(4),
            kind: VideoPlaceholder::Playlist,
        })
    );
    import.project.scenes[0].items[2].visible = false;
    assert_eq!(
        import.preview_images(0),
        Err(PreviewError::VideoPlaceholder {
            container: SourceId(5),
            item: 1,
            source: SourceId(3),
            kind: VideoPlaceholder::Media,
        })
    );
    import.project.scenes[0].items[1].visible = false;
    assert_eq!(
        import.preview_images(0),
        Err(PreviewError::VideoPlaceholder {
            container: SourceId(0),
            item: 0,
            source: SourceId(2),
            kind: VideoPlaceholder::GameCapture,
        })
    );
}

#[test]
fn report_recognized_placeholders_without_rebinding_or_leaking_targets() {
    let import = draft(COLLECTION).unwrap();
    let review = import.review(None);
    let summary = import.summary(None);
    for (id, kind, reason, positions) in [
        (2, VideoPlaceholder::GameCapture, "GameCapture", vec![0, 1]),
        (3, VideoPlaceholder::Media, "MediaSource", vec![0, 1]),
        (4, VideoPlaceholder::Playlist, "MediaPlaylist", vec![0]),
    ] {
        assert_eq!(import.reports[id].video_placeholder, Some(kind));
        assert_eq!(import.project.sources[id].kind, SourceKind::Unsupported);
        let source = &review.sources[id];
        assert_eq!(source.affected.positions().collect::<Vec<_>>(), positions);
        assert_eq!(source.findings[0].status, Status::Unsupported);
        assert_eq!(source.findings[0].reason, reason);
        assert_eq!(summary["reasons"][reason], 1);
    }
    for position in 0..2 {
        assert!(import.scene_video(position).unwrap().is_empty());
        assert!(import.scene_audio(position).unwrap().is_empty());
    }
    let mut bytes = Vec::new();
    review.write_json(&mut bytes).unwrap();
    let text = String::from_utf8(bytes).unwrap();
    for secret in [
        "private",
        "ffmpeg_source",
        "game_capture",
        "vlc_source",
        "https://",
    ] {
        assert!(!text.contains(secret));
        assert!(!summary.to_string().contains(secret));
    }
}

#[test]
fn plugin_settings_global_slots_and_unrecognized_revisions_do_not_grant_a_type() {
    let data = json!({"sources":[
        {"id":"vendor","versioned_id":"game_capture","settings":{"window":"private"}},
        {"id":"ffmpeg_source","versioned_id":"ffmpeg_source_v99"},
        {"id":"vlc_source","versioned_id":true},
        {"id":"game_capture","versioned_id":"window_capture"}
    ],"AuxAudioDevice1":{"id":"ffmpeg_source"}});
    let import = draft(data.to_string().as_bytes()).unwrap();
    assert!(import.reports.iter().all(|r| r.video_placeholder.is_none()));
    assert!(import.reports.iter().all(|r| !r.is_unknown_placeholder()));
    assert_eq!(import.summary(None)["reasons"]["UnknownSource"], 5);
}
