//! Collections saved by OBS itself from the controlled seeds in obs-native.
use studio_core::scene::{Canvas, LayerLayout, SceneItem, SourceId, SourceKind};
use studio_import_obs::{Format, Reference, Visibility, draft, draft_with_canvas};

const LINUX_30: &[u8] = include_bytes!("../../../tests/fixtures/obs-native/linux-30.2.3.json");

#[test]
fn native_image_settings_keep_only_eligible_filename_hints() {
    use studio_core::scene::{ImageFormat, ImageHint};
    use studio_import_obs::ImageCatalog;
    let canvas = Canvas::new(1280, 720);
    let seed = draft_with_canvas(
        include_bytes!("../../../tests/fixtures/obs-native/image-seed.json"),
        canvas,
    )
    .unwrap();
    for (bytes, format) in [
        (
            include_bytes!("../../../tests/fixtures/obs-native/image-linux-30.2.3.json").as_slice(),
            Format::Legacy,
        ),
        (
            include_bytes!("../../../tests/fixtures/obs-native/image-linux-31.0.3.json").as_slice(),
            Format::Absolute,
        ),
    ] {
        let import = draft_with_canvas(bytes, canvas).unwrap();
        assert_eq!(import.format, format);
        assert_eq!(import.project, seed.project);
        let project = &import.project;
        assert_eq!(
            project.sources[0].kind,
            SourceKind::Image {
                hint: ImageHint::FileName {
                    name: "標誌.PNG".into(),
                    format: ImageFormat::Png
                },
                linear_alpha: true
            }
        );
        assert_eq!(
            project.sources[1].kind,
            SourceKind::Image {
                hint: ImageHint::BlockedLocation,
                linear_alpha: false
            }
        );
        assert_eq!(
            project.sources[2].kind,
            SourceKind::Image {
                hint: ImageHint::Missing,
                linear_alpha: false
            }
        );
        let main = &project.scenes[project.order[0].0].items;
        assert_eq!(
            main.iter().map(position).collect::<Vec<_>>(),
            [[16., 32.], [64., 48.], [128., 96.]]
        );
        assert!(main[0].locked);
        assert_eq!(
            import.preview_images(0).unwrap(),
            [SourceId(0), SourceId(1), SourceId(2)]
        );
        assert_eq!(import.preview_images(1).unwrap(), [SourceId(0)]);
        let directory = tempfile::tempdir().unwrap();
        let root = directory.path();
        std::fs::write(root.join("遮罩#1.png"), b"not an image").unwrap();
        std::fs::write(root.join("1.png"), b"not an image").unwrap();
        for (count, reason) in [
            (0, "MissingImage"),
            (1, "UnconfirmedImage"),
            (2, "DuplicateImageName"),
        ] {
            if count > 0 {
                let sub = root.join(count.to_string());
                std::fs::create_dir(&sub).unwrap();
                std::fs::write(sub.join("標誌.png"), b"not decoded").unwrap();
            }
            let assets = ImageCatalog::scan(root).unwrap();
            let review = import.review(Some(&assets));
            assert_eq!(review.sources[0].candidates, Some(count));
            assert_eq!(review.sources[0].findings[0].reason, reason);
            assert_eq!(review.sources[1].candidates, None);
            assert_eq!(review.sources[1].findings[0].reason, "NonlocalImage");
            assert_eq!(review.sources[2].candidates, None);
            assert_eq!(review.sources[2].findings[0].reason, "EmptyImage");
            let mut report = Vec::new();
            review.write_json(&mut report).unwrap();
            let report = String::from_utf8(report).unwrap();
            for private in ["素材", "遮罩", "標誌", "1.png", "教學"] {
                assert!(!report.contains(private));
            }
        }
    }
}

