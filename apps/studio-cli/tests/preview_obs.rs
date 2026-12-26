use std::{
    fs,
    io::Cursor,
    path::{Path, PathBuf},
    process::{Command, Output},
};

fn fixture(name: &str) -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../tests/fixtures/obs-native")
        .join(name)
}

fn run(input: &Path, index: &str, destination: &Path, flags: &[&str]) -> Output {
    Command::new(env!("CARGO_BIN_EXE_studio-cli"))
        .arg("preview-obs")
        .arg(input)
        .arg(index)
        .arg(destination)
        .args(flags)
        .output()
        .unwrap()
}

#[test]
fn broken_nested_references_use_the_original_item_and_never_echo_lookup_keys() {
    let dir = tempfile::tempdir().unwrap();
    let input = dir.path().join("private.json");
    let output = dir.path().join("out.png");
    for (target, repair) in [
        (
            serde_json::json!({"name":"private-root","source_uuid":"private-stale"}),
            "has no matching source. Choose a replacement in a copy.",
        ),
        (
            serde_json::json!({"name":"private-duplicate"}),
            "matches multiple sources. Select a unique source in a copy.",
        ),
        (
            serde_json::json!({"name":"private-root"}),
            "forms a cycle with source[1]. Remove or replace this reference in a copy.",
        ),
    ] {
        let mut data = serde_json::json!({
            "resolution":{"x":1,"y":1},
            "sources":[
                {"id":"scene","settings":{"items":[{"name":"private-missing","visible":false}]}},
                {"id":"scene","name":"private-root","settings":{"items":[
                    {"name":"logo","visible":true},{"name":"inner","visible":true}]}},
                {"id":"image_source","name":"logo"},
                {"id":"color_source","name":"private-duplicate"},
                {"id":"color_source","name":"private-duplicate"}
            ],
            "groups":[{"id":"group","name":"inner","settings":{"items":[
                {"group_item_backup":true,"visible":true},{"name":"ignored","visible":false},target]}}]
        });
        data["groups"][0]["settings"]["items"][2]["visible"] = true.into();
        fs::write(&input, data.to_string()).unwrap();
        for flags in [&[][..], &["--image", "2", "private-missing.png"]] {
            let result = run(&input, "1", &output, flags);
            assert_eq!(result.status.code(), Some(1));
            assert!(result.stdout.is_empty());
            assert_eq!(
                String::from_utf8(result.stderr).unwrap().trim(),
                format!(
                    "preview-obs: scene[1] source[5] item[2] {repair} Run inspect-obs with --repairs"
                )
            );
            assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 1);
        }
    }
    assert!(run(&input, "0", &output, &[]).status.success());
}

#[test]
fn unbound_video_locates_the_original_layer_before_any_image_lookup() {
    let dir = tempfile::tempdir().unwrap();
    let input = dir.path().join("private.json");
    let output = dir.path().join("out.png");
    let mut data = serde_json::json!({
        "resolution":{"x":2,"y":2},
        "sources":[
            {"id":"scene","name":"other","settings":{"items":[{"name":"private-camera","visible":false}]}},
            {"id":"scene","name":"selected","settings":{"items":[
                {"name":"logo","visible":true},
                {"name":"shared","visible":true},{"name":"shared","visible":true}]}},
            {"id":"image_source","name":"logo","settings":{"file":"private.png"}},
            {"id":"dshow_input","name":"private-camera","settings":{"video_device_id":"private-id"}}
        ],
        "groups":[{"id":"group","name":"shared","settings":{"items":[
            {"group_item_backup":true},{"name":"private-camera","visible":true},
            {"name":"private-camera","visible":false}]}}]
    });
    fs::write(&input, data.to_string()).unwrap();
    for flags in [
        &[][..],
        &["--asset-root", "private-missing", "--use-matches"],
        &["--image", "2", "private-missing.png"],
    ] {
        let result = run(&input, "1", &output, flags);
        assert_eq!(result.status.code(), Some(1));
        assert!(result.stdout.is_empty());
        assert_eq!(
            String::from_utf8(result.stderr).unwrap().trim(),
            "preview-obs: scene[1] source[4] item[1] uses unbound Camera source[3]. Run inspect-obs with --scene-video 1 to list inputs. Use --video-image 3 FILE for a static preview."
        );
    }
    data["sources"][2]["filters"] = serde_json::json!([{"id":"mask_filter"}]);
    fs::write(&input, data.to_string()).unwrap();
    let result = run(&input, "1", &output, &[]);
    assert!(
        String::from_utf8(result.stderr)
            .unwrap()
            .contains("source[2] requires review")
    );
    assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 1);
    assert!(run(&input, "0", &output, &[]).status.success());
}

#[test]
fn preview_uses_scene_order_and_preserves_original_and_existing_files() {
    let dir = tempfile::tempdir().unwrap();
    let output = dir.path().join("教學.png");
    let input = fixture("linux-31.0.3-relative.json");
    let before = fs::read(&input).unwrap();
    let result = run(&input, "1", &output, &[]);
    assert!(result.status.success(), "{:?}", result.stderr);
    let bytes = fs::read(&output).unwrap();
    let mut reader = png::Decoder::new(Cursor::new(&bytes)).read_info().unwrap();
    let mut rgba = vec![0; reader.output_buffer_size().unwrap()];
    let info = reader.next_frame(&mut rgba).unwrap();
    assert_eq!(
        (info.width, info.height, info.color_type),
        (1280, 720, png::ColorType::Rgba)
    );
    let (pixels, tail) = rgba.as_chunks::<4>();
    assert!(tail.is_empty());
    assert_eq!(
        pixels.iter().filter(|pixel| pixel[3] != 0).count(),
        320 * 64
    );
    assert_eq!(pixels[80 * 1280 + 96], [16, 32, 64, 255]);
    assert!(
        !run(&input, "1", &output, &["--canvas", "640x480"])
            .status
            .success()
    );
    assert_eq!(bytes, fs::read(&output).unwrap());
    assert_eq!(before, fs::read(input).unwrap());
    assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 1);
}

#[test]
fn no_partial_file_on_review_errors_bad_arguments_or_missing_dimensions() {
    let dir = tempfile::tempdir().unwrap();
    let output = dir.path().join("new.png");
    let input = fixture("linux-30.2.3.json");
    let canvas = &["--canvas", "1280x720"];
    for (index, flags) in [
        ("1", &[][..]),
        ("2", canvas),
        ("0", canvas),
        ("-1", canvas),
        ("1", &["--repairs"]),
        ("1", &["--asset-root", "."]),
    ] {
        let result = run(&input, index, &output, flags);
        assert!(!result.status.success());
        assert!(!output.exists());
        assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 0);
    }
    assert!(run(&input, "1", &output, canvas).status.success());
}

#[test]
fn active_filters_fail_closed_without_printing_names() {
    let dir = tempfile::tempdir().unwrap();
    let output = dir.path().join("new.png");
    let result = run(&fixture("../obs-filters.json"), "0", &output, &[]);
    assert!(!result.status.success());
    let error = String::from_utf8(result.stderr).unwrap();
    assert!(error.contains("source[2]"));
    assert!(!error.contains("private"));
    assert!(!output.exists());
}

