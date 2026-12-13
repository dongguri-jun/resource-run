//! Live FIFO metadata only. The shared semaphore remains the execution lock.
//! The original caller holds argv, stdin, credentials and environment in memory.
use crate::{clock, domain::Profile, metrics, state};
use serde::{Deserialize, Serialize};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    fs::{self, OpenOptions},
    io,
    os::unix::fs::OpenOptionsExt,
    path::{Path, PathBuf},
    process,
};

#[derive(Serialize, Deserialize)]
struct Entry {
    run_id: String,
    pid: i32,
    birth: Option<(u64, u64)>,
    profile: Profile,
    submitted_at: String,
    key: Option<String>,
    leader: Option<String>,
    result: Option<i32>,
    running: bool,
}

#[derive(Default, Serialize, Deserialize)]
struct Queue {
    entries: Vec<Entry>,
    last_finished_ms: Option<u64>,
}

// PID reuse must not leave a phantom job at the head of an unbounded queue.
fn birth(pid: i32) -> Option<(u64, u64)> {
    let mut info = std::mem::MaybeUninit::<libc::proc_bsdinfo>::uninit();
    let size = std::mem::size_of::<libc::proc_bsdinfo>() as i32;
    // SAFETY: the PROC_PIDTBSDINFO output buffer is exactly size bytes.
    let n = unsafe {
        libc::proc_pidinfo(
            pid,
            libc::PROC_PIDTBSDINFO,
            0,
            info.as_mut_ptr().cast(),
            size,
        )
    };
    if n != size {
        return None;
    }
    let info = unsafe { info.assume_init() };
    Some((info.pbi_start_tvsec, info.pbi_start_tvusec))
}

impl Queue {
    fn read(dir: &Path) -> io::Result<Self> {
        let bytes = match fs::read(dir.join("queue.v1.json")) {
            Ok(bytes) => bytes,
            Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(Self::default()),
            Err(e) => return Err(e),
        };
        let mut q: Self = serde_json::from_slice(&bytes)?;
        q.entries.retain(|x| {
            state::alive(x.pid)
                && match (x.birth, birth(x.pid)) {
                    (Some(a), Some(b)) => a == b,
                    _ => true,
                }
        });
        Ok(q)
    }

    fn update<T>(dir: &Path, change: impl FnOnce(&mut Queue) -> io::Result<T>) -> io::Result<T> {
        let lock = OpenOptions::new()
            .create(true)
            .truncate(false)
            .write(true)
            .mode(0o600)
            .open(dir.join("queue.v1.lock"))?;
        lock.lock()?;
        let mut q = Self::read(dir)?;
        let result = change(&mut q)?;
        state::atomic_json(&dir.join("queue.v1.json"), &json!(q))?;
        Ok(result)
    }

    fn pending(&self) -> impl Iterator<Item = &Entry> {
        self.entries
            .iter()
            .filter(|e| e.leader.is_none() && !e.running)
    }
    fn head(&self, id: &str) -> bool {
        !self.entries.iter().any(|e| e.running)
            && self.pending().next().is_some_and(|e| e.run_id == id)
    }
    fn promote(&mut self, id: &str) -> io::Result<()> {
        let index = self
            .entries
            .iter()
            .position(|e| e.run_id == id && !e.running && e.leader.is_none())
            .ok_or_else(|| io::Error::new(io::ErrorKind::NotFound, "no such waiting request"))?;
        let e = self.entries.remove(index);
        self.entries.insert(0, e);
        Ok(())
    }

    fn public(&self) -> Value {
        let describe = |e: &Entry| {
            let followers = self
                .entries
                .iter()
                .filter(|x| x.leader.as_ref() == Some(&e.run_id))
                .count();
            json!({"run_id":e.run_id,"profile":e.profile,"submitted_at":e.submitted_at,"followers":followers})
        };
        let pressure = metrics::pressure();
        let waiting: Vec<_> = self
            .pending()
            .enumerate()
            .map(|(i, e)| {
                let mut row = describe(e);
                row["position"] = json!(i + 1);
                row["state"] = json!(if pressure != "normal" {
                    "waiting_for_memory"
                } else if i == 0 {
                    "waiting_for_slot"
                } else {
                    "queued"
                });
                row
            })
            .collect();
        let running = self.entries.iter().find(|e| e.running).map(describe);
        json!({"waiting":waiting,"running":running,"pressure":pressure})
    }
}

pub fn snapshot(dir: &Path, promote: Option<&str>) -> io::Result<Value> {
    if let Some(id) = promote {
        Queue::update(dir, |q| q.promote(id))?;
    }
    Ok(Queue::read(dir)?.public())
}

pub fn format_text(snapshot: &Value) -> String {
    let mut lines = vec![];
    let describe = |e: &Value| {
        format!(
            "{}  {}  {}  followers={}",
            e["run_id"].as_str().unwrap_or_default(),
            e["profile"].as_str().unwrap_or_default(),
            e["submitted_at"].as_str().unwrap_or_default(),
            e["followers"]
        )
    };
    if !snapshot["running"].is_null() {
        lines.push(format!("Running  {}", describe(&snapshot["running"])));
    }
    for e in snapshot["waiting"].as_array().into_iter().flatten() {
        lines.push(format!(
            "{}  {}  {}",
            e["position"],
            e["state"].as_str().unwrap_or_default(),
            describe(e)
        ));
    }
    if lines.is_empty() {
        "No active or waiting requests.".into()
    } else {
        lines.join("\n")
    }
}