#[test]
fn saved_local_media_preserves_two_visible_placements_and_a_hidden_reference() {
    use studio_import_obs::{PreviewError, PreviewNeed, VideoPlaceholder};
    let canvas = Canvas::new(1280, 720);
    let seed = draft_with_canvas(
        include_bytes!("../../../tests/fixtures/obs-native/media-seed.json"),
        canvas,
    )
    .unwrap();
    for (bytes, format) in [
        (
            include_bytes!("../../../tests/fixtures/obs-native/media-linux-30.2.3.json").as_slice(),
            Format::Legacy,
        ),
        (
            include_bytes!("../../../tests/fixtures/obs-native/media-linux-31.0.3.json").as_slice(),
            Format::Absolute,
        ),
    ] {
        let import = draft_with_canvas(bytes, canvas).unwrap();
        assert_eq!(import.format, format);
        assert_eq!(import.project, seed.project);
        let project = &import.project;
        let id = SourceId(0);
        assert_eq!(project.sources[0].kind, SourceKind::Unsupported);
        let main = &project.scenes[project.order[0].0].items;
        let rest = &project.scenes[project.order[1].0].items;
        assert!(main.iter().chain(rest).all(|item| item.source == Some(id)));
        assert_eq!(
            main.iter().map(position).collect::<Vec<_>>(),
            [[32., 16.], [240., 80.]]
        );
        assert!(!main[0].locked && main[1].locked);
        assert_eq!(position(&rest[0]), [480., 240.]);
        assert!(!rest[0].visible);
        let uses = import.source_uses(id).unwrap();
        assert_eq!(uses.placements.len(), 3);
        assert_eq!(uses.scenes.ranges().collect::<Vec<_>>(), [(0, 1)]);
        assert_eq!(uses.visible_paths.ranges().collect::<Vec<_>>(), [(0, 0)]);
        assert_eq!(
            import.scene_preview(0).unwrap().sources,
            [(id, PreviewNeed::VideoPlaceholder(VideoPlaceholder::Media))]
        );
        assert_eq!(
            import.preview_images(0),
            Err(PreviewError::VideoPlaceholder {
                container: SourceId(1),
                item: 1,
                source: id,
                kind: VideoPlaceholder::Media,
            })
        );
        assert!(import.scene_preview(1).unwrap().sources.is_empty());
        assert!(
            import
                .static_preview(1)
                .unwrap()
                .pixels
                .iter()
                .all(|p| *p == [0; 4])
        );
        assert_eq!(import.summary(None)["reasons"]["MediaSource"], 1);
    }
}

#[test]
fn freetype_preserves_shared_text_and_independent_glyph_smoothing() {
    use studio_core::scene::TextContent;
    use studio_import_obs::{PreviewError, TextEffect};
    let canvas = Canvas::new(1280, 720);
    let seed = draft_with_canvas(
        include_bytes!("../../../tests/fixtures/obs-native/text-seed.json"),
        canvas,
    )
    .unwrap();
    for (bytes, format) in [
        (
            &include_bytes!("../../../tests/fixtures/obs-native/text-linux-30.2.3.json")[..],
            Format::Legacy,
        ),
        (
            &include_bytes!("../../../tests/fixtures/obs-native/text-linux-31.0.3.json")[..],
            Format::Absolute,
        ),
    ] {
        let import = draft_with_canvas(bytes, canvas).unwrap();
        assert_eq!(import.format, format);
        assert_eq!(import.project, seed.project);
        let project = &import.project;
        let items = &project.scenes[project.order[0].0].items;
        assert_eq!(
            items.iter().map(position).collect::<Vec<_>>(),
            [[24., 16.], [48., 184.], [640., 384.]]
        );
        assert_eq!(items[0].source, items[2].source);
        assert!(items[2].visible && items[2].locked);
        let SourceKind::Text(label) = &project.sources[0].kind else {
            panic!()
        };
        let SourceKind::Text(caption) = &project.sources[1].kind else {
            panic!()
        };
        assert!(label.antialiasing && !caption.antialiasing);
        assert_eq!(
            label.content,
            TextContent::Inline("RustStudio\nScene 1".into())
        );
        assert_eq!(caption.content, TextContent::Inline("Text preview".into()));
        assert_eq!(label.family.as_deref(), Some("DejaVu Sans"));
        assert_eq!((label.size.get(), caption.size.get()), (36, 28));
        assert_eq!(caption.rgba, [255, 192, 128, 255]);
        assert_eq!(caption.end_rgba, Some([32, 48, 96, 255]));
        assert_eq!(
            import.reports[1].text_effects,
            [
                TextEffect::Bounds,
                TextEffect::Shadow,
                TextEffect::Gradient,
                TextEffect::Outline
            ]
        );
        assert_eq!(import.summary(None)["reasons"]["TextAntialiasing"], 1);
        assert_eq!(
            import.preview_images(0),
            Err(PreviewError::TextSources(vec![SourceId(0), SourceId(1)]))
        );
    }
}