#[test]
fn report_blend_position_and_refuse_to_render_as_normal() {
    let dir = tempfile::tempdir().unwrap();
    let input = dir.path().join("input.json");
    let output = dir.path().join("preview.png");
    fs::write(
        &input,
        br#"{"resolution":{"x":30,"y":20},"sources":[
        {"id":"scene","settings":{"items":[{"visible":true,"name":"x","blend_type":"subtract"}]}},
        {"id":"color_source","name":"x"}
    ]}"#,
    )
    .unwrap();
    let result = run(&input, "0", &output, &[]);
    assert!(!result.status.success());
    assert!(!output.exists());
    let report = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
        .arg("inspect-obs")
        .arg(&input)
        .arg("--repairs")
        .output()
        .unwrap();
    assert!(report.status.success());
    let report = String::from_utf8(report.stdout).unwrap();
    assert!(report.contains("item[0].blend_type Unsupported LayerBlending"));
    assert!(!report.contains("subtract"));
}

#[test]
fn game_and_media_stills_preserve_nested_layout_without_using_saved_targets() {
    let dir = tempfile::tempdir().unwrap();
    let input = dir.path().join("private.json");
    let original = include_bytes!("../../../tests/fixtures/obs-video-placeholders.json");
    fs::write(&input, original).unwrap();
    let still = |name: &str, rgba: [u8; 4]| {
        let path = dir.path().join(name);
        image::save_buffer(&path, &rgba, 1, 1, image::ColorType::Rgba8).unwrap();
        path
    };
    let red = still("private-game.png", [255, 0, 0, 255]);
    let green = still("private-media.png", [0, 255, 0, 255]);
    let blue = still("private-list.png", [0, 0, 255, 255]);
    let flags = [
        "--game-image",
        "2",
        red.to_str().unwrap(),
        "--media-image",
        "3",
        green.to_str().unwrap(),
        "--media-image",
        "4",
        blue.to_str().unwrap(),
    ];
    for (scene, args, pixels) in [
        (
            "0",
            &flags[..],
            [255, 0, 0, 255, 0, 255, 0, 255, 0, 0, 255, 255],
        ),
        ("1", &flags[3..6], [0, 255, 0, 255, 0, 0, 0, 0, 0, 0, 0, 0]),
    ] {
        let output = dir.path().join(format!("scene-{scene}.png"));
        let result = run(&input, scene, &output, args);
        let notes = String::from_utf8(result.stderr).unwrap();
        assert!(result.status.success(), "{notes}");
        assert_eq!(
            String::from_utf8(result.stdout).unwrap().trim(),
            format!("scene[{scene}] 3x1 RGBA PNG, static preview without scene transitions")
        );
        assert!(!notes.contains("private"));
        assert_eq!(notes.contains("No game was accessed"), scene == "0");
        assert_eq!(
            notes.matches("No media was played").count(),
            if scene == "0" { 2 } else { 1 }
        );
        assert_eq!(image::open(&output).unwrap().into_rgba8().as_raw(), &pixels);
        let repeat = run(&input, scene, &output, args);
        assert!(!repeat.status.success());
        assert!(!String::from_utf8_lossy(&repeat.stderr).contains("uses a still"));
    }
    assert_eq!(fs::read(input).unwrap(), original);
}

#[test]
fn game_and_media_flags_reject_incompatible_or_filtered_sources_before_image_io() {
    let dir = tempfile::tempdir().unwrap();
    let input = dir.path().join("input.json");
    let output = dir.path().join("out.png");
    let mut data: serde_json::Value = serde_json::from_slice(include_bytes!(
        "../../../tests/fixtures/obs-video-placeholders.json"
    ))
    .unwrap();
    data["sources"][3]["filters"] = serde_json::json!([{"id":"private-mask"}]);
    fs::write(&input, data.to_string()).unwrap();
    for (flag, id, reason) in [
        ("--game-image", "3", "not a game capture source"),
        ("--media-image", "2", "not a media source or playlist"),
        ("--media-image", "0", "not a media source or playlist"),
        ("--media-image", "3", "source[3] requires review"),
        ("--video-image", "2", "not an unbound video input"),
        ("--skip-browser", "4", "not a browser source"),
    ] {
        let args = [flag, id, "private-missing.png"];
        let args = if flag == "--skip-browser" {
            &args[..2]
        } else {
            &args[..]
        };
        let result = run(&input, "1", &output, args);
        let error = String::from_utf8(result.stderr).unwrap();
        assert!(
            error.contains(reason) && !error.contains("private"),
            "{error}"
        );
        assert!(!result.status.success() && !output.exists());
    }
    data["sources"][3]["filters"] = serde_json::json!([]);
    fs::write(&input, data.to_string()).unwrap();
    let result = run(
        &input,
        "1",
        &output,
        &[
            "--game-image",
            "2",
            "private.png",
            "--media-image",
            "3",
            "private.png",
        ],
    );
    assert!(String::from_utf8_lossy(&result.stderr).contains("source[2] is not visible"));
    assert!(!output.exists());
    let result = run(
        &input,
        "0",
        &output,
        &["--media-image", "4", "a.png", "--game-image", "4", "b.png"],
    );
    assert_eq!(result.status.code(), Some(2));
    assert!(!output.exists());
}

#[test]
fn unknown_visuals_report_direct_saved_location_before_opening_an_unrelated_asset() {
    let dir = tempfile::tempdir().unwrap();
    let input = dir.path().join("private.json");
    let output = dir.path().join("out.png");
    let mut data = serde_json::json!({"resolution":{"x":1,"y":1},"sources":[
        {"id":"scene","settings":{"items":[
            {"name":"logo","visible":true},{"name":"nested","visible":true}]}},
        {"id":"image_source","name":"logo","settings":{"file":"private.png"}},
        {"id":"private-plugin","name":"private-source","settings":{"url":"https://private.invalid"}},
        {"id":"color_source","name":"base","settings":{"width":1,"height":1}}
    ],"groups":[{"id":"group","name":"nested","settings":{"items":[
        {"group_item_backup":true},{"name":"base","visible":true},
        {"name":"private-source","visible":true}
    ]}}]});
    fs::write(&input, data.to_string()).unwrap();
    for flags in [
        &[][..],
        &["--image", "1", "private-missing.png"],
        &["--asset-root", "private-dir", "--use-matches"],
    ] {
        let result = run(&input, "0", &output, flags);
        assert_eq!(result.status.code(), Some(1));
        let error = String::from_utf8(result.stderr).unwrap();
        assert!(
            error.contains("scene[0] source[4] item[2] uses source[2]"),
            "{error}"
        );
        assert!(error.contains("Static preview does not support this source"));
        assert!(error.contains("--placeholder-image 2 FILE"));
        assert!(!error.contains("private") && !output.exists());
    }
    data["sources"][0]["settings"]["items"][1]["visible"] = false.into();
    fs::write(&input, data.to_string()).unwrap();
    let hidden = run(&input, "0", &output, &[]);
    assert!(String::from_utf8_lossy(&hidden.stderr).contains("--image 1 FILE"));
    assert!(!output.exists());
}

