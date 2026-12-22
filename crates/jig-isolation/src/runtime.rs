//! Construct a private read-only interpreter image before creating the LPAC.
//! Nothing is executed on the host to discover interpreter paths or imports.
use super::{Profile, Stage, supervise};
use std::{
    collections::HashSet,
    fs::{self, File, OpenOptions},
    io::{self, Read},
    os::windows::{
        fs::{MetadataExt, OpenOptionsExt},
        io::AsRawHandle,
    },
    path::{Component, Path, PathBuf, Prefix},
    sync::{Arc, atomic::AtomicBool},
};
use windows_sys::Win32::Storage::FileSystem::{
    FILE_FLAG_OPEN_REPARSE_POINT, GetFinalPathNameByHandleW,
};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Runtime {
    Python,
    Node,
}

const MAX_FILES: usize = 2048;
const MAX_TOTAL: u64 = 512 * 1024 * 1024;
const MAX_ASSETS: usize = 256;
const INVALID: &str = "Sandbox: invalid runtime manifest";
const UNAVAILABLE: &str = "Sandbox: dependency missing or inaccessible";

fn ordinary(path: &Path, directory: bool) -> Result<(), String> {
    use std::os::windows::fs::FileTypeExt;
    let m = path.symlink_metadata().map_err(|_| UNAVAILABLE)?;
    if m.file_attributes() & 0x400 != 0
        || m.file_type().is_symlink_dir()
        || (directory && !m.is_dir())
        || (!directory && !m.is_file())
    {
        return Err(INVALID.into());
    }
    Ok(())
}