pub struct Ticket {
    dir: PathBuf,
    id: String,
    pub queued_at_submit: usize,
    pub coalesced: bool,
}

impl Ticket {
    pub fn register(dir: &Path, id: &str, profile: Profile, key: Option<&str>) -> io::Result<Self> {
        let key = key.map(|k| format!("{:x}", Sha256::digest(k.as_bytes())));
        Queue::update(dir, |q| {
            let leader = key
                .as_ref()
                .and_then(|key| {
                    q.entries
                        .iter()
                        .find(|e| e.leader.is_none() && e.key.as_ref() == Some(key))
                })
                .map(|e| e.run_id.clone());
            let pid = process::id() as i32;
            let ticket = Self {
                dir: dir.to_owned(),
                id: id.to_owned(),
                queued_at_submit: q.pending().count(),
                coalesced: leader.is_some(),
            };
            q.entries.push(Entry {
                run_id: id.to_owned(),
                pid,
                birth: birth(pid),
                profile,
                submitted_at: clock::utc_stamp(),
                key,
                leader,
                result: None,
                running: false,
            });
            Ok(ticket)
        })
    }

    pub fn is_head(&self) -> io::Result<bool> {
        let q = Queue::read(&self.dir)?;
        if !q.entries.iter().any(|e| e.run_id == self.id) {
            return Err(io::Error::other("request lost"));
        }
        Ok(q.head(&self.id))
    }

    // Recheck order under the queue lock after obtaining the OS semaphore.
    pub fn claim(&self) -> io::Result<bool> {
        Queue::update(&self.dir, |q| {
            if !q.head(&self.id) {
                return Ok(false);
            }
            let e = q.entries.iter_mut().find(|e| e.run_id == self.id).unwrap();
            e.running = true;
            Ok(true)
        })
    }

    pub fn follow(&self) -> io::Result<Option<i32>> {
        let q = Queue::read(&self.dir)?;
        let e = q
            .entries
            .iter()
            .find(|e| e.run_id == self.id)
            .ok_or_else(|| io::Error::other("request lost"))?;
        if let Some(code) = e.result {
            return Ok(Some(code));
        }
        if !q
            .entries
            .iter()
            .any(|t| Some(&t.run_id) == e.leader.as_ref())
        {
            return Err(io::Error::other("original request disappeared"));
        }
        Ok(None)
    }

    pub fn finish(&self, code: i32, finished: Option<u64>) -> io::Result<Option<u64>> {
        Queue::update(&self.dir, |q| {
            let previous = q.last_finished_ms;
            q.entries.retain(|e| e.run_id != self.id);
            for e in &mut q.entries {
                if e.leader.as_ref() == Some(&self.id) {
                    e.result = Some(code);
                }
            }
            if let Some(t) = finished {
                q.last_finished_ms = Some(t);
            }
            Ok(previous)
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn fifo_promotion_and_result_fanout() {
        let dir = tempfile::tempdir().unwrap();
        let dir = dir.path();
        let ticket = |id, key| Ticket::register(dir, id, Profile::Background, key).unwrap();
        let a = ticket("a", Some("private"));
        let b = ticket("b", None);
        let c = ticket("c", None);
        let d = ticket("d", Some("private"));
        assert!(a.is_head().unwrap());
        assert!(!b.claim().unwrap());
        assert_eq!(
            snapshot(dir, None).unwrap()["waiting"]
                .as_array()
                .unwrap()
                .len(),
            3
        );
        assert!(
            !fs::read_to_string(dir.join("queue.v1.json"))
                .unwrap()
                .contains("private")
        );
        snapshot(dir, Some("c")).unwrap();
        assert!(!a.claim().unwrap());
        assert!(c.claim().unwrap());
        assert!(snapshot(dir, Some("c")).is_err());
        c.finish(0, None).unwrap();
        assert!(a.claim().unwrap());
        assert!(d.follow().unwrap().is_none());
        a.finish(42, None).unwrap();
        assert_eq!(d.follow().unwrap(), Some(42));
        assert!(b.is_head().unwrap());
    }
    #[test]
    fn vanished_leader_never_replays_a_duplicate() {
        let tmp = tempfile::tempdir().unwrap();
        let dir = tmp.path();
        let _a = Ticket::register(dir, "a", Profile::Background, Some("a")).unwrap();
        let b = Ticket::register(dir, "b", Profile::Background, Some("a")).unwrap();
        Queue::update(dir, |q| {
            q.entries[0].pid = i32::MAX;
            Ok(())
        })
        .unwrap();
        assert!(b.follow().is_err());
        let n = Ticket::register(dir, "n", Profile::Default, None).unwrap();
        assert!(n.is_head().unwrap());
    }
}
