use std::{
    fs,
    path::Path,
    process::{Command, Output},
};

const SCENE: &str = r#"{
    "resolution":{"x":4,"y":1},
    "sources":[
        {"id":"scene","name":"main","settings":{"items":[
            {"visible":true,"name":"group"},{"visible":true,"name":"sub","pos":{"x":2,"y":0}},{"name":"x","visible":false}
        ]}},
        {"id":"image_source","name":"a","settings":{"file":"old/a.png"}},
        {"id":"image_source","name":"b","settings":{"file":"b.png"}},
        {"id":"image_source","name":"x","settings":{"file":"x.png"}},
        {"id":"scene","name":"sub","settings":{"items":[
            {"visible":true,"name":"a"},{"visible":true,"name":"b","pos":{"x":1,"y":0}}
        ]}},
        {"id":"scene","name":"unused","settings":{"items":[{"visible":true,"name":"y"}]}},
        {"id":"image_source","name":"y","settings":{"file":"y.png"}}
    ],
    "groups":[{"id":"group","name":"group","settings":{"items":[
        {"visible":true,"name":"b"},{"visible":true,"name":"a","pos":{"x":1,"y":0}}
    ]}}]
}"#;

fn picture(path: &Path, value: u8) {
    image::save_buffer(path, &[value], 1, 1, image::ColorType::L8).unwrap();
}

fn setup() -> tempfile::TempDir {
    let dir = tempfile::tempdir().unwrap();
    let root = dir.path().join("private");
    fs::create_dir_all(root.join("sub")).unwrap();
    picture(&root.join("sub/A.PNG"), 123);
    picture(&root.join("b.png"), 54);
    // Reading either irrelevant image would make a successful preview fail.
    fs::write(root.join("x.png"), b"invalid").unwrap();
    fs::write(root.join("y.png"), b"invalid").unwrap();
    fs::write(dir.path().join("scene.json"), SCENE).unwrap();
    dir
}

fn run(dir: &Path, flags: &[&str]) -> Output {
    Command::new(env!("CARGO_BIN_EXE_studio-cli"))
        .current_dir(dir)
        .args(["preview-obs", "scene.json", "0", "out.png"])
        .args(flags)
        .output()
        .unwrap()
}

fn success(dir: &Path, flags: &[&str], expected: [u8; 4]) {
    let result = run(dir, flags);
    assert!(
        result.status.success(),
        "{:?}",
        String::from_utf8_lossy(&result.stderr)
    );
    assert_eq!(
        image::open(dir.join("out.png"))
            .unwrap()
            .into_luma8()
            .into_raw(),
        expected
    );
    assert_eq!(fs::read_to_string(dir.join("scene.json")).unwrap(), SCENE);
}

fn failure(dir: &Path, flags: &[&str], reason: &str) {
    let result = run(dir, flags);
    let error = String::from_utf8(result.stderr).unwrap();
    assert!(!result.status.success());
    assert!(error.contains(reason), "{error}");
    assert!(!error.contains("private") && !error.contains("a.png") && !error.contains("b.png"));
    assert!(!dir.join("out.png").exists());
}

const BATCH: &[&str] = &["--asset-root", "private", "--use-matches"];

#[test]
fn explicit_batch_uses_unique_visible_images_through_nested_groups() {
    let dir = setup();
    let dir = dir.path();
    for flags in [
        &["--asset-root", "private"][..],
        &["--use-matches"],
        &["--use-matches", "--use-matches", "--asset-root", "private"],
    ] {
        assert_eq!(run(dir, flags).status.code(), Some(2));
    }
    failure(
        dir,
        &[],
        "scene[0] needs local images. Add --image 1 FILE --image 2 FILE or use --asset-root DIR --use-matches",
    );
    success(dir, BATCH, [54, 123, 123, 54]);
    let original = fs::read(dir.join("out.png")).unwrap();
    assert!(!run(dir, BATCH).status.success());
    assert_eq!(fs::read(dir.join("out.png")).unwrap(), original);
}

#[test]
fn incomplete_manual_selection_reports_only_missing_visible_images_before_access() {
    let dir = setup();
    let dir = dir.path();
    failure(
        dir,
        &["--image", "2", "private-missing.png"],
        "scene[0] needs local images. Add --image 1 FILE or use --asset-root DIR --use-matches",
    );
    failure(
        dir,
        &["--match", "2", "b.png", "--asset-root", "private-missing"],
        "scene[0] needs local images. Add --image 1 FILE or use --use-matches",
    );
    failure(
        dir,
        &["--image", "0", "private.png"],
        "source[0] is not an image",
    );
    success(
        dir,
        &[
            "--image",
            "1",
            "private/sub/A.PNG",
            "--image",
            "2",
            "private/b.png",
        ],
        [54, 123, 123, 54],
    );
}

