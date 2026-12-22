//! Optional cross-process replay protection. Never treat a missing directory as an empty ledger.
use crate::Error;
use sha2::{Digest, Sha256};
use std::{
    fs::{self, File},
    io::ErrorKind,
    path::{Path, PathBuf},
};

pub(crate) struct Receipts(PathBuf);

fn checked(dir: &Path) -> Result<(), Error> {
    let meta = fs::symlink_metadata(dir).map_err(|_| Error::StorageUnavailable)?;
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        if meta.file_attributes() & 0x400 != 0 {
            return Err(Error::StorageUnavailable);
        }
    }
    if !meta.is_dir() || meta.is_symlink() {
        return Err(Error::StorageUnavailable);
    }
    Ok(())
}

impl Receipts {
    pub fn open(dir: &Path) -> Result<Self, Error> {
        checked(dir)?;
        let path = dir.canonicalize().map_err(|_| Error::StorageUnavailable)?;
        Ok(Self(path))
    }

    // Keys never contain NUL. Atomic create reserves an ID before any callback.
    // The filename does not contain the original role, ID or payload.
    pub fn claim(&self, role: &str, id: &str) -> Result<(), Error> {
        checked(&self.0)?;
        let hash = Sha256::digest(format!("jig-sdk-v1\0{role}\0{id}").as_bytes());
        let path = self.0.join(format!("{hash:x}.claim"));
        let file = File::create_new(path).map_err(|e| match e.kind() {
            ErrorKind::AlreadyExists => Error::DuplicateRequest,
            _ => Error::StorageUnavailable,
        })?;
        file.sync_all().map_err(|_| Error::StorageUnavailable)?;
        #[cfg(unix)]
        File::open(&self.0)
            .and_then(|dir| dir.sync_all())
            .map_err(|_| Error::StorageUnavailable)?;
        Ok(())
    }
}
