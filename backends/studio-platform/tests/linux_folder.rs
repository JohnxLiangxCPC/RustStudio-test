#![cfg(all(target_os = "linux", feature = "linux-folder"))]
#[path = "fixtures/bus.rs"]
mod bus;
#[path = "fixtures/requests.rs"]
mod requests;

#[path = "fixtures/folder.rs"]
mod folder;
#[path = "fixtures/reveal.rs"]
mod reveal;
use ashpd::zbus;
use folder::{Chooser, SERVICE};
use futures_lite::future::block_on;
use requests::ROOT;
use std::{os::unix::ffi::OsStrExt, sync::mpsc};
use studio_platform::pick_folder;

#[test]
fn private_folder_bus() {
    isolated(
        "private_folder_bus",
        exercise,
        &[
            "success",
            "v3",
            "old",
            "cancel",
            "denied",
            "empty",
            "multiple",
            "remote",
            "file",
            "invalid-initial",
            "lost",
        ],
    );
}

#[test]
fn private_reveal_bus() {
    isolated(
        "private_reveal_bus",
        exercise_reveal,
        &["success", "old", "cancel", "denied", "lost"],
    );
}

fn isolated(test: &str, exercise: fn(&str), cases: &[&str]) {
    if let Ok(case) = std::env::var("STUDIO_TEST_FOLDER") {
        return exercise(&case);
    }
    for case in cases {
        bus::run(test, "STUDIO_TEST_FOLDER", case, "12s");
    }
}

fn exercise(case: &str) {
    let temp = tempfile::tempdir().unwrap();
    let chosen = temp.path().join("錄影 +#%20");
    if case == "file" {
        std::fs::write(&chosen, b"test").unwrap();
    } else {
        std::fs::create_dir(&chosen).unwrap();
    }
    let initial = if case == "invalid-initial" {
        temp.path().join("missing")
    } else {
        temp.path().to_owned()
    };
    let (opened, calls) = mpsc::channel();
    let chooser = Chooser {
        case: case.into(),
        uri: glib::filename_to_uri(&chosen, None).unwrap().to_string(),
        opened,
    };
    let _service = block_on(
        zbus::connection::Builder::session()
            .name(SERVICE)
            .serve_at(ROOT, chooser)
            .build(),
    )
    .unwrap();
    let result = pick_folder(&initial);
    match case {
        "success" | "v3" | "invalid-initial" => assert_eq!(result.unwrap(), Some(chosen.clone())),
        "cancel" => assert_eq!(result.unwrap(), None),
        _ => assert!(result.is_err(), "{result:?}"),
    }
    let expected = match case {
        "old" => vec![],
        "invalid-initial" | "v3" => vec![None],
        _ => vec![Some([initial.as_os_str().as_bytes(), &[0]].concat())],
    };
    assert_eq!(calls.try_iter().collect::<Vec<_>>(), expected);
    assert_eq!(std::fs::read_dir(temp.path()).unwrap().count(), 1);
    if chosen.is_dir() {
        assert_eq!(std::fs::read_dir(chosen).unwrap().count(), 0);
    }
}

fn exercise_reveal(case: &str) {
    use std::{fs, num::NonZeroU32, os::unix::fs::symlink};
    use studio_platform::reveal_segment;
    let temp = tempfile::tempdir().unwrap();
    let folder = temp.path().join("錄影 +#%20");
    fs::create_dir(&folder).unwrap();
    let file = folder.join("00002.mp4");
    let partial = folder.join("00003.partial.mp4");
    fs::write(&file, b"complete").unwrap();
    fs::write(&partial, b"partial").unwrap();
    let (shown, calls) = mpsc::channel();
    let viewer = reveal::Viewer {
        case: case.into(),
        shown,
    };
    let _service = block_on(
        zbus::connection::Builder::session()
            .name(SERVICE)
            .serve_at(ROOT, viewer)
            .build(),
    )
    .unwrap();
    let second = NonZeroU32::new(2).unwrap();
    let alias = temp.path().join("alias");
    symlink(&folder, &alias).unwrap();
    symlink(&partial, folder.join("00001.mp4")).unwrap();
    fs::create_dir(folder.join("00004.mp4")).unwrap();
    assert!(reveal_segment(&alias, second).is_err());
    for n in [1, 3, 4] {
        assert!(reveal_segment(&folder, NonZeroU32::new(n).unwrap()).is_err());
    }
    assert!(calls.try_recv().is_err());
    let result = reveal_segment(&folder, second);
    assert_eq!(result.is_ok(), case == "success", "{result:?}");
    let expected = if case == "old" {
        vec![]
    } else {
        vec![file.clone()]
    };
    assert_eq!(calls.try_iter().collect::<Vec<_>>(), expected);
    assert_eq!(fs::read(file).unwrap(), b"complete");
    assert_eq!(fs::read(partial).unwrap(), b"partial");
}
