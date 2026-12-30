use std::{fs, path::Path, process::Command};

#[test]
fn source_uses_are_numeric_and_do_not_open_assets_or_follow_backups() {
    let path = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../tests/fixtures/obs-video-placeholders.json");
    let original = fs::read(&path).unwrap();
    let run = |args: &[&str]| {
        Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .arg("inspect-obs")
            .arg(&path)
            .args(args)
            .output()
            .unwrap()
    };
    for (index, expected) in [
        (
            "2",
            "source[2] scenes=[0-1] visible_paths=[0] global_audio=false placements=2\n  source[0] item[0] visible=true locked=false\n  source[1] item[0] visible=false locked=false\n",
        ),
        (
            "3",
            "source[3] scenes=[0-1] visible_paths=[0-1] global_audio=false placements=2\n  source[1] item[1] visible=true locked=false\n  source[5] item[1] visible=true locked=false\n",
        ),
    ] {
        let output = run(&["--source-uses", index]);
        assert!(output.status.success() && output.stderr.is_empty());
        assert_eq!(String::from_utf8(output.stdout).unwrap(), expected);
    }
    for args in [
        &["--source-uses"][..],
        &["--source-uses", "-1"],
        &["--source-uses", "2", "--repairs"],
        &["--source-uses", "2", "--asset-root", "private-missing"],
        &["--scene-preview", "1", "--source-uses", "2"],
    ] {
        let output = run(args);
        assert_eq!(output.status.code(), Some(2));
        assert!(output.stdout.is_empty());
    }
    let unknown = run(&["--source-uses", "6"]);
    assert_eq!(unknown.status.code(), Some(1));
    assert!(unknown.stdout.is_empty());
    assert_eq!(fs::read(path).unwrap(), original);
}

#[test]
fn save_repairs_publishes_only_complete_new_reports() {
    let dir = tempfile::tempdir().unwrap();
    let root = dir.path();
    let input = "private-input.json";
    let original = include_bytes!("../../../tests/fixtures/obs-teaching.json");
    fs::write(root.join(input), original).unwrap();
    fs::write(root.join("logo.png"), b"no decoding").unwrap();
    let run = |args: &[&str]| {
        Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .current_dir(root)
            .args(["inspect-obs", input, "--asset-root", "."])
            .args(args)
            .output()
            .unwrap()
    };
    let expected = run(&["--repairs-json"]);
    assert!(expected.status.success());
    let report = "private-修復.JSON";
    let saved = run(&["--save-repairs", report]);
    assert!(saved.status.success() && saved.stdout.is_empty() && saved.stderr.is_empty());
    assert_eq!(fs::read(root.join(report)).unwrap(), expected.stdout);
    fs::write(root.join(report), b"retain this file").unwrap();
    fs::create_dir(root.join("private-folder.json")).unwrap();
    for name in [
        report,
        input,
        "private-folder.json",
        "private-missing/report.json",
    ] {
        let error = run(&["--save-repairs", name]);
        assert_eq!(error.status.code(), Some(1));
        assert!(error.stdout.is_empty());
        assert!(
            !String::from_utf8(error.stderr)
                .unwrap()
                .contains("private-")
        );
    }
    for args in [
        &["--save-repairs"][..],
        &["--save-repairs", ""],
        &["--save-repairs", "--new.json"],
        &["--save-repairs", "private.png"],
        &["--save-repairs", "b.json", "--repairs-json"],
        &["--summary-json", "--save-repairs", "b.json"],
        &["--save-repairs", "a.json", "--save-repairs", "b.json"],
    ] {
        let error = run(args);
        assert_eq!(error.status.code(), Some(2));
        assert!(error.stdout.is_empty());
    }
    assert_eq!(fs::read(root.join(input)).unwrap(), original);
    assert_eq!(fs::read(root.join(report)).unwrap(), b"retain this file");
    fs::write(root.join(input), b"{").unwrap();
    assert!(!run(&["--save-repairs", "bad.json"]).status.success());
    assert_eq!(fs::read_dir(root).unwrap().count(), 4);
}

#[cfg(unix)]
#[test]
fn report_does_not_follow_a_dangling_destination_link() {
    let dir = tempfile::tempdir().unwrap();
    let link = dir.path().join("report.json");
    let target = dir.path().join("private.json");
    std::os::unix::fs::symlink(&target, &link).unwrap();
    let result = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
        .arg("inspect-obs")
        .arg(Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/fixtures/obs-teaching.json"))
        .arg("--save-repairs")
        .arg(&link)
        .output()
        .unwrap();
    assert_eq!(result.status.code(), Some(1));
    assert!(link.is_symlink() && !target.exists());
    assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 1);
}

