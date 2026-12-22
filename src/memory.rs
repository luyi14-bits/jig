//! Scope-, role- and encoder-specific local history. No implicit network calls.
use crate::firewall::state_child;
use serde::{Deserialize, Serialize, de::DeserializeOwned};
use sha2::{Digest, Sha256};
use std::fs::{self, File, OpenOptions};
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use uuid::Uuid;

pub(crate) fn digest(value: &str) -> String {
    format!("{:x}", Sha256::digest(value.as_bytes()))
}

pub(crate) fn private_dir(path: &Path) -> Result<(), String> {
    // Walk outward from the Guard's workspace state directory. Recursive
    // create_dir_all would follow an existing link before we could reject it.
    if path.file_name().is_some_and(|part| part == ".jig") {
        return state_child(path, true);
    }
    private_dir(path.parent().ok_or("Invalid engine directory")?)?;
    #[allow(unused_mut)]
    let mut builder = fs::DirBuilder::new();
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        builder.mode(0o700);
    }
    if let Err(e) = builder.create(path)
        && e.kind() != std::io::ErrorKind::AlreadyExists
    {
        return Err("Cannot create engine state directory".into());
    }
    state_child(path, true)
}

// The temporary file and final path share a filesystem. Readers only see complete JSON.
pub(crate) fn save(path: &Path, value: &impl Serialize) -> Result<(), String> {
    let parent = path.parent().ok_or("Invalid state path")?;
    private_dir(parent)?;
    state_child(path, false)?;
    let temp = parent.join(format!(".{}.tmp", Uuid::new_v4()));
    let mut options = OpenOptions::new();
    options.create_new(true).write(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        options.mode(0o600);
    }
    let mut file = options
        .open(&temp)
        .map_err(|_| "Cannot create state file")?;
    let written = (|| {
        serde_json::to_writer(&mut file, value).map_err(|_| "Cannot serialize engine state")?;
        file.flush()
            .and_then(|_| file.sync_all())
            .map_err(|_| "Cannot persist engine state")?;
        drop(file);
        fs::rename(&temp, path).map_err(|_| "Cannot publish engine state".to_string())
    })();
    if written.is_err() {
        let _ = fs::remove_file(temp);
    }
    written
}

pub(crate) fn load<T: DeserializeOwned>(path: &Path, max_bytes: u64) -> Result<T, String> {
    state_child(path, false)?;
    let metadata = path.symlink_metadata().map_err(|_| "No saved state")?;
    if !metadata.is_file() || metadata.len() > max_bytes {
        return Err("Invalid saved state".into());
    }
    let mut bytes = Vec::new();
    File::open(path)
        .and_then(|file| file.take(max_bytes + 1).read_to_end(&mut bytes))
        .map_err(|_| "Cannot read saved state")?;
    if bytes.len() as u64 > max_bytes {
        return Err("State size limit exceeded".into());
    }
    serde_json::from_slice(&bytes).map_err(|_| "Malformed saved state".into())
}

pub(crate) fn excerpt(text: &str, limit: usize) -> String {
    text.chars().take(limit).collect()
}

/// Best effort only. The host still owns file access and data retention.
pub(crate) fn redact(text: &str, key: &str) -> String {
    text.lines()
        .map(|line| {
            let lower = line.to_ascii_lowercase();
            if (!key.is_empty() && line.contains(key))
                || [
                    "bearer ",
                    "api_key",
                    "api-key",
                    "apikey",
                    "authorization",
                    "password",
                    "passwd",
                    "secret",
                    "token=",
                    "token:",
                    "sk-",
                    "ghp_",
                    "github_pat_",
                ]
                .iter()
                .any(|needle| lower.contains(needle))
            {
                "[redacted]"
            } else {
                line
            }
        })
        .collect::<Vec<_>>()
        .join("\n")
}