#[test]
fn one_explicit_unknown_still_serves_the_group_and_direct_placement() {
    let dir = tempfile::tempdir().unwrap();
    let input = dir.path().join("private.json");
    let output = dir.path().join("out.png");
    let still = dir.path().join("private.png");
    let original = serde_json::json!({"resolution":{"x":3,"y":1},"sources":[
        {"id":"scene","settings":{"items":[
            {"name":"private","visible":true,"align":5},
            {"name":"nested","visible":true,"align":5,"pos":{"x":2,"y":0}}
        ]}},
        {"id":"private-plugin","name":"private","settings":{"file":"private.png","url":"https://private.invalid"}}
    ],"groups":[{"id":"group","name":"nested","settings":{"items":[
        {"group_item_backup":true},{"name":"private","visible":true,"align":5}
    ]}}]}).to_string();
    fs::write(&input, &original).unwrap();
    for (args, hint) in [
        (
            &["--scene-preview", "0"][..],
            "source[1] UnknownSource --placeholder-image 1 FILE",
        ),
        (&["--repairs"][..], "--placeholder-image SOURCE FILE"),
    ] {
        let report = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .arg("inspect-obs")
            .arg(&input)
            .args(args)
            .output()
            .unwrap();
        let text = String::from_utf8(report.stdout).unwrap();
        assert!(
            report.status.success() && !text.contains("private"),
            "{text}"
        );
        assert_eq!(text.matches(hint).count(), 1, "{text}");
    }
    let pixel = [52, 97, 145, 255];
    image::save_buffer(&still, &pixel, 1, 1, image::ColorType::Rgba8).unwrap();
    let flags = ["--placeholder-image", "1", still.to_str().unwrap()];
    let result = run(&input, "0", &output, &flags);
    let text = String::from_utf8(result.stderr).unwrap();
    assert!(
        result.status.success() && !text.contains("private"),
        "{text}"
    );
    assert_eq!(text.matches("No plugin was loaded").count(), 1);
    assert_eq!(
        image::open(&output).unwrap().into_rgba8().into_raw(),
        [pixel, [0; 4], pixel].concat()
    );
    let repeat = run(&input, "0", &output, &flags);
    assert!(!repeat.status.success());
    assert!(!String::from_utf8_lossy(&repeat.stderr).contains("uses a still"));
    assert_eq!(fs::read_to_string(input).unwrap(), original);
}

#[test]
fn unknown_stills_cannot_override_type_identity_visibility_or_effects() {
    use serde_json::json;
    let dir = tempfile::tempdir().unwrap();
    let input = dir.path().join("private.json");
    let output = dir.path().join("out.png");
    let mut data = json!({"resolution":{"x":1,"y":1},"sources":[
        {"id":"scene","settings":{"items":[{"name":"private","visible":true}]}},
        {"id":"vendor","name":"private"},
        {"id":"vendor","uuid":"private-id"}
    ],"AuxAudioDevice1":{"id":"vendor"}});
    let check = |data: &serde_json::Value, id: &str, expected: &str| {
        fs::write(&input, data.to_string()).unwrap();
        let result = run(
            &input,
            "0",
            &output,
            &["--placeholder-image", id, "private-missing.png"],
        );
        let text = String::from_utf8(result.stderr).unwrap();
        assert!(
            text.contains(expected) && !text.contains("private"),
            "{text}"
        );
        assert!(!result.status.success() && !output.exists());
    };
    let rejected = "not an eligible unknown placeholder";
    check(&data, "0", rejected);
    check(&data, "3", rejected);
    for kind in [
        "browser_source",
        "game_capture",
        "ffmpeg_source",
        "vlc_source",
        "dshow_input",
        "wasapi_input_capture",
        "image_source",
    ] {
        data["sources"][1]["id"] = kind.into();
        check(&data, "1", rejected);
    }
    for source in [
        json!({"id":"vendor","name":"private","uuid":"private-id"}),
        json!({"id":"image_source","name":"private","versioned_id":"image_source_v99"}),
        json!({"id":"screen_capture","name":"private","settings":{"type":99}}),
    ] {
        data["sources"][1] = source;
        check(&data, "1", rejected);
    }
    data["sources"][1] = json!({"id":"vendor","name":"private","filters":[{"id":"private-mask"}]});
    check(&data, "1", "requires review");
    data["sources"][1]["filters"] = json!([]);
    data["sources"][0]["settings"]["items"][0]["visible"] = false.into();
    check(&data, "1", "not visible");
    let duplicate = run(
        &input,
        "0",
        &output,
        &["--placeholder-image", "1", "a.png", "--image", "1", "b.png"],
    );
    assert_eq!(duplicate.status.code(), Some(2));
    assert!(!output.exists());
}

#[test]
fn media_preflight_precedes_asset_lookup_and_respects_active_effects() {
    let dir = tempfile::tempdir().unwrap();
    let input = dir.path().join("private.json");
    let output = dir.path().join("out.png");
    let mut data = serde_json::json!({"resolution":{"x":1,"y":1},"sources":[
        {"id":"scene","settings":{"items":[
            {"name":"private-image","visible":true},
            {"name":"private-media","visible":true}]}},
        {"id":"image_source","name":"private-image"},
        {"id":"ffmpeg_source","name":"private-media","settings":{"input":"private-url"}}
    ]});
    for filtered in [false, true] {
        if filtered {
            data["sources"][1]["filters"] = serde_json::json!([{"id":"private-mask"}]);
        }
        fs::write(&input, data.to_string()).unwrap();
        let result = run(
            &input,
            "0",
            &output,
            &["--asset-root", "private-missing", "--use-matches"],
        );
        assert_eq!(result.status.code(), Some(1));
        assert!(!output.exists());
        let error = String::from_utf8(result.stderr).unwrap();
        assert!(!error.contains("private"));
        if filtered {
            assert!(error.contains("source[1] requires review"));
        } else {
            assert!(error.contains("scene[0] source[0] item[1] uses unsupported Media source[2]"));
        }
    }
}

#[test]
fn visible_browser_uses_raw_nested_item_index_before_asset_access() {
    let dir = tempfile::tempdir().unwrap();
    let input = dir.path().join("private.json");
    let output = dir.path().join("out.png");
    let mut data = serde_json::json!({"resolution":{"x":2,"y":1},"sources":[
        {"id":"scene","settings":{"items":[{"name":"logo","visible":true},
            {"name":"inner","visible":true}]}},
        {"id":"image_source","name":"logo","settings":{"file":"private.png"}},
        {"id":"browser_source","name":"private-site","settings":{"url":"https://private.invalid"}}
    ],"groups":[{"id":"group","name":"inner","settings":{"items":[
        {"group_item_backup":true},{"name":"private-site","visible":true},
        {"name":"private-site","visible":true},{"name":"private-site","visible":false}]}}]});
    fs::write(&input, data.to_string()).unwrap();
    for flags in [
        &[][..],
        &["--asset-root", "private-missing", "--use-matches"],
        &["--image", "1", "private.png"],
    ] {
        let result = run(&input, "0", &output, flags);
        assert_eq!(result.status.code(), Some(1));
        assert!(result.stdout.is_empty() && !output.exists());
        assert_eq!(
            String::from_utf8(result.stderr).unwrap().trim(),
            "preview-obs: scene[0] source[3] item[2] uses browser source[2]. Use --browser-image 2 FILE or --skip-browser 2. Check what appears behind the page."
        );
    }
    data["sources"][1]["filters"] = serde_json::json!([{"id":"private-mask"}]);
    fs::write(&input, data.to_string()).unwrap();
    let result = run(&input, "0", &output, &[]);
    let error = String::from_utf8(result.stderr).unwrap();
    assert!(error.contains("source[1] requires review") && !error.contains("--skip-browser"));
}