#[test]
fn x11_and_camera_inputs_preserve_scope_and_placement_across_obs_releases() {
    use studio_core::scene::VideoRole;
    let canvas = Canvas::new(1280, 720);
    let seed = draft_with_canvas(
        include_bytes!("../../../tests/fixtures/obs-native/video-seed.json"),
        canvas,
    )
    .unwrap();
    for (bytes, format, display) in [
        (
            &include_bytes!("../../../tests/fixtures/obs-native/video-linux-30.2.3.json")[..],
            Format::Legacy,
            "xshm_input",
        ),
        (
            &include_bytes!("../../../tests/fixtures/obs-native/video-linux-31.0.3.json")[..],
            Format::Absolute,
            "xshm_input_v2",
        ),
    ] {
        let import = draft_with_canvas(bytes, canvas).unwrap();
        assert_eq!(import.format, format);
        assert_eq!(import.reports[1].kind, display);
        assert_eq!(import.project, seed.project);
        let project = &import.project;
        assert!(!format!("{project:?}").contains("ruststudio-test-camera"));
        let teaching = &project.scenes[project.order[0].0];
        let pause = &project.scenes[project.order[1].0];
        assert_eq!(teaching.items[0].source, Some(pause.source));
        assert_eq!(teaching.items[1].source, pause.items[1].source);
        assert_eq!(position(&teaching.items[1]), [160., 90.]);
        assert_eq!(position(&pause.items[1]), [0., 0.]);
        assert!(teaching.items[1].visible && teaching.items[1].locked);
        assert!(!pause.items[1].visible && pause.items[0].locked);
        let inputs = import.scene_video(0).unwrap();
        assert_eq!(
            inputs
                .iter()
                .map(|(id, video)| (id.0, video.role, video.cursor))
                .collect::<Vec<_>>(),
            [
                (0, VideoRole::Camera, None),
                (1, VideoRole::Display, Some(false)),
                (2, VideoRole::Window, Some(true)),
            ]
        );
        assert_eq!(import.scene_video(1).unwrap(), [inputs[1]]);
        assert_eq!(
            import.review(None).sources[0]
                .affected
                .positions()
                .collect::<Vec<_>>(),
            [0, 1]
        );
        for (pos, container, item, source, role) in [
            (0, 4, 2, 2, VideoRole::Window),
            (1, 3, 0, 1, VideoRole::Display),
        ] {
            assert!(import.scene_audio(pos).unwrap().is_empty());
            let expected = studio_import_obs::PreviewError::UnboundVideo {
                container: SourceId(container),
                item,
                source: SourceId(source),
                role,
            };
            assert_eq!(import.preview_images(pos).unwrap_err(), expected);
            assert_eq!(import.static_preview(pos).unwrap_err(), expected);
        }
    }
}

#[test]
fn omitted_visibility_matches_the_hidden_layers_saved_by_both_linux_versions() {
    let mut seed: serde_json::Value = serde_json::from_slice(include_bytes!(
        "../../../tests/fixtures/obs-native/audio-seed.json"
    ))
    .unwrap();
    // Keep the two explicit microphone flags. In both control saves, the
    // color, nested scene and playback layer came back with visible=false.
    for (source, item) in [(3, 0), (4, 0), (4, 2)] {
        let layer = &mut seed["sources"][source]["settings"]["items"][item];
        assert_eq!(
            layer.as_object_mut().unwrap().remove("visible"),
            Some(true.into())
        );
    }
    let import = draft_with_canvas(&serde_json::to_vec(&seed).unwrap(), Canvas::new(8, 6)).unwrap();
    assert_eq!(import.summary(None)["hidden"], 4);
    let ids = |position| {
        import
            .scene_audio(position)
            .unwrap()
            .into_iter()
            .map(|(id, _)| id.0)
            .collect::<Vec<_>>()
    };
    assert_eq!(ids(0), [0, 5]);
    assert_eq!(ids(1), [5]);
    assert_eq!(
        import.scene_impacts()[1].positions().collect::<Vec<_>>(),
        [0]
    );
    for position in 0..2 {
        assert_eq!(
            import.static_preview(position).unwrap().pixels,
            vec![[0; 4]; 48]
        );
    }
}

