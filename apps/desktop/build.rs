use std::env;

fn main() {
    println!("cargo::rerun-if-changed=Info.plist");
    if env::var("CARGO_CFG_TARGET_OS").as_deref() == Ok("macos")
        && env::var_os("CARGO_FEATURE_MACOS_RECORDING").is_some()
    {
        // The standalone Lite executable has no .app bundle. Supply its microphone
        // purpose string in the main executable's Mach-O info section.
        let dir = env::var("CARGO_MANIFEST_DIR").unwrap();
        println!(
            "cargo::rustc-link-arg-bin=desktop=-Wl,-sectcreate,__TEXT,__info_plist,{dir}/Info.plist"
        );
    }
}