#[test]
fn browser_omission_is_explicit_shared_and_preserves_original_item_indices() {
    let dir = tempfile::tempdir().unwrap();
    let input = dir.path().join("private.json");
    let output = dir.path().join("out.png");
    let mut data = serde_json::json!({"resolution":{"x":2,"y":1},"sources":[
        {"id":"scene","settings":{"items":[
            {"name":"site","visible":true},{"name":"site","visible":true},
            {"name":"card","visible":true,"align":5}]}},
        {"id":"browser_source","name":"site","settings":{"url":"https://example.invalid/private"}},
        {"id":"color_source","name":"card","settings":{"width":1,"height":1,"color":0xff0000ff_u32}}
    ]});
    let original = serde_json::to_vec(&data).unwrap();
    fs::write(&input, &original).unwrap();
    let skip = ["--skip-browser", "1"];
    for args in [
        &[][..],
        &["--skip-browser", "2"],
        &["--skip-browser", "1", "--browser-image", "1", "private.png"],
    ] {
        let result = run(&input, "0", &output, args);
        assert!(!result.status.success() && !output.exists());
        assert!(!String::from_utf8_lossy(&result.stderr).contains("private"));
    }
    let result = run(&input, "0", &output, &skip);
    let message = String::from_utf8(result.stderr).unwrap();
    assert!(result.status.success(), "{message}");
    assert_eq!(message.matches("browser omitted").count(), 1);
    assert_eq!(
        image::open(&output).unwrap().into_rgba8().as_raw(),
        &[255, 0, 0, 255, 0, 0, 0, 0]
    );
    assert_eq!(fs::read(&input).unwrap(), original);
    let again = run(&input, "0", &output, &skip);
    assert!(!again.status.success());
    assert!(!String::from_utf8_lossy(&again.stderr).contains("browser omitted"));

    let invalid = dir.path().join("invalid.png");
    data["sources"][0]["settings"]["items"][2]["crop_left"] = 2.into();
    fs::write(&input, data.to_string()).unwrap();
    let result = run(&input, "0", &invalid, &skip);
    assert!(!result.status.success() && !invalid.exists());
    let error = String::from_utf8(result.stderr).unwrap();
    assert!(
        error.contains("item[2]") && !error.contains("browser omitted"),
        "{error}"
    );
}

#[test]
fn browser_omission_never_bypasses_visibility_or_active_effects() {
    let dir = tempfile::tempdir().unwrap();
    let input = dir.path().join("case.json");
    let output = dir.path().join("out.png");
    fs::write(
        &input,
        br#"{"resolution":{"x":2,"y":1},"sources":[
        {"id":"scene","settings":{"items":[{"name":"page","visible":false}]}},
        {"id":"scene","settings":{"items":[{"name":"page","visible":true}]}},
        {"id":"browser_source","name":"page","filters":[{"id":"private-mask"}]}
    ]}"#,
    )
    .unwrap();
    for (index, reason) in [("0", "not visible"), ("1", "requires review")] {
        let result = run(&input, index, &output, &["--skip-browser", "2"]);
        let error = String::from_utf8(result.stderr).unwrap();
        assert!(
            error.contains(reason) && !error.contains("private"),
            "{error}"
        );
        assert!(!result.status.success() && !output.exists());
    }
}

#[test]
fn preview_a_two_scene_lesson_with_explicit_stills_and_one_repaired_logo() {
    let dir = tempfile::tempdir().unwrap();
    let input = dir.path().join("lesson.json");
    let original = include_bytes!("../../../tests/fixtures/obs-teaching.json");
    fs::write(&input, original).unwrap();
    let assets = dir.path().join("images");
    fs::create_dir(&assets).unwrap();
    let still = |name: &str, pixel: [u8; 4]| {
        let file = assets.join(name);
        image::save_buffer(&file, &pixel, 1, 1, image::ColorType::Rgba8).unwrap();
        file
    };
    let camera = still("camera.png", [255, 0, 0, 255]);
    let title = still("title.png", [0, 255, 0, 255]);
    let browser = still("browser.png", [0, 0, 255, 255]);
    still("logo.png", [255, 255, 255, 128]);
    let common = [
        "--asset-root",
        assets.to_str().unwrap(),
        "--use-matches",
        "--video-image",
        "1",
        camera.to_str().unwrap(),
    ];
    let lesson = [
        "--text-image",
        "3",
        title.to_str().unwrap(),
        "--browser-image",
        "4",
        browser.to_str().unwrap(),
    ];
    for (index, camera_pos) in [("0", (64, 128)), ("1", (16, 400))] {
        let output = dir.path().join(format!("{index}.png"));
        let mut flags = common.to_vec();
        if index == "0" {
            flags.extend(lesson);
        }
        let result = run(&input, index, &output, &flags);
        let notes = String::from_utf8(result.stderr).unwrap();
        assert!(result.status.success(), "{notes}");
        assert!(!notes.contains("private") && !notes.contains("example.invalid"));
        assert_eq!(notes.matches("No capture device was opened").count(), 1);
        assert_eq!(notes.contains("No page was loaded"), index == "0");
        let image = image::open(output).unwrap().into_rgba8();
        assert_eq!(
            image.get_pixel(camera_pos.0, camera_pos.1).0,
            [255, 0, 0, 255]
        );
        assert_eq!(image.get_pixel(32, 24).0, [255, 255, 255, 128]);
        assert_eq!(
            image.get_pixel(96, 24).0,
            if index == "0" {
                [0, 255, 0, 255]
            } else {
                [0; 4]
            }
        );
        assert_eq!(
            image.get_pixel(640, 360).0,
            if index == "0" {
                [0, 0, 255, 255]
            } else {
                [0; 4]
            }
        );
        assert_eq!(
            image.pixels().filter(|p| p[3] != 0).count(),
            if index == "0" { 4 } else { 2 }
        );
    }
    assert_eq!(fs::read(input).unwrap(), original);
}

#[test]
fn still_selection_does_not_bypass_type_visibility_or_active_filter_checks() {
    let dir = tempfile::tempdir().unwrap();
    let input = dir.path().join("test.json");
    let output = dir.path().join("out.png");
    fs::write(
        &input,
        br#"{"resolution":{"x":1,"y":1},"sources":[
        {"id":"scene","settings":{"items":[{"name":"browser","visible":false}]}},
        {"id":"scene","settings":{"items":[{"name":"browser","visible":true}]}},
        {"id":"browser_source","name":"browser","filters":[{"id":"private-mask"}]},
        {"id":"custom_plugin"},{"id":"wasapi_input_capture"},{"id":"dshow_input"},
        {"id":"image_source"},{"id":"text_gdiplus"}
    ]}"#,
    )
    .unwrap();
    for (index, flag, id, expected) in [
        ("0", "--browser-image", "2", "not visible"),
        ("1", "--browser-image", "2", "requires review"),
        ("0", "--browser-image", "3", "not a browser source"),
        ("0", "--video-image", "4", "not an unbound video input"),
        ("0", "--browser-image", "5", "not a browser source"),
        ("0", "--video-image", "6", "not an unbound video input"),
        ("0", "--video-image", "7", "not an unbound video input"),
    ] {
        let result = run(&input, index, &output, &[flag, id, "private-missing.png"]);
        let error = String::from_utf8(result.stderr).unwrap();
        assert_eq!(result.status.code(), Some(1));
        assert!(
            error.contains(expected) && !error.contains("private"),
            "{error}"
        );
        assert!(!error.contains("uses a still image") && !output.exists());
    }
}

