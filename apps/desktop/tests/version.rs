use std::process::Command;

#[test]
fn version_reports_the_compiled_recorder_before_gui_startup() {
    let recording = if studio_recorder::AVAILABLE {
        "enabled"
    } else {
        "disabled"
    };
    let expected = format!(
        "RustStudio Lite {} ({} {}) recording={recording}\n",
        env!("CARGO_PKG_VERSION"),
        std::env::consts::OS,
        std::env::consts::ARCH
    );
    for args in [&["--version"][..], &["--benchmark", "--version"]] {
        let output = Command::new(env!("CARGO_BIN_EXE_desktop"))
            .args(args)
            .env_remove("DISPLAY")
            .env_remove("WAYLAND_DISPLAY")
            .output()
            .unwrap();
        assert!(output.status.success(), "{output:?}");
        assert_eq!(String::from_utf8(output.stdout).unwrap(), expected);
        assert!(output.stderr.is_empty(), "{:?}", output.stderr);
    }
}