#[test]
fn json_repairs_include_counts_and_actions_without_private_labels_or_paths() {
    let input =
        Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/fixtures/obs-teaching.json");
    let before = fs::read(&input).unwrap();
    let dir = tempfile::tempdir().unwrap();
    fs::write(dir.path().join("logo.png"), b"no decoding").unwrap();
    let run = |args: &[&str]| {
        Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .arg("inspect-obs")
            .arg(&input)
            .args(args)
            .output()
            .unwrap()
    };
    let result = run(&[
        "--repairs-json",
        "--asset-root",
        dir.path().to_str().unwrap(),
    ]);
    assert!(result.status.success() && result.stderr.is_empty());
    let text = String::from_utf8(result.stdout).unwrap();
    for secret in [
        "private-",
        "logo.png",
        "教學",
        "JhengHei",
        "歡迎",
        "example.invalid",
        "browser_source",
        "dshow_input",
        dir.path().to_str().unwrap(),
    ] {
        assert!(!text.contains(secret));
    }
    let value: serde_json::Value = serde_json::from_str(&text).unwrap();
    let sources = &value["sources"];
    assert_eq!(sources[2]["source"], 2);
    assert_eq!(sources[2]["candidates"], 1);
    assert_eq!(sources[2]["scene_ranges"], serde_json::json!([[0, 1]]));
    assert_eq!(sources[4]["findings"][0]["reason"], "BrowserSource");
    assert!(sources[4]["candidates"].is_null());
    for mode in [
        "--repairs",
        "--summary-json",
        "--repairs-json",
        "--list-images",
    ] {
        let error = run(&[mode, "--repairs-json"]);
        assert_eq!(error.status.code(), Some(2));
        assert!(error.stdout.is_empty());
    }
    assert_eq!(fs::read(input).unwrap(), before);
}

#[test]
fn video_inventory_hides_original_identifiers_and_counts_each_selected_source_once() {
    let input =
        Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/fixtures/obs-video-inputs.json");
    let before = fs::read(&input).unwrap();
    let run = |args: &[&str]| {
        Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .arg("inspect-obs")
            .arg(&input)
            .args(args)
            .output()
            .unwrap()
    };
    for (index, expected) in [
        (
            "0",
            &[
                "scene[0] recognized_video=3 unbound",
                "source[2] Camera",
                "source[3] Display cursor=false",
                "source[4] Window cursor=true",
            ][..],
        ),
        (
            "1",
            &[
                "scene[1] recognized_video=1 unbound",
                "source[3] Display cursor=false",
            ],
        ),
    ] {
        let result = run(&["--scene-video", index]);
        assert!(result.status.success() && result.stderr.is_empty());
        let report = String::from_utf8(result.stdout).unwrap();
        let (lines, hint) = report.trim_end().rsplit_once('\n').unwrap();
        assert_eq!(lines.lines().collect::<Vec<_>>(), expected);
        assert_eq!(
            hint,
            "Check unresolved sources and effects with --repairs before binding."
        );
    }
    for args in [
        &["--scene-video"][..],
        &["--scene-video", "-1"],
        &["--scene-video", "0", "--scene-video", "1"],
        &["--scene-video", "0", "--scene-audio", "0"],
        &["--repairs", "--scene-video", "0"],
        &["--asset-root", "missing", "--scene-video", "0"],
    ] {
        let error = run(args);
        assert_eq!(error.status.code(), Some(2));
        assert!(error.stdout.is_empty());
    }
    let missing = run(&["--scene-video", "2"]);
    assert_eq!(missing.status.code(), Some(1));
    assert!(missing.stdout.is_empty());
    for args in [&[][..], &["--repairs"], &["--summary-json"]] {
        let result = run(args);
        assert!(result.status.success());
        let text = String::from_utf8(result.stdout).unwrap();
        assert!(!text.contains("private-"));
        if !args.is_empty() {
            for private in ["講者", "dshow_input", "cursor="] {
                assert!(!text.contains(private));
            }
        }
    }
    assert_eq!(fs::read(input).unwrap(), before);
}

