//! Synthetic two-scene transfer from section 5.2 of the plan.
use studio_core::scene::{
    AudioRole, Canvas, SourceId, SourceKind, StaticImage, TextContent, VideoRole,
};
use studio_import_obs::{PreviewError, Status, draft};

const COLLECTION: &[u8] = include_bytes!("../../../tests/fixtures/obs-teaching.json");

#[test]
fn teaching_and_break_share_devices_and_one_logo_without_opening_them() {
    let mut import = draft(COLLECTION).unwrap();
    assert_eq!(import.summary(None)["multi_scene_sources"], 3);
    let review = import.review(None);
    for source in &review.sources[..3] {
        assert_eq!(source.affected.positions().collect::<Vec<_>>(), [0, 1]);
        assert_eq!(source.findings[0].status, Status::Reassign);
    }
    for (index, name) in ["教學", "休息"].iter().enumerate() {
        let scene = &import.project.scenes[import.project.order[index].0];
        assert_eq!(&scene.name, name);
        let audio = import.scene_audio(index).unwrap();
        let video = import.scene_video(index).unwrap();
        assert_eq!((audio.len(), video.len()), (1, 1));
        let (mic, input) = audio[0];
        assert_eq!(
            (mic, input.role, input.gain, input.muted),
            (SourceId(0), AudioRole::Microphone, 0.75, false)
        );
        assert_eq!(
            (video[0].0, video[0].1.role),
            (SourceId(1), VideoRole::Camera)
        );
        assert_eq!(scene.items[2].source, Some(SourceId(2)));
        assert_eq!(scene.items[2].locked, index == 0);
    }
    let logo = StaticImage::new(Canvas::new(1, 1).unwrap(), vec![[255, 0, 0, 128]]).unwrap();
    import.project.bind_image(SourceId(2), logo).unwrap();
    assert_eq!(import.project.images.pixel_count(), 1);
    assert_eq!(
        import.review(None).sources[2].findings[0].reason,
        "LinearAlpha"
    );
    for index in [0, 1] {
        assert!(matches!(
            import.preview_images(index),
            Err(PreviewError::UnboundVideo {
                source: SourceId(1),
                role: VideoRole::Camera,
                ..
            })
        ));
    }
}

#[test]
fn title_and_browser_are_scoped_to_the_lesson_and_settings_stay_private() {
    let import = draft(COLLECTION).unwrap();
    let SourceKind::Text(title) = &import.project.sources[3].kind else {
        panic!()
    };
    assert_eq!(title.content, TextContent::Inline("歡迎參加課程".into()));
    assert_eq!(import.project.sources[4].kind, SourceKind::Unsupported);
    let review = import.review(None);
    assert_eq!(review.sources[3].findings[0].status, Status::Approximate);
    assert_eq!(review.sources[4].findings[0].status, Status::Unsupported);
    for source in &review.sources[3..=4] {
        assert_eq!(source.affected.positions().collect::<Vec<_>>(), [0]);
    }
    for report in [
        format!("{:?}", import.project),
        format!("{review:?}"),
        import.summary(None).to_string(),
    ] {
        assert!(!report.contains("private-"));
        assert!(!report.contains("example.invalid"));
    }
}