/// The offline baseline uses word and Chinese bigram overlap. It is lexical.
pub(crate) fn lexical(text: &str) -> Result<Vec<f32>, String> {
    let mut v = vec![0.0; 1024];
    let mut word = String::new();
    let mut previous = None;
    let mut add = |text: &str| {
        let hash = Sha256::digest(text.as_bytes());
        let idx = u16::from_le_bytes([hash[0], hash[1]]) as usize % v.len();
        v[idx] += if hash[2] < 128 { 1.0 } else { -1.0 };
    };
    for c in text.chars().take(4096).chain(std::iter::once(' ')) {
        let han = ('\u{3400}'..='\u{9fff}').contains(&c);
        if c.is_alphanumeric() && !han {
            word.extend(c.to_lowercase());
        } else if !word.is_empty() {
            add(&word);
            word.clear();
        }
        if han {
            add(&c.to_string());
            if let Some(prev) = previous {
                add(&format!("{prev}{c}"));
            }
            previous = Some(c);
        } else {
            previous = None;
        }
    }
    normalize(v)
}

pub(crate) fn normalize(mut vector: Vec<f32>) -> Result<Vec<f32>, String> {
    if vector.is_empty() || vector.len() > 16384 {
        return Err("Unsupported vector length".into());
    }
    let length = vector
        .iter()
        .map(|x| f64::from(*x).powi(2))
        .sum::<f64>()
        .sqrt();
    if !length.is_finite() || length == 0.0 {
        return Err("Invalid or empty vector".into());
    }
    for value in &mut vector {
        *value = (f64::from(*value) / length) as f32;
    }
    Ok(vector)
}

pub(crate) fn cosine(left: &[f32], right: &[f32]) -> Result<f64, String> {
    if left.len() != right.len() || left.is_empty() {
        return Err("Vector size mismatch".into());
    }
    let score = left
        .iter()
        .zip(right)
        .map(|(a, b)| f64::from(*a) * f64::from(*b))
        .sum::<f64>();
    if !score.is_finite() || score.abs() > 1.00001 {
        return Err("Invalid similarity".into());
    }
    Ok(score.clamp(-1.0, 1.0))
}

#[derive(Serialize, Deserialize)]
struct Entry {
    partition: String,
    session: String,
    text: String,
    vector: Option<Vec<f32>>,
}

pub(crate) struct History {
    directory: PathBuf,
    partition: String,
}

impl History {
    pub fn new(root: &Path, scope: &str, role: &str, encoder: &str) -> Self {
        let partition = digest(&serde_json::json!([scope, role, encoder]).to_string());
        Self {
            directory: root.join("history").join(&partition),
            partition,
        }
    }

    pub fn record(
        &self,
        session: &str,
        stage: &str,
        text: &str,
        vector: Option<Vec<f32>>,
    ) -> Result<(), String> {
        let id = digest(&serde_json::json!([session, stage]).to_string());
        save(
            &self.directory.join(format!("{id}.json")),
            &Entry {
                partition: self.partition.clone(),
                session: session.into(),
                text: excerpt(text, 500),
                vector,
            },
        )
    }

    pub fn search(&self, session: &str, query: &[f32]) -> Result<Vec<String>, String> {
        private_dir(&self.directory)?;
        let entries = fs::read_dir(&self.directory).map_err(|_| "Cannot read history")?;
        let mut best: Vec<(f64, String)> = Vec::new();
        for item in entries.flatten() {
            let path = item.path();
            if path.extension().is_none_or(|ext| ext != "json") {
                continue;
            }
            state_child(&path, false)?;
            let Ok(record) = load::<Entry>(&path, 512 * 1024) else {
                continue;
            };
            if record.partition != self.partition || record.session == session {
                continue;
            }
            let Some(vector) = record.vector else {
                continue;
            };
            let Ok(score) = cosine(query, &vector) else {
                continue;
            };
            if score >= 0.2 {
                best.push((score, excerpt(&record.text, 500)));
                best.sort_by(|a, b| b.0.total_cmp(&a.0).then_with(|| a.1.cmp(&b.1)));
                best.truncate(3);
            }
        }
        Ok(best.into_iter().map(|(_, text)| text).collect())
    }
}