#[test]
fn scene_switch_lists_only_distinct_unbound_inputs_without_reading_assets() {
    let base = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/fixtures");
    let run = |fixture: &str, args: &[&str]| {
        Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .arg("inspect-obs")
            .arg(base.join(fixture))
            .args(args)
            .output()
            .unwrap()
    };
    let audio = "obs-scene-audio.json";
    let video = "obs-video-inputs.json";
    for (file, from, to, expected) in [
        (
            audio,
            "0",
            "1",
            [
                "leaving source[2] Scene Microphone gain=0.25 muted=true",
                "leaving source[3] Scene System gain=1.5 muted=false",
                "shared source[6] Global System gain=1 muted=false",
            ],
        ),
        (
            video,
            "1",
            "0",
            [
                "entering source[2] Camera",
                "shared source[3] Display cursor=false",
                "entering source[4] Window cursor=true",
            ],
        ),
    ] {
        let before = fs::read(base.join(file)).unwrap();
        let output = run(file, &["--scene-switch", from, to]);
        assert!(output.status.success() && output.stderr.is_empty());
        let text = String::from_utf8(output.stdout).unwrap();
        let mut lines = text.lines();
        assert_eq!(
            lines.next().unwrap(),
            format!("scene[{from}] -> scene[{to}] recognized_inputs=3 unbound")
        );
        assert_eq!(lines.by_ref().take(3).collect::<Vec<_>>(), expected);
        assert_eq!(
            lines.next(),
            Some("Check unresolved sources and effects with --repairs before binding.")
        );
        assert_eq!(lines.next(), None);
        assert_eq!(before, fs::read(base.join(file)).unwrap());
    }
    for args in [
        &["--scene-switch", "0"][..],
        &["--scene-switch", "+0", "1"],
        &["--scene-switch", "0", "-1"],
        &["--scene-switch", "1", "0", "--repairs"],
        &["--scene-audio", "0", "--scene-switch", "0", "1"],
        &["--asset-root", "missing", "--scene-switch", "0", "1"],
    ] {
        let output = run(audio, args);
        assert_eq!(output.status.code(), Some(2));
        assert!(output.stdout.is_empty());
    }
    let error = run(video, &["--scene-switch", "0", "2"]);
    assert_eq!(error.status.code(), Some(1));
    assert!(error.stdout.is_empty());
    assert!(String::from_utf8_lossy(&error.stderr).contains("InvalidPosition(2)"));
}

#[test]
fn inspect_scene_audio_selects_by_order_without_names_or_device_settings() {
    let input =
        Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/fixtures/obs-scene-audio.json");
    let run = |args: &[&str]| {
        Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .arg("inspect-obs")
            .arg(&input)
            .args(args)
            .output()
            .unwrap()
    };
    let first = run(&["--scene-audio", "0"]);
    assert!(first.status.success() && first.stderr.is_empty());
    let text = String::from_utf8(first.stdout).unwrap();
    assert_eq!(
        text.lines().collect::<Vec<_>>(),
        [
            "scene[0] recognized_audio=3 unbound",
            "source[2] Scene Microphone gain=0.25 muted=true",
            "source[3] Scene System gain=1.5 muted=false",
            "source[6] Global System gain=1 muted=false",
            "Check unresolved sources and effects with --repairs before binding."
        ]
    );
    let second = run(&["--scene-audio", "1"]);
    assert!(second.status.success());
    let text = String::from_utf8(second.stdout).unwrap();
    assert!(text.contains("recognized_audio=1") && text.contains("source[6] Global"));
    for args in [
        &["--scene-audio"][..],
        &["--scene-audio", "-1"],
        &["--scene-audio", "0", "--scene-audio", "1"],
        &["--scene-audio", "1", "--repairs"],
        &["--summary-json", "--scene-audio", "0"],
        &["--scene-audio", "0", "--asset-root", "missing"],
    ] {
        let error = run(args);
        assert_eq!(error.status.code(), Some(2));
        assert!(error.stdout.is_empty());
    }
    let missing = run(&["--scene-audio", "2"]);
    assert_eq!(missing.status.code(), Some(1));
    assert!(missing.stdout.is_empty());
    assert!(String::from_utf8_lossy(&missing.stderr).contains("InvalidPosition(2)"));
}

#[test]
fn scene_audio_settings_appear_once_in_local_details_only() {
    let input =
        Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/fixtures/obs-scene-audio.json");
    let before = fs::read(&input).unwrap();
    for flag in [None, Some("--repairs"), Some("--summary-json")] {
        let out = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .arg("inspect-obs")
            .arg(&input)
            .args(flag)
            .output()
            .unwrap();
        assert!(out.status.success() && out.stderr.is_empty());
        let report = String::from_utf8(out.stdout).unwrap();
        assert!(!report.contains("private-"));
        if flag.is_none() {
            for line in [
                "SceneAudio source[2] Microphone gain=0.25 muted=true",
                "SceneAudio source[3] System gain=1.5 muted=false",
                "DesktopAudioDevice1 source[6] System gain=1 muted=false",
            ] {
                assert_eq!(report.matches(line).count(), 1, "{report}");
            }
        } else {
            for text in ["講者", "wasapi", "0.25", "muted="] {
                assert!(!report.contains(text), "{report}");
            }
        }
    }
    assert_eq!(fs::read(input).unwrap(), before);
}