#[test]
fn hidden_group_images_can_supply_dimensions_only_after_explicit_selection() {
    let dir = setup();
    let dir = dir.path();
    let data = r#"{
        "resolution":{"x":2,"y":1},
        "sources":[
            {"id":"scene","settings":{"items":[{"visible":true,"name":"shared"}]}},
            {"id":"image_source","name":"visible","settings":{"file":"b.png"}},
            {"id":"image_source","name":"hidden","settings":{"file":"x.png"}}
        ],
        "groups":[{"id":"group","name":"shared","settings":{"items":[
            {"visible":true,"name":"visible"},{"visible":false,"name":"hidden"}
        ]}}]
    }"#;
    fs::write(dir.join("scene.json"), data).unwrap();
    // The matching x.png is invalid and must stay unread.
    failure(dir, BATCH, "Cannot determine layer size");
    let result = run(
        dir,
        &[
            "--asset-root",
            "private",
            "--use-matches",
            "--image",
            "2",
            "private/sub/A.PNG",
        ],
    );
    assert!(result.status.success(), "{:?}", result.stderr);
    let picture = image::open(dir.join("out.png")).unwrap().into_rgba8();
    assert_eq!(picture.into_raw(), [54, 54, 54, 255, 0, 0, 0, 0]);
    assert_eq!(fs::read_to_string(dir.join("scene.json")).unwrap(), data);
}

#[test]
fn ambiguity_requires_a_choice_and_explicit_choices_override_batch() {
    let dir = setup();
    let dir = dir.path();
    picture(&dir.join("private/sub/b.png"), 225);
    failure(dir, BATCH, "source[2] has 2 candidates");
    success(
        dir,
        &[
            "--use-matches",
            "--match",
            "2",
            "sub/b.png",
            "--asset-root",
            "private",
        ],
        [225, 123, 123, 225],
    );
}

#[test]
fn missing_file_with_explicit_replacement_and_no_partial_output() {
    let dir = setup();
    let dir = dir.path();
    fs::rename(dir.join("private/b.png"), dir.join("replacement.png")).unwrap();
    failure(dir, BATCH, "source[2] has no local match");
    success(
        dir,
        &[
            "--asset-root",
            "private",
            "--image",
            "2",
            "replacement.png",
            "--use-matches",
        ],
        [54, 123, 123, 54],
    );
}

#[test]
fn all_failed_matches_are_reported_once_in_source_order_before_decoding() {
    let temp = setup();
    let dir = temp.path();
    let data = SCENE
        .replace(
            r#""name":"x","visible":false"#,
            r#""name":"x","visible":true"#,
        )
        .replace("old/a.png", "private-missing.png");
    fs::write(dir.join("scene.json"), data.as_bytes()).unwrap();
    picture(&dir.join("private/sub/b.png"), 230);
    let result = run(
        dir,
        &[
            "--asset-root",
            "private",
            "--use-matches",
            "--match",
            "3",
            "private-stale.png",
        ],
    );
    assert_eq!(result.status.code(), Some(1));
    assert!(result.stdout.is_empty() && !dir.join("out.png").exists());
    let message = String::from_utf8(result.stderr).unwrap();
    assert_eq!(
        message.lines().collect::<Vec<_>>(),
        [
            "preview-obs: source[1] has no local match. Select --image 1 FILE.",
            "source[2] has 2 candidates. Check --list-images and select --match 2 RELATIVE_PATH.",
            "source[3] has no such candidate. Check --list-images and select --match 3 RELATIVE_PATH or --image 3 FILE."
        ]
    );
    // x.png is invalid. Its unique match must not be decoded if other lookups failed.
    let result = run(dir, BATCH);
    let error = String::from_utf8(result.stderr).unwrap();
    assert_eq!(error.lines().count(), 2);
    assert!(
        error.contains("source[1]") && error.contains("source[2]") && !error.contains("source[3]")
    );
    assert!(!dir.join("out.png").exists());
    let retry = run(
        dir,
        &[
            "--asset-root",
            "private",
            "--use-matches",
            "--image",
            "1",
            "private/sub/A.PNG",
            "--match",
            "2",
            "sub/b.png",
            "--image",
            "3",
            "private/b.png",
        ],
    );
    assert!(retry.status.success(), "{:?}", retry.stderr);
    assert_eq!(fs::read_to_string(dir.join("scene.json")).unwrap(), data);
}

