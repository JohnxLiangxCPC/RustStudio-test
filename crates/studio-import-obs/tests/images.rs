use serde_json::json;
use studio_core::scene::{ImageFormat, ImageHint, SourceKind};
use studio_import_obs::{ImportError, draft};

fn image(file: &str) -> ImageHint {
    let input =
        json!({"sources":[{"id":"image_source","settings":{"file":file,"linear_alpha":true}}]});
    let mut imported = draft(&serde_json::to_vec(&input).unwrap()).unwrap();
    let SourceKind::Image { hint, linear_alpha } = imported.project.sources.pop().unwrap().kind
    else {
        panic!()
    };
    assert!(linear_alpha);
    hint
}

#[test]
fn extract_only_the_filename_across_platforms() {
    for (file, name, format) in [
        (r"C:\Private\稿件\圖標.PNG", "圖標.PNG", ImageFormat::Png),
        (
            "/Users/private/folder/photo.jPg",
            "photo.jPg",
            ImageFormat::Jpeg,
        ),
        ("../assets/封面.jpeg", "封面.jpeg", ImageFormat::Jpeg),
        (r"dir\other/圖標.png", "圖標.png", ImageFormat::Png),
    ] {
        assert_eq!(
            image(file),
            ImageHint::FileName {
                name: name.to_owned(),
                format
            }
        );
    }
}

#[test]
fn ambiguous_network_and_external_inputs_remain_inert() {
    for file in [
        r"\\host\share\a.png",
        "//host/share/secret.jpg",
        r"\\?\C:\secret.jpg",
        "file:///private.png",
        "https://private/path.png",
        "C:secret.png",
        "smb://host/a.png?secret",
        "data:image/png;base64,a.png",
        "a.png\0b.png",
    ] {
        assert_eq!(image(file), ImageHint::BlockedLocation);
    }
    for file in ["", "  ", "assets/", ".", ".."] {
        assert_eq!(image(file), ImageHint::Missing);
    }
    for file in ["movie.gif", "image.png.exe", "untitled"] {
        assert_eq!(image(file), ImageHint::UnsupportedFormat);
    }
}