#[test]
fn audit_does_not_modify_input_or_print_private_settings() {
    let input =
        Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/fixtures/obs-references.json");
    let before = fs::read(&input).unwrap();
    let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
        .arg("inspect-obs")
        .arg(&input)
        .output()
        .unwrap();
    assert!(output.status.success());
    let report = String::from_utf8(output.stdout).unwrap();
    assert_eq!(report.matches("Source(2)").count(), 2);
    for expected in [
        "教學",
        "scene[0] source[1]",
        "scene[1] source[0]",
        "item[0] Source(2) visible=false locked=true",
        "Ambiguous",
        "Missing",
        "Cycle(0)",
        "GroupBackup",
        "Unsupported",
        "CheckAsset",
        "Rebind",
    ] {
        assert!(report.contains(expected), "{report}");
    }
    assert!(!report.contains("never-open"));
    assert!(!report.contains("private-path"));
    assert_eq!(fs::read(input).unwrap(), before);
}

#[test]
fn explicit_canvas_requires_positive_integer_dimensions() {
    let path = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/fixtures/obs-scenes.json");
    for size in ["0x1", "2x-1", "1920x1080x1", "1280x720"] {
        let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .arg("inspect-obs")
            .arg(&path)
            .args(["--canvas", size])
            .output()
            .unwrap();
        if size == "1280x720" {
            assert!(output.status.success());
            assert!(String::from_utf8_lossy(&output.stdout).contains("canvas=1280x720"));
        } else {
            assert_eq!(output.status.code(), Some(2));
        }
    }
}

#[test]
fn text_repairs_list_lost_effects_separately_without_private_content() {
    let dir = tempfile::tempdir().unwrap();
    let input = dir.path().join("collection.json");
    let original = br#"{"sources":[
        {"id":"scene","settings":{"items":[{"name":"title","visible":true}]}},
        {"id":"text_gdiplus","name":"title","settings":{
            "chatlog":true,"chatlog_lines":1,"text":"private history\ncurrent line",
            "font":{"face":"private family"},"outline":true}},
        {"id":"text_ft2_source","settings":{"from_file":true,"text_file":"private.txt",
            "log_mode":true,"drop_shadow":true,"text":"private cache"}}
    ]}"#;
    fs::write(&input, original).unwrap();
    for repair in [false, true] {
        let mut cmd = Command::new(env!("CARGO_BIN_EXE_studio-cli"));
        cmd.arg("inspect-obs").arg(&input);
        if repair {
            cmd.arg("--repairs");
        }
        let result = cmd.output().unwrap();
        assert!(result.status.success() && result.stderr.is_empty());
        let report = String::from_utf8(result.stdout).unwrap();
        assert_eq!(report.matches("TextChatLog").count(), 2);
        assert_eq!(report.matches("TextOutline").count(), 1);
        assert_eq!(report.matches("TextShadow").count(), 1);
        assert!(!report.contains("private") && !report.contains("current line"));
        if repair {
            assert!(report.contains("source[1] scenes=[0] ReviewBeforeOutput"));
            assert!(report.contains("Reassign ExternalText"));
            assert!(report.contains("Approximate TextLayout"));
            assert!(report.contains("Unsupported TextChatLog"));
            assert!(report.contains("Unsupported=4"));
        }
    }
    assert_eq!(fs::read(input).unwrap(), original);
}

#[test]
fn text_diagnostics_never_print_content_font_or_file_settings() {
    let path = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/fixtures/obs-static.json");
    let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
        .arg("inspect-obs")
        .arg(path)
        .output()
        .unwrap();
    assert!(output.status.success() && output.stderr.is_empty());
    let report = String::from_utf8(output.stdout).unwrap();
    assert_eq!(report.matches("CheckFontAndWrapping").count(), 3);
    assert_eq!(report.matches("SelectTextFile").count(), 1);
    for private in [
        "Test Family",
        "第一堂課",
        "下一節開始",
        "舊快取",
        "never-read",
        "private.txt",
    ] {
        assert!(!report.contains(private));
    }
}

