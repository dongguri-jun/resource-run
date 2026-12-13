//! Interoperate with GNU sem -j1 without spawning Perl. The short-lived flock
//! serializes membership changes; the hard links, not the flock, hold the slot.
use crate::state;
use std::{
    fs::{self, File, OpenOptions},
    io,
    os::unix::fs::{MetadataExt, OpenOptionsExt},
    path::{Path, PathBuf},
    process,
};

pub struct Semaphore {
    lock: PathBuf,
    anchor: PathBuf,
    host: String,
}

pub struct Slot {
    owner: PathBuf,
    child: Option<PathBuf>,
}

fn host_name() -> io::Result<String> {
    let mut bytes = [0u8; 256];
    // gethostname writes at most the supplied buffer size.
    if unsafe { libc::gethostname(bytes.as_mut_ptr().cast(), bytes.len()) } != 0 {
        return Err(io::Error::last_os_error());
    }
    let len = bytes.iter().position(|b| *b == 0).unwrap_or(bytes.len());
    let host: String = String::from_utf8_lossy(&bytes[..len])
        .split_whitespace()
        .collect();
    if host.contains('/') {
        return Err(io::Error::other("invalid host name"));
    }
    Ok(if host.is_empty() {
        "nohostname".into()
    } else {
        host.to_ascii_lowercase()
    })
}

fn open(path: &Path) -> io::Result<File> {
    OpenOptions::new()
        .create(true)
        .truncate(false)
        .write(true)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW)
        .open(path)
}

impl Semaphore {
    pub fn new(dir: &Path) -> io::Result<Self> {
        let home = dir.join("parallel");
        state::private_dir(&home)?;
        let base = home.join("semaphores");
        state::private_dir(&base)?;
        // getuid is infallible and matches Python os.getuid().
        let name = format!("id-codex-resource-heavy-{}", unsafe { libc::getuid() });
        Ok(Self {
            lock: base.join(format!("{name}.lock")),
            anchor: base.join(&name).join(&name),
            host: host_name()?,
        })
    }

    fn remove_dead(&self) -> io::Result<()> {
        for entry in fs::read_dir(self.anchor.parent().unwrap())? {
            let entry = entry?;
            let name = entry.file_name();
            if let Some((pid, host)) = name.to_str().and_then(|s| s.split_once('@'))
                && host == self.host
                && let Ok(pid) = pid.parse::<i32>()
                && pid > 0
                && !state::alive(pid)
            {
                match fs::remove_file(entry.path()) {
                    Err(e) if e.kind() != io::ErrorKind::NotFound => return Err(e),
                    _ => {}
                }
            }
        }
        Ok(())
    }

    pub fn try_acquire(&self) -> io::Result<Option<Slot>> {
        let lock = open(&self.lock)?;
        match lock.try_lock() {
            Ok(()) => {}
            Err(fs::TryLockError::WouldBlock) => return Ok(None),
            Err(fs::TryLockError::Error(err)) => return Err(err),
        }
        // GNU sem may unlink the lock before closing its descriptor.
        match fs::metadata(&self.lock) {
            Ok(meta) if meta.ino() == lock.metadata()?.ino() => {}
            Ok(_) => return Ok(None),
            Err(err) if err.kind() == io::ErrorKind::NotFound => return Ok(None),
            Err(err) => return Err(err),
        }
        state::private_dir(self.anchor.parent().unwrap())?;
        let anchor = open(&self.anchor)?;
        if anchor.metadata()?.nlink() > 1 {
            self.remove_dead()?;
            if anchor.metadata()?.nlink() > 1 {
                return Ok(None);
            }
        }
        let owner = self
            .anchor
            .with_file_name(format!("{}@{}", process::id(), self.host));
        fs::hard_link(&self.anchor, &owner)?;
        Ok(Some(Slot { owner, child: None }))
    }
}
impl Slot {
    // Keep the slot occupied if the supervising CLI is killed while the
    // direct child is alive. Both implementations reap dead PID links.
    pub fn track(&mut self, pid: u32) -> io::Result<()> {
        let name = self.owner.file_name().unwrap().to_string_lossy();
        let host = name.split_once('@').unwrap().1;
        let child = self.owner.with_file_name(format!("{pid}@{host}"));
        fs::hard_link(&self.owner, &child)?;
        self.child = Some(child);
        Ok(())
    }
}
impl Drop for Slot {
    fn drop(&mut self) {
        if let Some(path) = &self.child {
            let _ = fs::remove_file(path);
        }
        let _ = fs::remove_file(&self.owner);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn only_one_owner_and_recover_dead_pid() {
        let dir = tempfile::tempdir().unwrap();
        let sem = Semaphore::new(dir.path()).unwrap();
        let slot = sem.try_acquire().unwrap().unwrap();
        assert!(sem.try_acquire().unwrap().is_none());
        let dead = slot
            .owner
            .with_file_name(format!("2147483647@{}", sem.host));
        fs::hard_link(&slot.owner, &dead).unwrap();
        drop(slot);
        assert!(sem.try_acquire().unwrap().is_some());
        assert!(!dead.exists());
    }
}