#[test]
fn pulse_inputs_survive_both_native_saves_and_keep_distinct_scene_membership() {
    use studio_core::scene::{AudioRole, AudioScope};
    let canvas = Canvas::new(1280, 720);
    let seed = draft_with_canvas(
        include_bytes!("../../../tests/fixtures/obs-native/audio-seed.json"),
        canvas,
    )
    .unwrap();
    for (bytes, format) in [
        (
            &include_bytes!("../../../tests/fixtures/obs-native/audio-linux-30.2.3.json")[..],
            Format::Legacy,
        ),
        (
            &include_bytes!("../../../tests/fixtures/obs-native/audio-linux-31.0.3.json")[..],
            Format::Absolute,
        ),
    ] {
        let import = draft_with_canvas(bytes, canvas).unwrap();
        assert_eq!(import.format, format);
        let project = &import.project;
        let teaching = &project.scenes[project.order[0].0];
        let pause = &project.scenes[project.order[1].0];
        assert_eq!(teaching.items[1].source, pause.items[1].source);
        assert!(teaching.items[1].visible && teaching.items[1].locked);
        assert!(!pause.items[1].visible);
        let inputs = import.scene_audio(0).unwrap();
        assert_eq!(inputs, seed.scene_audio(0).unwrap());
        assert_eq!(inputs.len(), 3);
        for ((source, audio), (index, scope, role, gain, muted)) in inputs.iter().zip([
            (0, AudioScope::Scene, AudioRole::Microphone, 0.25, true),
            (1, AudioScope::Scene, AudioRole::System, 1.5, false),
            (5, AudioScope::Global, AudioRole::System, 0.75, false),
        ]) {
            assert_eq!(
                (source.0, audio.scope, audio.role, audio.gain, audio.muted),
                (index, scope, role, gain, muted)
            );
        }
        assert_eq!(import.scene_audio(1).unwrap(), [inputs[2]]);
        for position in 0..2 {
            let preview = import.static_preview(position).unwrap();
            assert_eq!(preview.pixels.len(), 1280 * 720);
            assert!(preview.pixels.iter().all(|p| *p == [16, 32, 64, 255]));
        }
        let details = format!("{project:?}");
        for device in ["test-global", "test-monitor", "test-mic"] {
            assert!(!details.contains(device));
        }
    }
}

fn position(item: &SceneItem) -> [f32; 2] {
    let LayerLayout::Placed(transform) = item.layout else {
        panic!("expected a positioned layer");
    };
    transform.position
}

fn verify_shared_scene(bytes: &[u8]) {
    let canvas = Canvas::new(1280, 720);
    let import = draft_with_canvas(bytes, canvas).unwrap();
    let project = &import.project;
    let scene = |n: usize| &project.scenes[project.order[n].0];
    assert_eq!(project.canvas, canvas);
    assert_eq!(project.order.len(), 2);
    assert_eq!(project.sources.len(), 4);
    assert_eq!(scene(0).name, "休息");
    assert_eq!(scene(1).name, "教學");
    assert_eq!(scene(0).items.len(), 1);
    assert_eq!(scene(1).items.len(), 1);
    let direct = &scene(0).items[0];
    let wrapper = &scene(1).items[0];
    assert!(!direct.visible && !direct.locked);
    assert!(wrapper.visible);
    assert_eq!(position(direct), [330., 275.]);
    assert_eq!(position(wrapper), [96., 80.]);
    let SourceKind::Group(group) = project.sources[wrapper.source.unwrap().0].kind else {
        panic!("expected a group");
    };
    let nested = &project.scenes[group.0].items;
    assert_eq!(nested.len(), 1);
    assert!(nested[0].locked && nested[0].visible);
    assert_eq!(position(&nested[0]), [0., 0.]);
    assert_eq!(nested[0].source, direct.source);
    let SourceId(solid) = direct.source.unwrap();
    let SourceKind::Color(color) = project.sources[solid].kind else {
        panic!("expected a color source");
    };
    assert_eq!(color.rgba, [16, 32, 64, 255]);
    let teaching = &import.reports[scene(1).source.0];
    assert_eq!(teaching.items[0], Reference::GroupBackup);
    assert_eq!(teaching.expanded_items, 2);
    let effects = &import.reports[scene(0).source.0].transitions;
    assert_eq!(effects.len(), 1);
    assert_eq!(effects[0].visibility, Visibility::Show);
    assert_eq!(effects[0].duration_ms, 250);
    assert_eq!(
        import.transitions.current.as_ref().unwrap().duration_ms,
        350
    );
    assert!(import.transitions.quick[0].fade_to_black);
    assert_eq!(
        import.transitions.overrides[&scene(0).source].duration_ms,
        500
    );
    let filters = &import.reports[solid].filters;
    assert_eq!(filters.len(), 1);
    assert!(!filters[0].active);
    let review = import.review(None);
    assert!(!review.sources[solid].review_before_output);
    assert_eq!(
        review.sources[solid]
            .affected
            .positions()
            .collect::<Vec<_>>(),
        [0, 1]
    );
}

