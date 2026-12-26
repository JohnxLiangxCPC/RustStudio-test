use serde_json::json;
use studio_core::scene::{Canvas, SolidColor, SourceKind};
use studio_import_obs::{ImportError, Support, draft};

#[test]
fn only_active_text_effects_require_review_on_known_revisions() {
    use studio_import_obs::TextEffect::*;
    let import = draft(
        br#"{"sources":[
        {"id":"text_gdiplus","versioned_id":"text_gdiplus_v3","settings":{
            "chatlog":true,"vertical":true,"transform":2,"extents":true,
            "bk_opacity":1,"gradient":true,"outline":true}},
        {"id":"text_gdiplus","settings":{"chatlog":true,"chatlog_lines":0,
            "extents_wrap":true,"outline_size":5,"gradient_color":1,"drop_shadow":true}},
        {"id":"text_ft2_source","versioned_id":"text_ft2_source_v2","settings":{
            "from_file":true,"log_mode":true,"custom_width":100,"drop_shadow":true,
            "outline":true,"color1":-1,"color2":0}},
        {"id":"text_ft2_source","settings":{"log_mode":true,"custom_width":99,
            "word_wrap":true,"color1":-1,"color2":4294967295,"vertical":true}},
        {"id":"text_gdiplus","versioned_id":"text_gdiplus_v4","settings":{"chatlog":"future"}}
    ]}"#,
    )
    .unwrap();
    assert_eq!(
        import.reports[0].text_effects,
        [
            ChatLog, Transform, Vertical, Bounds, Background, Gradient, Outline
        ]
    );
    assert_eq!(
        import.reports[2].text_effects,
        [ChatLog, Bounds, Shadow, Gradient, Outline]
    );
    assert_eq!(import.reports[4].support, Support::Unsupported);
    let summary = import.summary(None);
    for key in ["TextChatLog", "TextGradient", "TextOutline", "TextBounds"] {
        assert_eq!(summary["reasons"][key], 2);
    }
    for key in ["TextCase", "TextShadow", "TextBackground", "VerticalText"] {
        assert_eq!(summary["reasons"][key], 1);
    }
    for index in [1, 3, 4] {
        assert!(import.reports[index].text_effects.is_empty());
    }
}

#[test]
fn malformed_text_effects_locate_the_key_without_its_value() {
    for (id, settings, key) in [
        ("text_gdiplus", json!({"bk_opacity":101}), "bk_opacity"),
        (
            "text_gdiplus",
            json!({"chatlog":true,"chatlog_lines":-1}),
            "chatlog_lines",
        ),
        (
            "text_ft2_source",
            json!({"drop_shadow":"private"}),
            "drop_shadow",
        ),
        (
            "text_ft2_source",
            json!({"custom_width":1.5}),
            "custom_width",
        ),
    ] {
        let input = json!({"sources":[{"id":"scene"},{"id":id,"settings":settings}]});
        assert_eq!(
            draft(input.to_string().as_bytes()).unwrap_err(),
            ImportError::InvalidSetting(1, key)
        );
    }
}

#[test]
fn versioned_color_defaults_are_independent_of_the_collection_version() {
    let input = br#"{"version":2,"sources":[
        {"id":"color_source"},
        {"id":"color_source","versioned_id":"color_source_v2"},
        {"id":"color_source","versioned_id":"color_source_v3"},
        {"id":"color_source","versioned_id":"color_source_v4"}
    ]}"#;
    let imported = draft(input).unwrap();
    let sources = &imported.project.sources;
    for (index, width, height, grey) in [
        (0, 400, 400, 255),
        (1, 1920, 1080, 255),
        (2, 1920, 1080, 209),
    ] {
        assert_eq!(
            sources[index].kind,
            SourceKind::Color(SolidColor {
                size: Canvas::new(width, height).unwrap(),
                rgba: [grey, grey, grey, 255],
            })
        );
    }
    assert_eq!(imported.reports[3].support, Support::Unsupported);
    assert_eq!(sources[3].kind, SourceKind::Unsupported);
}

#[test]
fn share_one_straight_alpha_solid_and_apply_its_own_dimensions() {
    use studio_core::scene::LayerLayout;
    let input = json!({"sources":[
        {"id":"scene","settings":{"items":[{"name":"bar","align":5},{"name":"bar"}]}},
        {"id":"color_source","name":"bar","settings":{"color":0x80402010u32,"width":320,"height":48}},
        {"id":"color_source","settings":{"color":-1}},
        {"id":"color_source","settings":{"color":0x00332211}}
    ]});
    let project = draft(&serde_json::to_vec(&input).unwrap()).unwrap().project;
    let layers = &project.scenes[0].items;
    assert_eq!(layers[0].source, layers[1].source);
    let SourceKind::Color(bar) = project.sources[layers[0].source.unwrap().0].kind else {
        panic!()
    };
    assert_eq!(bar.rgba, [16, 32, 64, 128]);
    let LayerLayout::Placed(layout) = layers[0].layout else {
        panic!()
    };
    assert_eq!(layout.quad(bar.size).unwrap().corners[2], [320.0, 48.0]);
    for (index, expected) in [(2, [255; 4]), (3, [17, 34, 51, 0])] {
        let SourceKind::Color(solid) = project.sources[index].kind else {
            panic!()
        };
        assert_eq!(solid.rgba, expected);
    }
}

