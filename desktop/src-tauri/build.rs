// SPDX-License-Identifier: LicenseRef-MITNC-1.0
use std::{env, fs, path::PathBuf};

fn main() {
    // Newer Cargo puts OUT_DIR under build/<crate>/<hash>/out. Tauri 2.6
    // assumes build/<crate>-<hash>/out when locating the GNU WebView2 loader.
    if env::var("CARGO_CFG_TARGET_OS").as_deref() == Ok("windows")
        && env::var("CARGO_CFG_TARGET_ENV").as_deref() == Ok("gnu")
    {
        let out = PathBuf::from(env::var_os("OUT_DIR").unwrap());
        let build = out.ancestors().nth(3).unwrap();
        if build.file_name().is_some_and(|name| name == "build") {
            fs::create_dir_all(build.join("build")).expect("prepare Tauri build directory");
            let arch = match env::var("CARGO_CFG_TARGET_ARCH").unwrap().as_str() {
                "x86" => "x86",
                "x86_64" => "x64",
                "aarch64" => "arm64",
                arch => panic!("Unsupported Windows architecture {arch}"),
            };
            let loader = fs::read_dir(build.join("webview2-com-sys"))
                .expect("locate WebView2 build")
                .flatten()
                .map(|entry| {
                    entry
                        .path()
                        .join("out")
                        .join(arch)
                        .join("WebView2Loader.dll")
                })
                .filter(|path| path.is_file())
                .max_by_key(|path| path.metadata().and_then(|data| data.modified()).ok())
                .expect("locate WebView2Loader.dll");
            fs::copy(loader, build.parent().unwrap().join("WebView2Loader.dll"))
                .expect("copy WebView2 loader beside the executable");
        }
    }
    tauri_build::build()
}