#[test]
fn replace_shared_inline_and_file_text_with_explicit_stills_for_one_preview() {
    let dir = tempfile::tempdir().unwrap();
    let input = dir.path().join("collection.json");
    let output = dir.path().join("out.png");
    let still = dir.path().join("private.png");
    let original = br#"{"resolution":{"x":5,"y":1},"sources":[
        {"id":"scene","settings":{"items":[
            {"name":"title","visible":true},
            {"name":"title","visible":true,"pos":{"x":2,"y":0},"crop_left":1},
            {"name":"caption","visible":true,"pos":{"x":3,"y":0}},
            {"name":"hidden","visible":false}]}},
        {"id":"text_gdiplus","name":"title","settings":{"text":"private","chatlog":true,"outline":true}},
        {"id":"text_ft2_source","name":"caption","settings":{"from_file":true,
            "text_file":"//private/never-read","text":"private","drop_shadow":true}},
        {"id":"text_gdiplus","name":"hidden"}
    ]}"#;
    fs::write(&input, original).unwrap();
    let red = [255, 0, 0, 255];
    let green = [0, 255, 0, 255];
    image::save_buffer(
        &still,
        &[red, green].concat(),
        2,
        1,
        image::ColorType::Rgba8,
    )
    .unwrap();
    let file = still.to_str().unwrap();
    let args = ["--text-image", "1", file, "--text-image", "2", file];
    for (flags, missing) in [
        (&args[..0], "--text-image 1 FILE --text-image 2 FILE"),
        (&args[..3], "--text-image 2 FILE"),
    ] {
        let result = run(&input, "0", &output, flags);
        let message = String::from_utf8(result.stderr).unwrap();
        assert!(!result.status.success() && !output.exists());
        assert!(
            message.contains(missing) && !message.contains("private"),
            "{message}"
        );
        assert!(!message.contains("--text-image 3"));
    }
    let result = run(&input, "0", &output, &args);
    let message = String::from_utf8(result.stderr).unwrap();
    assert!(result.status.success(), "{message}");
    assert_eq!(message.matches("uses a still image").count(), 2);
    assert!(!message.contains("private"));
    let pixels = image::open(&output).unwrap().into_rgba8();
    assert_eq!(pixels.as_raw(), &[red, green, green, red, green].concat());
    let again = run(&input, "0", &output, &args);
    assert!(!again.status.success());
    assert!(!String::from_utf8_lossy(&again.stderr).contains("uses a still image"));
    assert_eq!(fs::read(input).unwrap(), original);
}

#[test]
fn reject_hidden_wrong_duplicate_and_filtered_text_before_image_access() {
    let dir = tempfile::tempdir().unwrap();
    let input = dir.path().join("collection.json");
    let output = dir.path().join("out.png");
    fs::write(
        &input,
        br#"{"resolution":{"x":1,"y":1},"sources":[
        {"id":"scene","settings":{"items":[{"name":"hidden","visible":false}]}},
        {"id":"text_ft2_source","name":"hidden"},
        {"id":"image_source"},
        {"id":"scene","settings":{"items":[{"name":"filtered","visible":true}]}},
        {"id":"text_gdiplus","name":"filtered","filters":[{"id":"private"}]}
    ]}"#,
    )
    .unwrap();
    for (scene, id, expected) in [
        ("0", "1", "not visible"),
        ("0", "2", "not a text source"),
        ("0", "99", "not a text source"),
        ("1", "4", "requires review"),
    ] {
        let result = run(
            &input,
            scene,
            &output,
            &["--text-image", id, "private-missing"],
        );
        let message = String::from_utf8(result.stderr).unwrap();
        assert_eq!(result.status.code(), Some(1));
        assert!(
            message.contains(expected) && !message.contains("private"),
            "{message}"
        );
    }
    let duplicate = run(
        &input,
        "0",
        &output,
        &["--image", "1", "a", "--text-image", "1", "b"],
    );
    assert_eq!(duplicate.status.code(), Some(2));
    assert!(!output.exists());
}

#[test]
fn select_images_by_source_and_keep_collection_locations_inert() {
    let dir = tempfile::tempdir().unwrap();
    let input = dir.path().join("collection.json");
    let output = dir.path().join("out.png");
    let logo = dir.path().join("私人圖標.png");
    let photo = dir.path().join("private.jpg");
    let data=br#"{"sources":[
      {"id":"scene","settings":{"items":[
        {"visible":true,"name":"photo"},{"visible":true,"name":"logo"},{"visible":true,"name":"logo","pos":{"x":2,"y":0},"crop_left":1}
      ]}},
      {"name":"logo","id":"image_source","settings":{"file":"https://private/test.png","linear_alpha":true}},
      {"name":"photo","id":"image_source","settings":{"file":"missing.jpg"}}
    ]}"#;
    fs::write(&input, data).unwrap();
    image::save_buffer(
        &logo,
        &[128, 64, 32, 128, 0, 255, 0, 255],
        2,
        1,
        image::ColorType::Rgba8,
    )
    .unwrap();
    image::save_buffer(&photo, &[0; 12], 4, 1, image::ColorType::Rgb8).unwrap();
    let original = fs::read(&logo).unwrap();
    let args = [
        "--image",
        "2",
        photo.to_str().unwrap(),
        "--canvas",
        "4x1",
        "--image",
        "1",
        logo.to_str().unwrap(),
    ];
    assert!(!run(&input, "0", &output, &args[..5]).status.success());
    assert!(!output.exists());
    let result = run(&input, "0", &output, &args);
    let warning = String::from_utf8(result.stderr).unwrap();
    assert!(result.status.success(), "{warning}");
    assert!(warning.contains("source[1]") && warning.contains("linear alpha"));
    assert!(!warning.contains("私人") && !warning.contains("private"));
    let pixels = image::open(&output).unwrap().into_rgba8();
    assert_eq!(pixels.dimensions(), (4, 1));
    // Apply alpha 128/255 in linear light over black, then encode sRGB.
    assert_eq!(
        pixels.into_raw(),
        [
            93, 45, 21, 255, 0, 255, 0, 255, 0, 255, 0, 255, 0, 0, 0, 255
        ]
    );
    assert!(!run(&input, "0", &logo, &args).status.success());
    assert_eq!(fs::read(logo).unwrap(), original);
    assert_eq!(fs::read(input).unwrap(), data);
}

const IMAGE_SCENE: &str = r#"{"resolution":{"x":1,"y":1},"sources":[
    {"id":"scene","settings":{"items":[{"visible":true,"name":"logo"}]}},
    {"name":"logo","id":"image_source"}
]}"#;

#[test]
fn validate_selections_before_io_and_keep_inspection_passive() {
    let dir = tempfile::tempdir().unwrap();
    let input = dir.path().join("collection.json");
    let output = dir.path().join("out.png");
    fs::write(&input, IMAGE_SCENE).unwrap();
    let missing = "private-nonexistent.png";
    for args in [
        &["--image"][..],
        &["--image", "1"],
        &["--image", "x", missing],
        &["--image", "1", "--canvas"],
        &["--image", "1", missing, "--image", "01", missing],
    ] {
        assert_eq!(run(&input, "0", &output, args).status.code(), Some(2));
    }
    for invalid in ["0", "99"] {
        let result = run(
            &input,
            "0",
            &output,
            &["--image", "1", missing, "--image", invalid, missing],
        );
        let error = String::from_utf8(result.stderr).unwrap();
        assert!(error.contains(&format!("source[{invalid}] is not an image source")));
        assert!(!error.contains("private"));
    }
    let inspect = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
        .arg("inspect-obs")
        .arg(&input)
        .args(["--image", "1", missing])
        .output()
        .unwrap();
    assert_eq!(inspect.status.code(), Some(2));
    assert!(!output.exists());
}