#[test]
fn validate_only_recognized_image_settings() {
    for (settings, field) in [
        (json!({"file":false}), "file"),
        (json!({"linear_alpha":1}), "linear_alpha"),
    ] {
        let input = json!({"sources":[{"id":"image_source","settings":settings}]});
        assert_eq!(
            draft(&serde_json::to_vec(&input).unwrap()).unwrap_err(),
            ImportError::InvalidSetting(0, field)
        );
    }
    let unknown =
        draft(br#"{"sources":[{"id":"image_source","versioned_id":"image_source_v99"}]}"#).unwrap();
    assert_eq!(unknown.project.sources[0].kind, SourceKind::Unsupported);
}

#[test]
fn scan_only_the_selected_tree_and_retain_sorted_ambiguous_paths() {
    use std::{fs, path::PathBuf};
    let root = tempfile::tempdir().unwrap();
    for name in ["b", "a"] {
        let sub = root.path().join(name);
        fs::create_dir(&sub).unwrap();
        fs::write(sub.join("圖標.PNG"), b"opaque data").unwrap();
    }
    fs::write(root.path().join("other.jpg"), b"").unwrap();
    let catalog = studio_import_obs::ImageCatalog::scan(root.path()).unwrap();
    let common = catalog.candidates(&image(r"C:\original\圖標.png"));
    assert_eq!(
        common,
        [
            PathBuf::from("a").join("圖標.PNG"),
            PathBuf::from("b").join("圖標.PNG")
        ]
    );
    assert_eq!(
        common.as_ptr(),
        catalog.candidates(&image("elsewhere/圖標.PNG")).as_ptr()
    );
    assert_eq!(
        catalog.candidates(&image("OTHER.JPG")),
        [PathBuf::from("other.jpg")]
    );
    assert!(catalog.candidates(&image("missing.png")).is_empty());
    assert!(
        catalog
            .candidates(&image("https://server/other.jpg"))
            .is_empty()
    );
}

#[test]
fn do_not_return_a_partial_catalog_when_the_depth_limit_is_hit() {
    let root = tempfile::tempdir().unwrap();
    let mut path = root.path().to_owned();
    for _ in 0..32 {
        path.push("d");
    }
    std::fs::create_dir_all(&path).unwrap();
    assert!(studio_import_obs::ImageCatalog::scan(root.path()).is_ok());
    std::fs::create_dir(path.join("x")).unwrap();
    assert!(studio_import_obs::ImageCatalog::scan(root.path()).is_err());
}

#[cfg(unix)]
#[test]
fn ignore_links_to_directories_and_files_and_reject_linked_roots() {
    use std::{fs, os::unix::fs::symlink};
    let root = tempfile::tempdir().unwrap();
    let outside = tempfile::tempdir().unwrap();
    let secret = outside.path().join("outside.png");
    fs::write(&secret, b"").unwrap();
    let alias = root.path().join("other");
    symlink(outside.path(), &alias).unwrap();
    symlink(secret, root.path().join("alias.png")).unwrap();
    symlink(root.path(), root.path().join("cycle")).unwrap();
    assert!(studio_import_obs::ImageCatalog::scan(&alias).is_err());
    let catalog = studio_import_obs::ImageCatalog::scan(root.path()).unwrap();
    assert!(catalog.candidates(&image("alias.png")).is_empty());
    assert!(catalog.candidates(&image("outside.png")).is_empty());
}

#[test]
fn selected_image_supersedes_filename_candidates_and_rechecks_placement() {
    use studio_core::scene::{Canvas, SourceId, StaticImage};
    use studio_import_obs::{ImageCatalog, Status};
    let dir = tempfile::tempdir().unwrap();
    std::fs::write(dir.path().join("logo.png"), b"not selected").unwrap();
    let catalog = ImageCatalog::scan(dir.path()).unwrap();
    let mut import = draft(
        br#"{
        "resolution":{"x":2,"y":1},
        "sources":[
            {"id":"image_source","name":"logo","settings":{"file":"old/logo.png"}},
            {"id":"scene","settings":{"items":[{"visible":true,"name":"logo","crop_left":1}]}},
            {"id":"scene","settings":{"items":[{"visible":true,"name":"logo"}]}}
        ]
    }"#,
    )
    .unwrap();
    let id = SourceId(0);
    let initial = import.summary(Some(&catalog));
    assert_eq!(initial["reasons"]["UnconfirmedImage"], 1);
    let red = [255, 0, 0, 255];
    let bind = |n| StaticImage::new(Canvas::new(n, 1).unwrap(), vec![red; n as usize]).unwrap();
    import.project.bind_image(id, bind(1)).unwrap();
    let review = import.review(Some(&catalog));
    assert_eq!(review.sources[0].candidates, None);
    assert_eq!(review.sources[0].findings[0].status, Status::Converted);
    assert_eq!(review.sources[0].findings[0].reason, "BoundImage");
    assert!(review.sources[1].review_before_output);
    assert_eq!(import.summary(None)["reasons"]["EmptyCrop"], 1);
    assert!(import.static_preview(0).is_err());
    assert_eq!(import.static_preview(1).unwrap().pixels, [red, [0; 4]]);
    import.project.bind_image(id, bind(2)).unwrap();
    assert_eq!(import.static_preview(0).unwrap().pixels, [red, [0; 4]]);
    assert_eq!(import.static_preview(1).unwrap().pixels, [red, red]);
    import.project.unbind_image(id);
    assert_eq!(import.summary(Some(&catalog)), initial);
}

#[test]
fn replacing_blocked_location_preserves_alpha_warning_and_filter_gate() {
    use studio_core::scene::{Canvas, SourceId, StaticImage};
    use studio_import_obs::{PreviewError, Status};
    let mut import=draft(br#"{
        "resolution":{"x":1,"y":1},"sources":[
            {"id":"image_source","name":"logo","settings":{"file":"https://private/logo.png","linear_alpha":true},"filters":[{"id":"mask_filter"}]},
            {"id":"scene","settings":{"items":[{"visible":true,"name":"logo"}]}}
        ]
    }"#).unwrap();
    let id = SourceId(0);
    assert_eq!(import.summary(None)["reasons"]["NonlocalImage"], 1);
    import
        .project
        .bind_image(
            id,
            StaticImage::new(Canvas::new(1, 1).unwrap(), vec![[0; 4]]).unwrap(),
        )
        .unwrap();
    let review = import.review(None);
    assert_eq!(review.sources[0].findings[0].status, Status::Approximate);
    assert_eq!(review.sources[0].findings[0].reason, "LinearAlpha");
    assert_eq!(
        import.static_preview(0),
        Err(PreviewError::ReviewRequired(id))
    );
}
