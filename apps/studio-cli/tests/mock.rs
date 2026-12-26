use std::{fs, process::Command};

#[test]
fn mock_capture_has_synchronized_flashes_and_pulses() {
    let parent = tempfile::tempdir().unwrap();
    let dir = parent.path().join("測試 +#%20");
    let mut cli = Command::new(env!("CARGO_BIN_EXE_studio-cli"));
    cli.arg("mock").arg(&dir);
    assert!(cli.status().unwrap().success());
    let video = fs::read(dir.join("video.rgb")).unwrap();
    let audio = fs::read(dir.join("audio.f32le")).unwrap();

    const FRAME_BYTES: usize = 224 * 126 * 3;
    assert_eq!(video.len(), 60 * FRAME_BYTES);
    assert_eq!(audio.len(), 96_000 * 8);
    // Seven equal 32-pixel stripes, from white through blue.
    let bars = [
        [255, 255, 255],
        [255, 255, 0],
        [0, 255, 255],
        [0, 255, 0],
        [255, 0, 255],
        [255, 0, 0],
        [0, 0, 255],
    ];
    let row: Vec<u8> = bars.into_iter().flat_map(|rgb| rgb.repeat(32)).collect();
    for (i, frame) in video.as_chunks::<FRAME_BYTES>().0.iter().enumerate() {
        if i == 0 || i == 30 {
            assert!(frame.iter().all(|&v| v == 255), "missing flash at {i}");
        } else {
            for (y, line) in frame.as_chunks::<{ 224 * 3 }>().0.iter().enumerate() {
                assert_eq!(
                    line.as_slice(),
                    row,
                    "incorrect color bars in frame {i}, row {y}"
                );
            }
        }
    }
    for (i, pair) in audio.as_chunks::<8>().0.iter().enumerate() {
        // Each 10 ms marker has ten periods, with 24 samples per half-cycle.
        let expected: f32 = match i % 48_000 {
            n @ 0..480 if (n / 24).is_multiple_of(2) => 0.25,
            0..480 => -0.25,
            _ => 0.0,
        };
        let bytes = expected.to_le_bytes();
        assert_eq!(pair[..4], bytes, "left sample {i}");
        assert_eq!(pair[4..], bytes, "right sample {i}");
    }

    // An identical regeneration could hide an overwrite. Preserve user edits.
    for name in ["video.rgb", "audio.f32le"] {
        fs::write(dir.join(name), b"edited").unwrap();
    }
    assert!(!cli.output().unwrap().status.success(), "refuse overwrite");
    for name in ["video.rgb", "audio.f32le"] {
        assert_eq!(fs::read(dir.join(name)).unwrap(), b"edited");
    }
}

#[test]
fn missing_destination_is_a_usage_error() {
    let output = Command::new(env!("CARGO_BIN_EXE_studio-cli"))
        .arg("mock")
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(2));
}