#[test]
fn reject_missing_linked_oversized_or_malformed_images_without_paths() {
    let dir = tempfile::tempdir().unwrap();
    let input = dir.path().join("collection.json");
    let output = dir.path().join("out.png");
    fs::write(&input, IMAGE_SCENE).unwrap();
    let check = |name: &str, reason: &str| {
        let result = run(&input, "0", &output, &["--image", "1", name]);
        let error = String::from_utf8(result.stderr).unwrap();
        assert!(!result.status.success());
        assert!(
            error.contains("source[1]") && error.contains(reason),
            "{error}"
        );
        assert!(!error.contains("private"));
        assert!(!output.exists());
    };
    let path = dir.path().join("private.png");
    let name = path.to_str().unwrap();
    for invalid in [
        name,
        dir.path().to_str().unwrap(),
        "https://private/asset.png",
        r"\\private\asset.png",
    ] {
        check(invalid, "local file");
    }
    for bytes in [b"GIF89a".as_slice(), b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff"] {
        fs::write(&path, bytes).unwrap();
        check(name, "PNG or JPEG");
    }
    fs::File::create(&path)
        .unwrap()
        .set_len((16 << 20) + 1)
        .unwrap();
    check(name, "file or session limit");
    image::save_buffer(&path, &vec![0; 16385], 16385, 1, image::ColorType::L8).unwrap();
    check(name, "decoder limits");
    let mut encoder = png::Encoder::new(fs::File::create(&path).unwrap(), 1, 1);
    encoder.set_animated(1, 0).unwrap();
    let mut writer = encoder.write_header().unwrap();
    writer.write_image_data(&[0]).unwrap();
    writer.finish().unwrap();
    check(name, "animated");
    #[cfg(unix)]
    {
        image::save_buffer(&path, &[255], 1, 1, image::ColorType::L8).unwrap();
        let alias = dir.path().join("private-link.png");
        std::os::unix::fs::symlink(&path, &alias).unwrap();
        check(alias.to_str().unwrap(), "local file");
    }
}

#[test]
fn preview_preflight_precedes_file_access() {
    let dir = tempfile::tempdir().unwrap();
    let input = dir.path().join("collection.json");
    let output = dir.path().join("out.png");
    fs::write(
        &input,
        IMAGE_SCENE.replace(
            r#""name":"logo","id""#,
            r#""filters":[{"id":"mask_filter"}],"name":"logo","id""#,
        ),
    )
    .unwrap();
    for (index, reason) in [("0", "requires review"), ("4", "unknown scene index")] {
        let result = run(
            &input,
            index,
            &output,
            &["--image", "1", "does-not-exist.png"],
        );
        assert!(!result.status.success());
        assert!(String::from_utf8_lossy(&result.stderr).contains(reason));
        assert!(!output.exists());
    }
}

#[test]
fn select_a_current_relative_candidate_without_relying_on_list_order() {
    let dir = tempfile::tempdir().unwrap();
    let root = dir.path().join("assets");
    let input = dir.path().join("input.json");
    let output = dir.path().join("out.png");
    fs::write(
        &input,
        IMAGE_SCENE.replace(
            r#""id":"image_source""#,
            r#""id":"image_source","settings":{"file":"old/logo.png"}"#,
        ),
    )
    .unwrap();
    for (folder, value) in [("a", 20), ("b", 60), ("圖標", 100)] {
        fs::create_dir_all(root.join(folder)).unwrap();
        image::save_buffer(
            root.join(folder).join("logo.PNG"),
            &[value],
            1,
            1,
            image::ColorType::L8,
        )
        .unwrap();
    }
    let selected = root.join("圖標/logo.PNG");
    let root_arg = root.to_str().unwrap();
    let run_match = |name: &str| {
        run(
            &input,
            "0",
            &output,
            &["--match", "1", name, "--asset-root", root_arg],
        )
    };
    let success = run_match("圖標/logo.PNG");
    assert!(success.status.success(), "{:?}", success.stderr);
    assert_eq!(image::open(&output).unwrap().into_luma8().into_raw(), [100]);
    let retry = dir.path().join("retry.png");
    fs::rename(&selected, root.join("圖標/other.png")).unwrap();
    for name in [
        "圖標/logo.PNG",
        "圖標/other.png",
        "../assets/a/logo.PNG",
        root.join("a/logo.PNG").to_str().unwrap(),
    ] {
        let result = run(
            &input,
            "0",
            &retry,
            &["--asset-root", root_arg, "--match", "1", name],
        );
        assert!(!result.status.success());
        let message = String::from_utf8(result.stderr).unwrap();
        assert!(message.contains("source[1] has no such candidate"));
        assert!(!message.contains("logo") && !message.contains("圖標"));
        assert!(!retry.exists());
    }
    for args in [
        &["--match", "1", "a/logo.PNG"][..],
        &["--asset-root", root_arg],
        &[
            "--asset-root",
            root_arg,
            "--match",
            "1",
            "a/logo.PNG",
            "--image",
            "1",
            "path",
        ],
        &[
            "--asset-root",
            root_arg,
            "--match",
            "1",
            "a/logo.PNG",
            "--asset-root",
            root_arg,
        ],
    ] {
        assert_eq!(run(&input, "0", &retry, args).status.code(), Some(2));
    }
}

#[test]
fn candidate_must_match_the_selected_source_before_any_image_is_decoded() {
    let dir = tempfile::tempdir().unwrap();
    let input = dir.path().join("input.json");
    let output = dir.path().join("out.png");
    fs::write(
        &input,
        br#"{"resolution":{"x":2,"y":2},"sources":[
        {"id":"scene","settings":{"items":[{"visible":true,"name":"a"},{"visible":true,"name":"b"}]}},
        {"id":"image_source","name":"a","settings":{"file":"a.png"}},
        {"id":"image_source","name":"b","settings":{"file":"b.png"}}
    ]}"#,
    )
    .unwrap();
    fs::write(dir.path().join("a.png"), b"not a valid image").unwrap();
    let result = run(
        &input,
        "0",
        &output,
        &[
            "--asset-root",
            dir.path().to_str().unwrap(),
            "--match",
            "1",
            "a.png",
            "--match",
            "2",
            "a.png",
        ],
    );
    assert!(!result.status.success());
    assert!(String::from_utf8_lossy(&result.stderr).contains("source[2] has no such candidate"));
    assert!(!output.exists());
    let raw = fs::read_to_string(&input).unwrap();
    fs::write(&input, raw.replace("b.png", "https://private/a.png")).unwrap();
    let blocked = run(
        &input,
        "0",
        &output,
        &[
            "--asset-root",
            "private-missing",
            "--match",
            "1",
            "a.png",
            "--match",
            "2",
            "a.png",
        ],
    );
    let error = String::from_utf8(blocked.stderr).unwrap();
    assert!(!blocked.status.success() && !output.exists());
    assert!(error.contains("source[2] needs --image 2 FILE (automatic matching blocked)"));
    assert!(!error.contains("private") && !error.contains("a.png"));
}