#[test]
fn explicit_asset_root_lists_counts_without_filenames_or_paths() {
    let temp = tempfile::tempdir().unwrap();
    let root = temp.path().join("private-folder");
    fs::create_dir(&root).unwrap();
    let input = temp.path().join("input.json");
    let data = br#"{"sources":[
        {"id":"image_source","settings":{"file":"C:\\Old\\photo.png"}},
        {"id":"image_source","settings":{"file":"/old/not-there.jpg"}},
        {"id":"image_source","settings":{"file":"banner.jpeg"}},
        {"id":"image_source","settings":{"file":"https://never-read/photo.png"}}
    ]}"#;
    fs::write(&input, data).unwrap();
    fs::create_dir(root.join("sub")).unwrap();
    for path in ["photo.png", "sub/photo.PNG", "banner.jpeg"] {
        fs::write(root.join(path), b"not an image").unwrap();
    }
    let run = |args: &[&str]| {
        Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .arg("inspect-obs")
            .arg(&input)
            .args(args)
            .output()
            .unwrap()
    };
    let plain = run(&[]);
    assert!(plain.status.success());
    assert!(!String::from_utf8_lossy(&plain.stdout).contains("ImageNotFound"));
    let option = root.to_str().unwrap();
    for flags in [
        ["--asset-root", option, "--canvas", "640x480"],
        ["--canvas", "640x480", "--asset-root", option],
    ] {
        let result = run(&flags);
        assert!(result.status.success() && result.stderr.is_empty());
        let report = String::from_utf8(result.stdout).unwrap();
        for key in [
            "canvas=640x480",
            "AmbiguousImage candidates=2",
            "ImageNotFound",
            "ImageCandidate",
            "SelectLocalImage",
        ] {
            assert_eq!(report.matches(key).count(), 1, "{report}");
        }
        for private in [
            "photo",
            "not-there",
            "banner",
            "private-folder",
            "never-read",
        ] {
            assert!(!report.contains(private));
        }
    }
    for flags in [
        vec!["--asset-root"],
        vec!["--asset-root", ""],
        vec!["--asset-root", "--repairs"],
        vec!["--asset-root", option, "--asset-root", option],
    ] {
        assert_eq!(run(&flags).status.code(), Some(2));
    }
    assert_eq!(fs::read(&input).unwrap(), data);
    fs::write(&input, b"{").unwrap();
    let error = run(&["--asset-root", "nonexistent"]);
    assert!(String::from_utf8_lossy(&error.stderr).contains("InvalidJson"));
}

#[test]
fn preview_inventory_offers_all_visible_choices_without_paths_or_device_ids() {
    let input =
        Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/fixtures/obs-teaching.json");
    let run = |flags: &[&str]| {
        Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .arg("inspect-obs")
            .arg(&input)
            .args(flags)
            .output()
            .unwrap()
    };
    for index in ["0", "1"] {
        let result = run(&["--scene-preview", index]);
        assert!(result.status.success() && result.stderr.is_empty());
        let report = String::from_utf8(result.stdout).unwrap();
        let mut expected = vec![
            format!("scene[{index}] canvas=1280x720"),
            "source[1] Camera --video-image 1 FILE".into(),
            "source[2] Image --image 2 FILE".into(),
        ];
        if index == "0" {
            expected.push("source[3] Text --text-image 3 FILE".into());
            expected.push("source[4] Browser --browser-image 4 FILE or --skip-browser 4".into());
        }
        expected.push("Visible sources only. Check layout and group bounds when rendering.".into());
        assert_eq!(report.lines().collect::<Vec<_>>(), expected);
    }
    for flags in [
        &["--scene-preview"][..],
        &["--scene-preview", "-1"],
        &["--scene-preview", "1", "--repairs"],
        &["--scene-audio", "0", "--scene-preview", "0"],
        &["--asset-root", "private", "--scene-preview", "0"],
    ] {
        let result = run(flags);
        assert_eq!(result.status.code(), Some(2));
        assert!(result.stdout.is_empty());
    }
    let missing = run(&["--scene-preview", "2"]);
    assert_eq!(missing.status.code(), Some(1));
    assert!(missing.stdout.is_empty());
}

#[test]
fn only_real_browser_placeholders_offer_safe_preview_actions() {
    let root = tempfile::tempdir().unwrap();
    let input = root.path().join("private-input.json");
    let original = br#"{"sources":[
        {"id":"scene","settings":{"items":[{"name":"private-page","visible":true}]}},
        {"id":"browser_source","name":"private-page","settings":{
            "url":"https://private.invalid/secret","css":"private-css","local_file":"private.html"}},
        {"id":"browser_source","filters":[{"id":"private-filter"}]},
        {"id":"private-plugin","settings":{"url":"https://private.invalid/secret"}}
    ],"AuxAudioDevice1":{"id":"browser_source","settings":{"url":"private"}}}"#;
    fs::write(&input, original).unwrap();
    for mode in ["--repairs", "--summary-json"] {
        let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .arg("inspect-obs")
            .arg(&input)
            .arg(mode)
            .output()
            .unwrap();
        assert!(output.status.success() && output.stderr.is_empty());
        let report = String::from_utf8(output.stdout).unwrap();
        assert!(!report.contains("private") && !report.contains("secret"));
        if mode == "--repairs" {
            assert!(report.contains("source[1] scenes=[0]"));
            assert_eq!(report.matches("Unsupported BrowserSource").count(), 2);
            assert_eq!(
                report
                    .matches("--browser-image SOURCE FILE or --skip-browser SOURCE")
                    .count(),
                1
            );
            assert!(report.contains("BrowserSource — Resolve active effects"));
            assert_eq!(report.matches("Unsupported UnknownSource").count(), 2);
        } else {
            let summary: serde_json::Value = serde_json::from_str(&report).unwrap();
            assert_eq!(summary["reasons"]["BrowserSource"], 2);
            assert_eq!(summary["reasons"]["UnknownSource"], 2);
            assert_eq!(summary["reasons"]["UnresolvedAudio"], 1);
        }
    }
    assert_eq!(fs::read(input).unwrap(), original);
}