// Permit local absolute drive paths only. Check the opened handle as well as the
// path. A link in an ancestor must not redirect a read to an unlisted file.
fn source_file(path: &Path) -> Result<File, String> {
    let original = path.to_str().ok_or(INVALID)?;
    let normalized;
    let text = match path.components().next() {
        Some(Component::Prefix(p)) => match p.kind() {
            Prefix::Disk(_) => {
                normalized = original.replace('/', "\\");
                normalized.as_str()
            }
            // std::fs::canonicalize returns a verbatim drive path on Windows.
            // Do not extend support to UNC, device paths or mixed separators.
            Prefix::VerbatimDisk(_) if !original.contains('/') => {
                original.strip_prefix(r"\\?\").ok_or(INVALID)?
            }
            _ => return Err(INVALID.into()),
        },
        _ => return Err(INVALID.into()),
    };
    if !path.is_absolute()
        || text[2..].contains([':', '\0'])
        || text[3..]
            .split('\\')
            .any(|p| p.is_empty() || p == "." || p == ".." || p.ends_with([' ', '.']))
    {
        return Err(INVALID.into());
    }
    ordinary(path, false)?;
    let f = OpenOptions::new()
        .read(true)
        .custom_flags(FILE_FLAG_OPEN_REPARSE_POINT)
        .open(path)
        .map_err(|_| UNAVAILABLE)?;
    let meta = f.metadata().map_err(|_| UNAVAILABLE)?;
    if !meta.is_file() || meta.file_attributes() & 0x400 != 0 {
        return Err(INVALID.into());
    }
    let mut buf = vec![0u16; 32768];
    // SAFETY: the file remains open and buf is a writable UTF-16 buffer of the stated size.
    let n = unsafe {
        GetFinalPathNameByHandleW(f.as_raw_handle(), buf.as_mut_ptr(), buf.len() as u32, 0)
    } as usize;
    if n == 0 || n >= buf.len() {
        return Err(UNAVAILABLE.into());
    }
    let full = String::from_utf16(&buf[..n]).map_err(|_| INVALID)?;
    if !full
        .strip_prefix(r"\\?\")
        .is_some_and(|s| s.eq_ignore_ascii_case(text))
    {
        return Err(INVALID.into());
    }
    Ok(f)
}

fn asset_target(name: &str) -> bool {
    !name.is_empty()
        && name.len() <= 200
        && name.split('/').count() <= 16
        && name.split('/').all(|part| {
            let stem = part
                .split('.')
                .next()
                .unwrap_or_default()
                .to_ascii_uppercase();
            !part.is_empty()
                && part.len() <= 100
                && !part.starts_with('.')
                && !part.ends_with('.')
                && part
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-' | b'.'))
                && !matches!(stem.as_str(), "CON" | "PRN" | "AUX" | "NUL")
                && !(stem.len() == 4
                    && (stem.starts_with("COM") || stem.starts_with("LPT"))
                    && stem.as_bytes()[3].is_ascii_digit())
        })
}

#[derive(Default)]
struct Manifest {
    sources: Vec<(PathBuf, PathBuf)>,
    names: HashSet<String>,
}
impl Manifest {
    fn add(&mut self, source: PathBuf, target: PathBuf) -> Result<(), String> {
        let key = target
            .to_str()
            .ok_or(INVALID)?
            .replace('/', "\\")
            .to_ascii_lowercase();
        if self.sources.len() >= MAX_FILES || !self.names.insert(key) {
            return Err(INVALID.into());
        }
        self.sources.push((source, target));
        Ok(())
    }

    fn install(&self, stage: &Stage) -> Result<(), String> {
        let mut remaining = MAX_TOTAL;
        for (source, target) in &self.sources {
            let input = source_file(source)?;
            let len = input.metadata().map_err(|_| UNAVAILABLE)?.len();
            if len > remaining {
                return Err(INVALID.into());
            }
            let output = stage.path.join(target);
            fs::create_dir_all(output.parent().ok_or(INVALID)?).map_err(|_| INVALID)?;
            // A new file inherits the protected staging ACL. Do not preserve source ACLs,
            // hardlinks, reparse points or additional streams.
            let mut file = File::create_new(output).map_err(|_| INVALID)?;
            let n = io::copy(&mut input.take(len + 1), &mut file).map_err(|_| UNAVAILABLE)?;
            if n != len {
                return Err(INVALID.into());
            }
            remaining -= len;
        }
        Ok(())
    }

    fn runtime(&mut self, exe: &Path, runtime: Runtime) -> Result<(), String> {
        let base = exe.parent().ok_or(INVALID)?;
        let expected = match runtime {
            Runtime::Python => "python.exe",
            Runtime::Node => "node.exe",
        };
        if !exe
            .file_name()
            .is_some_and(|s| s.eq_ignore_ascii_case(expected))
        {
            return Err(INVALID.into());
        }
        source_file(exe)?;
        self.add(exe.into(), "agent.exe".into())?;
        for dll in [
            "vcruntime140.dll",
            "vcruntime140_1.dll",
            "msvcp140.dll",
            "msvcp140_1.dll",
            "msvcp140_2.dll",
            "msvcp140_atomic_wait.dll",
            "concrt140.dll",
        ] {
            let p = base.join(dll);
            if p.try_exists().map_err(|_| UNAVAILABLE)? {
                self.add(p, dll.into())?;
            }
        }
        if runtime == Runtime::Python {
            let mut found = false;
            for v in 10..=14 {
                let name = format!("python3{v}.dll");
                let p = base.join(&name);
                if p.try_exists().map_err(|_| UNAVAILABLE)? {
                    if found {
                        return Err(INVALID.into());
                    }
                    found = true;
                    self.add(p, name.into())?;
                }
            }
            if !found {
                return Err(UNAVAILABLE.into());
            }
            if base.join("python3.dll").is_file() {
                self.add(base.join("python3.dll"), "python3.dll".into())?;
            }
            self.library(base, Path::new("Lib"), 0)?;
            self.library(base, Path::new("DLLs"), 0)?;
        }
        Ok(())
    }

    // Treat the selected base runtime as trusted. Exclude site-packages, user startup
    // hooks, bytecode caches, tests, packaging tools and all non-library files.
    fn library(&mut self, base: &Path, rel: &Path, depth: usize) -> Result<(), String> {
        if depth > 8 {
            return Err(INVALID.into());
        }
        let dir = base.join(rel);
        ordinary(&dir, true)?;
        let dll = rel == Path::new("DLLs");
        for entry in fs::read_dir(&dir).map_err(|_| UNAVAILABLE)? {
            let entry = entry.map_err(|_| UNAVAILABLE)?;
            let name = entry.file_name();
            let lower = name.to_string_lossy().to_ascii_lowercase();
            if matches!(
                lower.as_str(),
                "site-packages"
                    | "__pycache__"
                    | "test"
                    | "tests"
                    | "ensurepip"
                    | "idlelib"
                    | "turtledemo"
                    | "tkinter"
                    | "sitecustomize.py"
                    | "usercustomize.py"
            ) {
                continue;
            }
            let ty = entry.file_type().map_err(|_| UNAVAILABLE)?;
            let target = rel.join(&name);
            if ty.is_dir() && !dll {
                self.library(base, &target, depth + 1)?;
            } else if (dll && (lower.ends_with(".pyd") || lower.ends_with(".dll")))
                || (!dll && lower.ends_with(".py"))
            {
                self.add(entry.path(), target)?;
            }
        }
        Ok(())
    }
}

/// Run only the selected interpreter, script and explicitly named additional files.
/// The supplied arguments follow the script name. They cannot replace interpreter flags.
pub fn run_script<F>(
    runtime: Runtime,
    exe: &Path,
    script: &Path,
    args: &[&str],
    files: &[(PathBuf, String)],
    timeout: u64,
    broker: F,
) -> Result<(u32, usize), String>
where
    F: FnOnce(File, File, Arc<AtomicBool>) -> Result<usize, String> + Send + 'static,
{
    if !(1..=600).contains(&timeout) || args.len() > 256 || files.len() > MAX_ASSETS {
        return Err(INVALID.into());
    }
    let ext = script
        .extension()
        .and_then(|s| s.to_str())
        .ok_or(INVALID)?
        .to_ascii_lowercase();
    let mut flags = match (runtime, ext.as_str()) {
        (Runtime::Python, "py") => vec!["-I", "-S", "-B", "-u", "-X", "utf8"],
        (Runtime::Node, "js" | "mjs" | "cjs") => vec![
            "--no-global-search-paths",
            "--preserve-symlinks",
            "--preserve-symlinks-main",
            "--",
        ],
        _ => return Err(INVALID.into()),
    };
    let entry = format!("agent.{ext}");
    flags.push(&entry);
    flags.extend_from_slice(args);
    let mut manifest = Manifest::default();
    manifest.add(script.into(), Path::new("app").join(&entry))?;
    for (source, name) in files {
        if !asset_target(name) {
            return Err(INVALID.into());
        }
        manifest.add(source.clone(), Path::new("app").join(name))?;
    }
    manifest.runtime(exe, runtime)?;
    let mut profile = Profile::new()?;
    let mut stage = Stage::new(&profile)?;
    stage.interpreter = true;
    stage.cwd = stage.path.join("app");
    manifest.install(&stage)?;
    if runtime == Runtime::Python {
        fs::write(stage.path.join("agent._pth"), b"Lib\nDLLs\napp\n").map_err(|_| UNAVAILABLE)?;
    }
    let result = supervise(&stage, &profile, &flags, timeout, broker);
    stage.remove()?;
    profile.remove()?;
    result
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn manifest_targets_are_portable_relative_paths() {
        for bad in [
            "", "/app", "a//b", "a/../b", "a/./b", r"C:\app", "a:b", "a.", "aux.txt", "com1",
            "lib/NUL", ".config", "a\\b",
        ] {
            assert!(!asset_target(bad), "{bad}");
        }
        assert!(asset_target("data/dependency-1.txt"));
    }
}