#[test]
fn custom_scaling_is_reported_without_values_and_blocks_preview() {
    let dir = tempfile::tempdir().unwrap();
    let input = dir.path().join("input.json");
    let output = dir.path().join("preview.png");
    fs::write(
        &input,
        br#"{"resolution":{"x":30,"y":20},"sources":[
        {"id":"scene","settings":{"items":[{"visible":true,"name":"x","scale_filter":"private-filter"}]}},
        {"id":"color_source","name":"x"}
    ]}"#,
    )
    .unwrap();
    let result = run(&input, "0", &output, &[]);
    assert!(!result.status.success());
    assert!(!output.exists());
    assert!(
        !String::from_utf8(result.stderr)
            .unwrap()
            .contains("private-filter")
    );
    for (flag, expected) in [
        (None, "item[0].scale_filter Unsupported ReviewBeforeOutput"),
        (
            Some("--repairs"),
            "item[0].scale_filter Unsupported ScaleFilter",
        ),
    ] {
        let report = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .arg("inspect-obs")
            .arg(&input)
            .args(flag)
            .output()
            .unwrap();
        assert!(report.status.success());
        let report = String::from_utf8(report.stdout).unwrap();
        assert!(report.contains(expected));
        assert!(!report.contains("private-filter"));
    }
}

#[test]
fn point_notice_is_scoped_to_the_selected_visible_graph_and_successful_output() {
    let dir = tempfile::tempdir().unwrap();
    let input = dir.path().join("point.json");
    fs::write(
        &input,
        br#"{
        "resolution":{"x":12,"y":2},
        "sources":[
            {"id":"scene","name":"inactive","settings":{"items":[
                {"name":"private-child","visible":false},
                {"visible":true,"name":"solid","scale_filter":"point"}
            ]}},
            {"id":"scene","name":"active","settings":{"items":[
                {"visible":true,"name":"private-child"},{"visible":true,"name":"private-child"}
            ]}},
            {"id":"scene","name":"private-child","settings":{"items":[
                {"visible":true,"name":"leaf","scale_filter":"point","scale":{"x":0.8,"y":1}}
            ]}},
            {"id":"scene","name":"leaf","settings":{"items":[{"visible":true,"name":"solid"}]}},
            {"id":"color_source","name":"solid"}
        ]
    }"#,
    )
    .unwrap();
    let inactive = run(&input, "0", &dir.path().join("inactive.png"), &[]);
    assert!(inactive.status.success() && inactive.stderr.is_empty());
    let output = dir.path().join("active.png");
    let active = run(&input, "1", &output, &[]);
    assert!(active.status.success());
    let warning = String::from_utf8(active.stderr).unwrap();
    assert_eq!(warning.matches("PointSampling").count(), 1);
    assert!(warning.contains("scene[1]") && warning.contains("pixel boundaries"));
    assert!(!warning.contains("private-child"));
    let conflict = run(&input, "1", &output, &[]);
    assert!(!conflict.status.success());
    assert!(!String::from_utf8_lossy(&conflict.stderr).contains("PointSampling"));
}

#[test]
fn adaptive_notice_requires_a_published_eight_sample_image_or_pass() {
    let dir = tempfile::tempdir().unwrap();
    let input = dir.path().join("bilinear.json");
    fs::write(&input, br#"{
        "resolution":{"x":12,"y":4},
        "sources":[
            {"id":"scene","settings":{"items":[
                {"visible":true,"name":"private-child","scale_filter":"bilinear","scale":{"x":0.5,"y":1}},
                {"name":"private-child","scale_filter":"bilinear","scale":{"x":0.2,"y":1},"visible":false},
                {"visible":true,"name":"solid","scale_filter":"bilinear","scale":{"x":0.2,"y":1}},
                {"visible":true,"name":"solid","scale_filter":"bicubic"},
                {"visible":true,"name":"solid","scale_filter":"area"},
                {"name":"private-child","visible":false,"scale_filter":"area"},
                {"visible":true,"name":"solid","scale_filter":"lanczos"},
                {"name":"private-child","visible":false,"scale_filter":"lanczos"},
                {"name":"private-child","visible":false,"scale_filter":"bicubic"}
            ]}},
            {"id":"scene","settings":{"items":[
                {"group_item_backup":true,"scale_filter":"bilinear"},
                {"visible":true,"name":"private-child","scale_filter":"Bilinear","scale":{"x":0.25,"y":1}},
                {"visible":true,"name":"private-child","scale_filter":"bilinear","scale":{"x":-1,"y":1},"pos":{"x":12,"y":0}},
                {"visible":true,"name":"private-child","scale_filter":"point"},
                {"visible":true,"name":"private-child","scale_filter":"bicubic","scale":{"x":1.2,"y":1}},
                {"visible":true,"name":"private-child","scale_filter":"BICUBIC","scale":{"x":1,"y":0.9}},
                {"visible":true,"name":"private-child","scale_filter":"area","scale":{"x":1.5,"y":1.5}},
                {"visible":true,"name":"private-child","scale_filter":"AREA","scale":{"x":0.8,"y":0.8}},
                {"visible":true,"name":"private-child","scale_filter":"lanczos","scale":{"x":1.5,"y":1.5}},
                {"visible":true,"name":"private-child","scale_filter":"LANCZOS","scale":{"x":0.8,"y":0.8}}
            ]}},
            {"id":"scene","name":"private-child","settings":{"items":[{"visible":true,"name":"solid"}]}},
            {"id":"color_source","name":"solid"}
        ]
    }"#).unwrap();
    for flag in [None, Some("--repairs")] {
        let report = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .arg("inspect-obs")
            .arg(&input)
            .args(flag)
            .output()
            .unwrap();
        assert!(report.status.success());
        let text = String::from_utf8(report.stdout).unwrap();
        assert_eq!(text.matches("BilinearSampling").count(), 5, "{text}");
        assert_eq!(text.matches("LanczosSampling").count(), 4, "{text}");
        assert_eq!(text.matches("AreaSampling").count(), 4, "{text}");
        assert_eq!(text.matches("BicubicSampling").count(), 4, "{text}");
        assert!(text.contains("item[4].scale_filter Approximate BicubicSampling"));
        assert!(text.contains("item[1].scale_filter Approximate BilinearSampling"));
    }
    let simple = run(&input, "0", &dir.path().join("simple.png"), &[]);
    assert!(simple.status.success() && simple.stderr.is_empty());
    let output = dir.path().join("active.png");
    let active = run(&input, "1", &output, &[]);
    assert!(active.status.success());
    let text = String::from_utf8(active.stderr).unwrap();
    assert_eq!(text.matches("BilinearSampling").count(), 1);
    assert_eq!(text.matches("BicubicSampling").count(), 1);
    assert_eq!(text.matches("AreaSampling").count(), 1);
    assert_eq!(text.matches("LanczosSampling").count(), 1);
    assert_eq!(text.matches("PointSampling").count(), 1);
    assert!(text.contains("scene[1]") && text.contains("eight samples"));
    assert!(!text.contains("private-child"));
    let conflict = run(&input, "1", &output, &[]);
    assert!(!conflict.status.success());
    assert!(!String::from_utf8_lossy(&conflict.stderr).contains("BilinearSampling"));
    assert!(!String::from_utf8_lossy(&conflict.stderr).contains("BicubicSampling"));
    assert!(!String::from_utf8_lossy(&conflict.stderr).contains("AreaSampling"));
    assert!(!String::from_utf8_lossy(&conflict.stderr).contains("LanczosSampling"));
}