#[test]
fn only_visible_broken_group_placements_need_review_before_output() {
    let dir = tempfile::tempdir().unwrap();
    let input = dir.path().join("input.json");
    fs::write(
        &input,
        br#"{"resolution":{"x":4,"y":4},"sources":[
        {"id":"scene","settings":{"items":[{"visible":true,"name":"nested"}]}},
        {"id":"color_source","name":"base"}
    ],"groups":[{"id":"group","name":"nested","settings":{"items":[
        {"group_item_backup":true,"visible":true},
        {"visible":false,"name":"missing"},
        {"visible":true,"name":"missing"},
        {"visible":true,"name":"base","bounds_type":99}
    ]}}]}"#,
    )
    .unwrap();
    let inspect = |args: &[&str]| {
        let result = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .arg("inspect-obs")
            .arg(&input)
            .args(args)
            .output()
            .unwrap();
        assert!(result.status.success());
        String::from_utf8(result.stdout).unwrap()
    };
    let details = inspect(&[]);
    let marked: Vec<_> = details
        .lines()
        .filter(|line| line.contains("ReviewBeforeOutput"))
        .collect();
    assert_eq!(marked.len(), 2, "{details}");
    assert!(marked[0].contains("item[2] Missing"));
    assert!(marked[1].contains("item[3] Source(1)"));
    let repairs = inspect(&["--repairs"]);
    assert_eq!(repairs.matches("ReviewBeforeOutput").count(), 1);
    assert!(
        repairs.contains("source[2] scenes=[0] ReviewBeforeOutput"),
        "{repairs}"
    );
    assert_eq!(repairs.matches("MissingReference").count(), 2);
}

#[test]
fn report_affected_positions_and_actions_without_collection_strings() {
    let root = tempfile::tempdir().unwrap();
    let input = root.path().join("private-input.json");
    let original = br#"{
        "scene_order":[{"name":"last"},{"name":"middle"},{"name":"first"}],
        "sources":[
            {"id":"scene","name":"first","settings":{"items":[{"visible":true,"name":"image"},{"visible":true,"name":"other"}]}},
            {"id":"scene","name":"middle"},
            {"id":"scene","name":"last","settings":{"items":[{"visible":true,"name":"image"},{"visible":true,"name":"first"}]}},
            {"id":"image_source","name":"image","settings":{"file":"hidden.png"}},
            {"id":"private-plugin","name":"private-title","settings":{"url":"https://never-read"}},
            {"id":"text_gdiplus","settings":{"text":"private-text"}}
        ],
        "AuxAudioDevice1":{"id":"wasapi_input_capture","settings":{"device_id":"private-mic"}}
    }"#;
    fs::write(&input, original).unwrap();
    fs::write(root.path().join("hidden.png"), b"").unwrap();
    let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
        .arg("inspect-obs")
        .arg(&input)
        .args(["--repairs", "--asset-root"])
        .arg(root.path())
        .args(["--canvas", "1280x720"])
        .output()
        .unwrap();
    assert!(output.status.success() && output.stderr.is_empty());
    let report = String::from_utf8(output.stdout).unwrap();
    for part in [
        "source[0] scenes=[0,2] ReviewBeforeOutput",
        "item[1] Reassign MissingReference",
        "source[3] scenes=[0,2] candidates=1",
        "Reassign UnconfirmedImage",
        "source[4] scenes=[]",
        "Unsupported UnknownSource",
        "Approximate TextLayout",
        "source[6] scenes=[0-2]",
        "Findings Converted=3 Reassign=3 Approximate=1 Unsupported=1",
    ] {
        assert!(report.contains(part), "{report}");
    }
    for private in [
        "first",
        "middle",
        "last",
        "hidden.png",
        "private-",
        "https://",
        "never-read",
        "wasapi_input_capture",
    ] {
        assert!(!report.contains(private), "{report}");
    }
    assert_eq!(fs::read(&input).unwrap(), original);
    let invalid = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
        .arg("inspect-obs")
        .arg(&input)
        .args(["--repairs", "--repairs"])
        .output()
        .unwrap();
    assert_eq!(invalid.status.code(), Some(2));
    assert!(invalid.stdout.is_empty());
}

