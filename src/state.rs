use crate::clock;
use serde_json::{Value, json};
use std::{
    ffi::OsStr,
    fs::{self, DirBuilder, OpenOptions},
    io::{self, Write},
    os::unix::fs::{DirBuilderExt, OpenOptionsExt, PermissionsExt},
    path::{Path, PathBuf},
    process,
    time::SystemTime,
};

pub fn private_dir(dir: &Path) -> io::Result<()> {
    DirBuilder::new().recursive(true).mode(0o700).create(dir)?;
    if dir.metadata()?.permissions().mode() & 0o777 != 0o700 {
        fs::set_permissions(dir, fs::Permissions::from_mode(0o700))?;
    }
    Ok(())
}

pub fn run_id() -> String {
    let mut bytes = [0u8; 16];
    // The destination has exactly 16 writable bytes.
    unsafe {
        libc::arc4random_buf(bytes.as_mut_ptr().cast(), bytes.len());
    }
    format!("{:032x}", u128::from_be_bytes(bytes))
}

pub fn atomic_json(path: &Path, value: &Value) -> io::Result<()> {
    let temp = path.with_file_name(format!(".active.{}", run_id()));
    let mut file = OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o600)
        .open(&temp)?;
    let result = file
        .write_all(&serde_json::to_vec(value)?)
        .and_then(|()| fs::rename(&temp, path));
    if result.is_err() {
        let _ = fs::remove_file(temp);
    }
    result
}

pub fn alive(pid: i32) -> bool {
    // Signal zero probes only; a permission error does not imply death.
    pid > 0
        && (unsafe { libc::kill(pid, 0) } == 0
            || io::Error::last_os_error().raw_os_error() != Some(libc::ESRCH))
}

pub fn active(path: &Path) -> Option<Value> {
    let job: Value = serde_json::from_slice(&fs::read(path).ok()?).ok()?;
    let pid = i32::try_from(job["pid"].as_i64()?).ok()?;
    let state = job["state"].as_str()?;
    if !matches!(state, "waiting_for_memory" | "running") || !alive(pid) {
        return None;
    }
    Some(
        json!({"pid":pid, "executable":job["executable"].as_str()?, "state":state, "started_at":job["started_at"].as_str()?}),
    )
}

/// Owned only inside the slot, so the next holder cannot race our cleanup.
pub struct Active<'a> {
    path: PathBuf,
    id: &'a str,
    executable: &'a OsStr,
}
impl<'a> Active<'a> {
    pub fn new(path: PathBuf, id: &'a str, command: &'a OsStr) -> io::Result<Self> {
        let active = Self {
            path,
            id,
            executable: Path::new(command).file_name().unwrap_or_default(),
        };
        active.set("waiting_for_memory", process::id())?;
        Ok(active)
    }
    pub fn set(&self, state: &str, pid: u32) -> io::Result<()> {
        atomic_json(
            &self.path,
            &json!({"run_id":self.id,"pid":pid,"state":state,
            "executable":self.executable.to_string_lossy(),"started_at":clock::local_stamp()}),
        )
    }
}
impl Drop for Active<'_> {
    fn drop(&mut self) {
        if let Ok(bytes) = fs::read(&self.path)
            && let Ok(job) = serde_json::from_slice::<Value>(&bytes)
            && job["run_id"] == self.id
        {
            let _ = fs::remove_file(&self.path);
        }
    }
}

pub fn sweep(dir: &Path) -> io::Result<()> {
    let active_file = dir.join("active.json");
    if active(&active_file).is_some() {
        return Ok(());
    }
    let now = SystemTime::now();
    for item in fs::read_dir(dir)?.flatten() {
        let name = item.file_name();
        let name = name.to_string_lossy();
        if (name.starts_with("result.") || name.starts_with(".active."))
            && let Ok(meta) = item.metadata()
            && meta.is_file()
            && let Ok(modified) = meta.modified()
            && now
                .duration_since(modified)
                .is_ok_and(|age| age.as_secs() >= 3600)
            && active(&active_file).is_none()
        {
            let _ = fs::remove_file(item.path());
        }
    }
    Ok(())
}