#[test]
fn preview_budget_errors_distinguish_canvas_area_and_layer_sampling() {
    let dir = tempfile::tempdir().unwrap();
    let input = dir.path().join("scene.json");
    let output = dir.path().join("unpublished.png");
    for (width, expected) in [
        (4096, "canvas pixel budget"),
        (2048, "layer sampling budget"),
    ] {
        let layer = serde_json::json!({
            "visible":true,"name":"private-child","scale_filter":"bilinear",
            "scale":{"x":-1,"y":1},"pos":{"x":width,"y":0}
        });
        let scene = serde_json::json!({
            "resolution":{"x":width,"y":width},
            "sources":[
                {"id":"scene","settings":{"items":[layer,layer,layer]}},
                {"id":"scene","name":"private-child","settings":{"items":[]}}
            ]
        });
        let bytes = serde_json::to_vec(&scene).unwrap();
        fs::write(&input, &bytes).unwrap();
        let result = run(&input, "0", &output, &[]);
        assert!(!result.status.success());
        let message = String::from_utf8(result.stderr).unwrap();
        assert!(message.contains(expected), "{message}");
        assert!(!message.contains("private-child"));
        assert!(!message.contains("BilinearSampling"));
        assert!(!message.contains("--repairs"));
        assert!(!output.exists());
        assert_eq!(fs::read(&input).unwrap(), bytes);
    }
}

#[test]
fn renderer_failures_locate_nested_items_without_echoing_source_settings() {
    let dir = tempfile::tempdir().unwrap();
    let input = dir.path().join("private-collection.json");
    let output = dir.path().join("result.png");
    for (kind, properties, hint) in [
        (
            "color_source",
            serde_json::json!({"crop_left":4}),
            "Reduce cropping",
        ),
        (
            "color_source",
            serde_json::json!({"scale":{"x":0,"y":1}}),
            "Check the scale",
        ),
        (
            "color_source",
            serde_json::json!({"bounds_type":654321}),
            "Recreate the unsupported bounds",
        ),
        (
            "vendor_plugin",
            serde_json::json!({}),
            "Static preview does not support this source",
        ),
    ] {
        let mut layer = properties;
        layer["visible"] = true.into();
        layer["name"] = "private-source".into();
        let data = serde_json::json!({
            "resolution":{"x":4,"y":4},
            "sources":[
                {"id":"scene","settings":{"items":[{"visible":true,"name":"child"}]}},
                {"id":kind,"name":"private-source","settings":{"width":4,"height":4,"url":"https://private.invalid"}},
                {"id":"scene","name":"child","settings":{"items":[
                    {"group_item_backup":true},{"group_item_backup":true},layer]}}
            ]
        });
        fs::write(&input, data.to_string()).unwrap();
        let result = run(&input, "0", &output, &[]);
        assert_eq!(result.status.code(), Some(1));
        assert!(result.stdout.is_empty());
        let message = String::from_utf8(result.stderr).unwrap();
        assert!(
            message.starts_with(&format!(
                "preview-obs: scene[0] source[2] item[2] uses source[1]. {hint}"
            )),
            "{message}"
        );
        assert!(message.contains("--repairs"));
        for forbidden in ["private", "654321", "SceneItemId", "Render("] {
            assert!(!message.contains(forbidden));
        }
        assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 1);
    }
}

#[test]
fn group_overflow_reports_the_original_index_without_publishing_a_partial_frame() {
    let dir = tempfile::tempdir().unwrap();
    let input = dir.path().join("private-collection.json");
    let output = dir.path().join("result.png");
    let mut collection: serde_json::Value =
        serde_json::from_slice(&fs::read(fixture("../obs-render/bounded.json")).unwrap()).unwrap();
    let items = collection["groups"][0]["settings"]["items"]
        .as_array_mut()
        .unwrap();
    items.insert(0, serde_json::json!({"group_item_backup":true}));
    items[1]["bounds_type"] = 3.into();
    let original = serde_json::to_vec(&collection).unwrap();
    fs::write(&input, &original).unwrap();
    let result = run(&input, "0", &output, &[]);
    assert!(!result.status.success());
    let error = String::from_utf8(result.stderr).unwrap();
    assert!(
        error.contains("source[3] item[1] extends outside the group"),
        "{error}"
    );
    assert!(error.contains("crop to bounds") && !error.contains("private-collection"));
    assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 1);
    assert_eq!(fs::read(&input).unwrap(), original);
    collection["groups"][0]["settings"]["items"][1]["bounds_crop"] = true.into();
    let repaired = dir.path().join("copy.json");
    fs::write(&repaired, serde_json::to_vec(&collection).unwrap()).unwrap();
    let result = run(&repaired, "0", &output, &[]);
    assert!(result.status.success(), "{:?}", result.stderr);
    assert!(output.is_file());
}

#[test]
fn blend_notices_keep_raw_indices_and_require_a_successful_visible_draw() {
    let dir = tempfile::tempdir().unwrap();
    let input = dir.path().join("private-file.json");
    let output = dir.path().join("visible.png");
    fs::write(
        &input,
        br#"{
       "resolution":{"x":8,"y":8},
       "sources":[
         {"id":"scene","settings":{"items":[
           {"group_item_backup":true,"blend_type":"additive"},
           {"visible":true,"name":"private-label","blend_type":"ADDitive"},
           {"visible":true,"name":"private-label","blend_type":"additive"},
           {"name":"private-label","blend_type":"Screen","visible":false},
           {"visible":true,"name":"private-label","blend_type":"Multiply"},
           {"name":"private-label","blend_type":"Darken","visible":false}
         ]}},
         {"id":"color_source","name":"private-label"},
         {"id":"scene","settings":{"items":[{"visible":true,"name":"private-label","blend_type":"screen"},
           {"visible":true,"name":"private-label","blend_type":"lighten"},
           {"visible":true,"name":"private-label","blend_type":"darken"},
           {"visible":true,"name":"private-label","blend_type":"DARKEN"}]}}
       ]
    }"#,
    )
    .unwrap();
    for flags in [&[][..], &["--repairs"][..]] {
        let inspection = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .arg("inspect-obs")
            .arg(&input)
            .args(flags)
            .output()
            .unwrap();
        assert!(inspection.status.success());
        let report = String::from_utf8(inspection.stdout).unwrap();
        assert!(
            report.contains("item[1].blend_type Approximate AdditiveBlending"),
            "{report}"
        );
        assert!(report.contains("item[3].blend_type Approximate ScreenBlending"));
        assert!(report.contains("item[4].blend_type Approximate MultiplyBlending"));
        assert!(report.contains("item[1].blend_type Approximate LightenBlending"));
        assert!(report.contains("item[5].blend_type Approximate DarkenBlending"));
        assert!(!report.contains("item[0].blend_type Approximate AdditiveBlending"));
        if !flags.is_empty() {
            assert!(!report.contains("private-label"));
        }
    }
    for (index, shown, absent) in [
        ("0", "AdditiveBlending", "ScreenBlending"),
        ("1", "ScreenBlending", "AdditiveBlending"),
    ] {
        let target = output.with_file_name(format!("{index}.png"));
        let result = run(&input, index, &target, &[]);
        let warnings = String::from_utf8(result.stderr).unwrap();
        assert!(result.status.success(), "{warnings}");
        assert_eq!(warnings.matches(shown).count(), 1);
        for (reason, scene) in [
            ("MultiplyBlending", "0"),
            ("DarkenBlending", "1"),
            ("LightenBlending", "1"),
            ("transparent gaps", "1"),
            ("backdrop opacity", "0"),
        ] {
            assert_eq!(
                warnings.matches(reason).count(),
                usize::from(scene == index),
                "{warnings}"
            );
        }
        assert!(!warnings.contains(absent) && !warnings.contains("private"));
        let conflict = run(&input, index, &target, &[]);
        assert!(!conflict.status.success());
        assert!(!String::from_utf8_lossy(&conflict.stderr).contains("Blending"));
    }
}