#[test]
fn distinguish_local_filter_details_from_shareable_repair_actions() {
    let path = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/fixtures/obs-filters.json");
    for share in [true, false] {
        let mut command = Command::new(env!("CARGO_BIN_EXE_studio-cli"));
        command.arg("inspect-obs").arg(&path);
        if share {
            command.arg("--repairs");
        }
        let output = command.output().unwrap();
        assert!(output.status.success() && output.stderr.is_empty());
        let report = String::from_utf8(output.stdout).unwrap();
        for value in [
            "mask_filter",
            "third_party",
            "nested_effect",
            "遮罩",
            "自訂效果",
        ] {
            assert_eq!(report.contains(value), !share);
        }
        for value in ["private-mask", "private-logo", "never-open", "not-a-filter"] {
            assert!(!report.contains(value));
        }
        assert_eq!(report.matches("ReviewBeforeOutput").count(), 1);
        assert_eq!(report.matches("  filter[").count(), 4);
        if share {
            assert!(report.contains("source[2] scenes=[0-1] ReviewBeforeOutput"));
            assert!(report.contains("filter[1][0] Unsupported InactiveFilter"));
        }
    }
}

#[test]
fn visibility_transitions_keep_item_indices_without_exposing_settings() {
    let path =
        Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/fixtures/obs-transitions.json");
    let before = fs::read(&path).unwrap();
    for repairs in [false, true] {
        let mut command = Command::new(env!("CARGO_BIN_EXE_studio-cli"));
        command.arg("inspect-obs").arg(&path);
        if repairs {
            command.arg("--repairs");
        }
        let result = command.output().unwrap();
        assert!(result.status.success());
        let report = String::from_utf8(result.stdout).unwrap();
        assert!(report.contains("item[2].show_transition"));
        assert!(report.contains("item[2].hide_transition"));
        assert_eq!(report.matches(".show_transition").count(), 1);
        assert_eq!(report.matches(".hide_transition").count(), 1);
        assert!(report.contains("ReviewBeforeOutput"));
        assert!(!report.contains("never-open"));
        assert!(report.contains("transitions[0]"));
        assert!(report.contains("current_transition"));
        assert_eq!(report.contains("Private wipe"), !repairs);
        assert_eq!(report.contains("custom_wipe"), !repairs);
        assert_eq!(report.contains("Configured(0) duration_ms=425"), !repairs);
        assert!(report.contains("quick_transitions[1]"));
        assert_eq!(report.contains("Private fade"), !repairs);
        assert_eq!(report.contains("FadeToBlack"), repairs);
        assert!(report.contains("scene[0].transition"));
        assert_eq!(report.contains("Private override"), !repairs);
        assert_eq!(report.contains("custom_slide"), !repairs);
        assert_eq!(report.contains("Private intro"), !repairs);
    }
    assert_eq!(before, fs::read(path).unwrap());
}