#[test]
fn finish_validation_before_scan_and_match_all_before_decoding() {
    let dir = setup();
    let dir = dir.path();
    fs::write(dir.join("private/sub/A.PNG"), b"invalid").unwrap();
    picture(&dir.join("private/sub/b.png"), 225);
    failure(dir, BATCH, "source[2] has 2 candidates");
    failure(
        dir,
        &[
            "--asset-root",
            "missing",
            "--use-matches",
            "--image",
            "0",
            "nothing",
        ],
        "source[0] is not an image",
    );
    fs::write(dir.join("scene.json"), b"{").unwrap();
    failure(
        dir,
        &["--asset-root", "missing", "--use-matches"],
        "InvalidJson",
    );
}

#[test]
fn batch_never_reinterprets_urls_as_local_candidates() {
    let dir = setup();
    let dir = dir.path();
    fs::write(
        dir.join("scene.json"),
        SCENE.replace("old/a.png", "https://private/a.png"),
    )
    .unwrap();
    failure(
        dir,
        BATCH,
        "source[1] needs --image 1 FILE (automatic matching blocked)",
    );
}

#[test]
fn native_images_distinguish_manual_selections_before_scanning_or_decoding() {
    for original in [
        include_bytes!("../../../tests/fixtures/obs-native/image-linux-30.2.3.json").as_slice(),
        include_bytes!("../../../tests/fixtures/obs-native/image-linux-31.0.3.json").as_slice(),
    ] {
        let temp = tempfile::tempdir().unwrap();
        let dir = temp.path();
        fs::write(dir.join("scene.json"), original).unwrap();
        let run_preview =
            |extra: &[&str]| run(dir, &[&["--canvas", "1280x720"][..], extra].concat());
        for flags in [
            &[][..],
            &["--asset-root", "private-missing", "--use-matches"],
            &[
                "--asset-root",
                "private-missing",
                "--match",
                "1",
                "private.png",
                "--use-matches",
            ],
        ] {
            let result = run_preview(flags);
            let error = String::from_utf8(result.stderr).unwrap();
            assert_eq!(result.status.code(), Some(1));
            assert!(error.contains("source[1] needs --image 1 FILE (automatic matching blocked)"));
            assert!(error.contains("source[2] needs --image 2 FILE (empty location)"));
            assert_eq!(
                error.contains("Add --image 0 FILE or use --asset-root DIR --use-matches"),
                flags.is_empty()
            );
            for private in ["private", "遮罩", "標誌", "asset directory:"] {
                assert!(!error.contains(private));
            }
            assert!(!dir.join("out.png").exists());
        }
        picture(&dir.join("private.png"), 123);
        let output = run_preview(&[
            "--asset-root",
            "private-missing",
            "--use-matches",
            "--image",
            "0",
            "private.png",
            "--image",
            "1",
            "private.png",
            "--image",
            "2",
            "private.png",
        ]);
        assert!(output.status.success(), "{:?}", output.stderr);
        assert_eq!(fs::read(dir.join("scene.json")).unwrap(), original);
    }
}

#[test]
fn unsupported_format_requires_a_local_still_without_suggesting_batch_matching() {
    let dir = setup();
    fs::write(
        dir.path().join("scene.json"),
        SCENE.replace("old/a.png", "private.gif"),
    )
    .unwrap();
    let result = run(dir.path(), &["--image", "2", "private-missing.png"]);
    let error = String::from_utf8(result.stderr).unwrap();
    assert!(!result.status.success());
    assert!(error.contains("source[1] needs --image 1 FILE (unsupported file format)"));
    assert!(!error.contains("--use-matches") && !error.contains("private"));
    assert!(!dir.path().join("out.png").exists());
}

#[cfg(unix)]
#[test]
fn links_inside_the_root_are_excluded_from_batch_selection() {
    use std::os::unix::fs::symlink;
    let dir = setup();
    let dir = dir.path();
    fs::rename(dir.join("private/sub"), dir.join("elsewhere")).unwrap();
    symlink(dir.join("elsewhere"), dir.join("private/sub")).unwrap();
    symlink(dir.join("elsewhere/A.PNG"), dir.join("private/a.png")).unwrap();
    failure(dir, BATCH, "source[1] has no local match");
}

#[test]
fn session_count_limit_applies_before_traversal_of_the_asset_directory() {
    let dir = setup();
    let dir = dir.path();
    let images = (0..257)
        .map(|i| format!(r#"{{"name":"{i}","id":"image_source"}}"#))
        .collect::<Vec<_>>()
        .join(",");
    let items = (0..257)
        .map(|i| format!(r#"{{"visible":true,"name":"{i}"}}"#))
        .collect::<Vec<_>>()
        .join(",");
    let json = format!(
        r#"{{"resolution":{{"x":1,"y":1}},"sources":[{{"id":"scene","settings":{{"items":[{items}]}}}},{images}]}}"#
    );
    fs::write(dir.join("scene.json"), json).unwrap();
    failure(dir, &[], "at most 256");
    failure(
        dir,
        &["--use-matches", "--asset-root", "missing"],
        "at most 256",
    );
}