#[test]
fn linux_obs_30_keeps_absolute_positions_without_canvas_metadata() {
    let import = draft(LINUX_30).unwrap();
    assert_eq!(import.format, Format::Legacy);
    assert!(import.project.canvas.is_none());
    verify_shared_scene(LINUX_30);
}

const LINUX_31_ABSOLUTE: &[u8] =
    include_bytes!("../../../tests/fixtures/obs-native/linux-31.0.3-absolute.json");
const LINUX_31_RELATIVE: &[u8] =
    include_bytes!("../../../tests/fixtures/obs-native/linux-31.0.3-relative.json");

#[test]
fn linux_obs_31_preserves_absolute_mode_or_migrates_with_a_known_resolution() {
    let absolute = draft(LINUX_31_ABSOLUTE).unwrap();
    assert_eq!(absolute.format, Format::Absolute);
    assert!(absolute.project.canvas.is_none());
    let relative = draft(LINUX_31_RELATIVE).unwrap();
    assert_eq!(relative.format, Format::Relative);
    let canvas = Canvas::new(1280, 720);
    assert_eq!(relative.project.canvas, canvas);
    for bytes in [LINUX_31_ABSOLUTE, LINUX_31_RELATIVE] {
        verify_shared_scene(bytes);
    }
    for bytes in [LINUX_30, LINUX_31_ABSOLUTE] {
        let original = draft_with_canvas(bytes, canvas).unwrap();
        assert_eq!(relative.project, original.project);
    }
}

const HOSTED_LAYERS: [(&[u8], Format); 4] = [
    (
        include_bytes!("../../../tests/fixtures/obs-native/windows-30.2.3.json"),
        Format::Legacy,
    ),
    (
        include_bytes!("../../../tests/fixtures/obs-native/windows-31.0.3.json"),
        Format::Absolute,
    ),
    (
        include_bytes!("../../../tests/fixtures/obs-native/macos-30.2.3.json"),
        Format::Legacy,
    ),
    (
        include_bytes!("../../../tests/fixtures/obs-native/macos-31.0.3.json"),
        Format::Absolute,
    ),
];

#[test]
fn windows_and_macos_saves_match_the_linux_project_on_the_original_canvas() {
    let canvas = Canvas::new(1280, 720);
    let expected = draft(LINUX_31_RELATIVE).unwrap().project;
    for (bytes, format) in HOSTED_LAYERS {
        let raw = draft(bytes).unwrap();
        assert_eq!(raw.format, format);
        assert!(raw.project.canvas.is_none());
        verify_shared_scene(bytes);
        assert_eq!(draft_with_canvas(bytes, canvas).unwrap().project, expected);
    }
}

fn native_layers() -> impl Iterator<Item = &'static [u8]> {
    [LINUX_30, LINUX_31_ABSOLUTE, LINUX_31_RELATIVE]
        .into_iter()
        .chain(HOSTED_LAYERS.into_iter().map(|(bytes, _)| bytes))
}

#[test]
fn native_group_does_not_depend_on_cached_width_or_draw_the_backup() {
    use studio_core::scene::DrawKind;
    for bytes in native_layers() {
        let project = draft_with_canvas(bytes, Canvas::new(1280, 720))
            .unwrap()
            .project;
        let plan = project.render_plan(1).unwrap();
        assert_eq!(plan.passes().len(), 2);
        assert_eq!(plan.passes()[0].canvas, Canvas::new(320, 64).unwrap());
        assert_eq!(plan.passes()[0].commands.len(), 1);
        assert_eq!(plan.root().commands.len(), 1);
        let DrawKind::Nested { pass, quad } = plan.root().commands[0].kind else {
            panic!()
        };
        assert_eq!(pass, 0);
        assert_eq!(quad.corners[0], [96., 80.]);
        assert_eq!(quad.corners[2], [416., 144.]);
        assert!(project.render_plan(0).unwrap().root().commands.is_empty());
    }
}

#[test]
fn native_group_composes_once_at_its_parent_offset() {
    for bytes in native_layers() {
        let draft = draft_with_canvas(bytes, Canvas::new(1280, 720)).unwrap();
        let frame = draft
            .project
            .render_plan(1)
            .unwrap()
            .render_reference()
            .unwrap();
        assert_eq!(frame.pixels.len(), 1280 * 720);
        for (offset, pixel) in frame.pixels.iter().enumerate() {
            let inside =
                (96..416).contains(&(offset % 1280)) && (80..144).contains(&(offset / 1280));
            let expected = if inside { [16, 32, 64, 255] } else { [0; 4] };
            assert_eq!(*pixel, expected, "pixel {offset}");
        }
    }
}