#[test]
fn json_summary_uses_one_output_mode_and_omits_collection_strings() {
    let file = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tests/fixtures/obs-filters.json");
    let run = |flags: &[&str]| {
        Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .arg("inspect-obs")
            .arg(&file)
            .args(flags)
            .output()
            .unwrap()
    };
    for flags in [
        ["--summary-json", "--summary-json"],
        ["--summary-json", "--repairs"],
        ["--repairs", "--summary-json"],
    ] {
        let output = run(&flags);
        assert_eq!(output.status.code(), Some(2));
        assert!(output.stdout.is_empty());
    }
    let output = run(&["--summary-json", "--canvas", "1280x720"]);
    assert!(output.status.success());
    let line = String::from_utf8(output.stdout).unwrap();
    assert_eq!(line.lines().count(), 1);
    assert!(line.contains(r#""InactiveFilter":3"#));
    assert!(line.contains(r#""ActiveFilter":1"#));
    assert!(line.contains(r#""canvas_known":true"#));
    assert!(!line.contains("private"));
    assert!(!line.contains("color_filter"));
}

#[test]
fn review_invalid_static_geometry_by_original_item_position() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("crop.json");
    let before = br#"{"sources":[
        {"id":"scene","settings":{"items":[
            {"group_item_backup":true},
            {"visible":true,"name":"private-solid","crop_top":24}
        ]}},
        {"name":"private-solid","id":"color_source","settings":{"height":24,"width":50}}
    ]}"#;
    fs::write(&path, before).unwrap();
    let result = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
        .arg("inspect-obs")
        .arg(&path)
        .arg("--repairs")
        .output()
        .unwrap();
    assert!(result.status.success());
    let report = String::from_utf8(result.stdout).unwrap();
    assert!(report.contains("source[0] scenes=[0] ReviewBeforeOutput"));
    assert!(report.contains("item[1] Reassign EmptyCrop"));
    assert!(!report.contains("private-solid"));
    assert_eq!(fs::read(path).unwrap(), before);
}

#[test]
fn display_local_corners_for_resolved_layers_only_in_local_inspection() {
    let path = Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../tests/fixtures/obs-native/linux-31.0.3-relative.json");
    for flags in [&[][..], &["--repairs"], &["--summary-json"]] {
        let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .arg("inspect-obs")
            .arg(&path)
            .args(flags)
            .output()
            .unwrap();
        assert!(output.status.success());
        let report = String::from_utf8(output.stdout).unwrap();
        if flags.is_empty() {
            assert_eq!(report.matches("local_corners=").count(), 2);
            assert!(report.contains("local_corners=[[330.0, 275.0], [650.0, 275.0]"));
            assert!(report.contains("local_corners=[[0.0, 0.0], [320.0, 0.0]"));
            assert!(report.contains("uv=[[0.0, 0.0], [1.0, 1.0]]"));
        } else {
            assert!(!report.contains("local_corners="));
            assert!(!report.contains("uv="));
        }
    }
}

#[test]
fn local_candidate_listing_is_explicit_relative_and_shared() {
    let dir = tempfile::tempdir().unwrap();
    let root = dir.path().join("private-root");
    let input = dir.path().join("collection.json");
    fs::write(
        &input,
        br#"{"sources":[
        {"id":"image_source","name":"private-name","settings":{"file":"C:/old/PHOTO.png"}},
        {"id":"image_source","settings":{"file":"photo.PNG"}},
        {"id":"image_source","settings":{"file":"no-match.jpg"}},
        {"id":"image_source","settings":{"file":"https://private/photo.png"}},
        {"id":"color_source"}]}"#,
    )
    .unwrap();
    for path in ["b/photo.PNG", "a/photo.png", "other/private.jpg"] {
        let file = root.join(path);
        fs::create_dir_all(file.parent().unwrap()).unwrap();
        fs::write(file, b"no decoder needed").unwrap();
    }
    let run = |flags: &[&str]| {
        Command::new(env!("CARGO_BIN_EXE_studio-cli"))
            .arg("inspect-obs")
            .arg(&input)
            .args(flags)
            .output()
            .unwrap()
    };
    let path = root.to_str().unwrap();
    let output = run(&["--list-images", "--asset-root", path]);
    assert!(output.status.success());
    let expected = format!(
        "source[0] candidates=2\n  {:?}\n  {:?}\nsource[1] candidates=2 same_candidates_as=source[0]\nsource[2] candidates=0\nsource[3] candidates=0\n",
        std::path::Path::new("a").join("photo.png"),
        std::path::Path::new("b").join("photo.PNG")
    );
    assert_eq!(String::from_utf8(output.stdout).unwrap(), expected);
    for flags in [
        &["--list-images"][..],
        &["--asset-root", path, "--repairs", "--list-images"],
        &["--asset-root", path, "--list-images", "--summary-json"],
        &["--list-images", "--asset-root", path, "--list-images"],
    ] {
        let result = run(flags);
        assert_eq!(result.status.code(), Some(2));
        assert!(result.stdout.is_empty());
    }
    for root in ["https://private", "//private/folder", r"\\private\folder"] {
        let result = run(&["--asset-root", root, "--list-images"]);
        assert!(!result.status.success());
        assert!(String::from_utf8_lossy(&result.stderr).contains("local asset directory"));
    }
}

#[cfg(unix)]
#[test]
fn local_listing_escapes_untrusted_directory_names() {
    let dir = tempfile::tempdir().unwrap();
    let input = dir.path().join("input.json");
    fs::write(
        &input,
        br#"{"sources":[{"id":"image_source","settings":{"file":"a.png"}}]}"#,
    )
    .unwrap();
    let folder = dir.path().join("a\nsource[99]\x1b[31m");
    fs::create_dir(&folder).unwrap();
    fs::write(folder.join("a.png"), b"").unwrap();
    let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
        .arg("inspect-obs")
        .arg(&input)
        .args(["--list-images", "--asset-root"])
        .arg(dir.path())
        .output()
        .unwrap();
    assert!(output.status.success());
    let listing = String::from_utf8(output.stdout).unwrap();
    assert_eq!(listing.lines().count(), 2);
    assert!(!listing.contains('\x1b'));
}
