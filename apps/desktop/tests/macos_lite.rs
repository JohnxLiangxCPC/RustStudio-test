#[test]
fn lite_permission_describes_preview_and_recording() {
    let plist = include_str!("../Info.plist");
    let (_, purpose) = plist
        .split_once("<key>NSMicrophoneUsageDescription</key>")
        .unwrap();
    let purpose = purpose
        .trim_start()
        .strip_prefix("<string>")
        .unwrap()
        .split_once("</string>")
        .unwrap()
        .0;
    assert!(purpose.contains("live levels during preview"));
    assert!(purpose.contains("MP4 when you start recording"));
    assert!(plist.contains("io.github.JohnxLiangxCPC.RustStudio.lite"));
}

#[cfg(all(target_os = "macos", feature = "macos-recording"))]
#[test]
fn native_lite_embeds_its_purpose_and_can_cancel_before_access() {
    use std::{num::NonZeroU32, path::Path};
    use studio_recorder::{Control, Outcome, record};

    let image = std::fs::read(env!("CARGO_BIN_EXE_desktop")).unwrap();
    let plist = include_bytes!("../Info.plist");
    assert!(image.windows(plist.len()).any(|content| content == plist));
    let pin = std::sync::Arc::new(studio_platform::macos::MicrophonePin::default());
    for fixed in [false, true] {
        let preview = || {
            if !fixed {
                return Control::with_preview();
            }
            Control::preview_with_fixed_microphone(
                studio_recorder::RecordingProfile::Hd30,
                pin.clone(),
            )
        };
        let control = preview();
        control.stop();
        assert_eq!(
            record(
                Path::new("."),
                NonZeroU32::MIN,
                NonZeroU32::MIN,
                true,
                &control
            )
            .unwrap(),
            Outcome::Cancelled
        );
        assert!(!pin.is_bound());
        let error = record(
            Path::new("."),
            NonZeroU32::MIN,
            NonZeroU32::MIN,
            false,
            &preview(),
        )
        .unwrap_err();
        assert_eq!(error.kind(), std::io::ErrorKind::AlreadyExists);
        assert!(!pin.is_bound());
    }
}