#[test]
fn invalid_color_settings_identify_the_source_and_field() {
    for (key, value) in [
        ("width", json!(0)),
        ("height", json!(-1)),
        ("width", json!(1.2)),
        ("color", json!(4294967296u64)),
        ("color", json!(-2147483649i64)),
        ("color", json!("bad")),
    ] {
        let input =
            json!({"sources":[{"id":"scene"},{"id":"color_source","settings":{(key):value}}]});
        assert_eq!(
            draft(&serde_json::to_vec(&input).unwrap()).unwrap_err(),
            ImportError::InvalidSetting(1, key)
        );
    }
}

#[test]
fn basic_gdi_and_freetype_text_keep_content_font_and_color() {
    use studio_core::scene::TextContent;
    let imported = draft(include_bytes!("../../../tests/fixtures/obs-static.json")).unwrap();
    let text = |index: usize| {
        let SourceKind::Text(text) = &imported.project.sources[index].kind else {
            panic!()
        };
        text
    };
    let title = text(2);
    assert!(title.antialiasing);
    assert_eq!(
        title.content,
        TextContent::Inline("第一堂課\n歡迎參加".into())
    );
    assert_eq!(title.family.as_deref(), Some("Test Family"));
    assert_eq!(title.size.get(), 54);
    assert!(title.bold && title.italic && !title.underline && !title.strikeout);
    assert_eq!(title.rgba, [1, 2, 3, 127]);
    assert_eq!(title.end_rgba, Some([0, 0, 255, 191]));
    let caption = text(3);
    assert_eq!(caption.content, TextContent::Inline("下一節開始".into()));
    assert_eq!(caption.family, None);
    assert!(caption.antialiasing);
    assert_eq!(caption.style, "Regular");
    assert_eq!(caption.size.get(), 256);
    assert!(caption.underline && caption.strikeout && !caption.italic && !caption.bold);
    assert_eq!(caption.rgba, [16, 32, 64, 128]);
    assert_eq!(caption.end_rgba, Some([255; 4]));
    assert_eq!(text(4).content, TextContent::UnboundFile);
    assert_eq!(text(4).size.get(), 32);
    assert_eq!(imported.reports[4].support, Support::CheckAsset);
    let debug = format!("{imported:?}");
    assert!(!debug.contains("never-read") && !debug.contains("舊快取"));
}

#[test]
fn file_switch_ignores_cached_text_and_unknown_versions_remain_inert() {
    use studio_core::scene::TextContent;
    let imported = draft(br#"{"sources":[
        {"id":"text_gdiplus","settings":{"read_from_file":true,"file":"https://never-read/","text":123}},
        {"id":"text_gdiplus","versioned_id":"text_ft2_source_v2"},
        {"id":"text_ft2_source","versioned_id":"text_ft2_source_v3"},
        {"id":"text_gdiplus","versioned_id":"text_gdiplus_v2"}
    ]}"#).unwrap();
    let sources = &imported.project.sources;
    let SourceKind::Text(first) = &sources[0].kind else {
        panic!()
    };
    assert_eq!(first.content, TextContent::UnboundFile);
    assert_eq!(first.family.as_deref(), Some("Arial"));
    assert_eq!(first.rgba, [255; 4]);
    assert_eq!(first.size.get(), 36);
    assert_eq!(imported.reports[0].support, Support::CheckAsset);
    assert_eq!(sources[1].kind, SourceKind::Unsupported);
    assert_eq!(sources[2].kind, SourceKind::Unsupported);
    let SourceKind::Text(last) = &sources[3].kind else {
        panic!()
    };
    assert_eq!(last.size.get(), 256);
}

#[test]
fn malformed_text_settings_fail_without_including_values() {
    for (settings, field) in [
        (json!({"read_from_file":0}), "read_from_file"),
        (json!({"font":{"flags":16}}), "flags"),
        (json!({"font":{"size":0}}), "size"),
        (json!({"font":{"face":42}}), "face"),
        (json!({"opacity":101}), "opacity"),
        (
            json!({"gradient":true,"gradient_opacity":-1}),
            "gradient_opacity",
        ),
        (json!({"text":{"private":"hidden"}}), "text"),
        (json!({"antialiasing":"hidden"}), "antialiasing"),
    ] {
        let input = json!({"sources":[{"id":"text_gdiplus","settings":settings}]});
        assert_eq!(
            draft(&serde_json::to_vec(&input).unwrap()).unwrap_err(),
            ImportError::InvalidSetting(0, field)
        );
    }
}
