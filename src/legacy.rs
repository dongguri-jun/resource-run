//! A Python caller already waiting in GNU sem may execute the upgraded binary.
//! Native requests never serialize the command or pass it through a shell.
use crate::{
    domain::{Outcome, Progress},
    state,
};
use serde_json::json;
use std::{
    env,
    ffi::OsString,
    io,
    path::{Path, PathBuf},
};

pub struct Guard {
    pub command: Vec<OsString>,
    pub id: String,
    pub active: PathBuf,
    pub deadline: f64,
    pub immediate: bool,
    pub group: i32,
    result: PathBuf,
    structured: bool,
}

impl Guard {
    pub fn read(dir: &Path) -> Option<Self> {
        let value = |key| env::var(key).ok().filter(|x| !x.is_empty());
        let command: Vec<String> = serde_json::from_str(&value("RESOURCE_COMMAND_JSON")?).ok()?;
        let deadline: f64 = value("RESOURCE_DEADLINE")?.parse().ok()?;
        let group: i32 = value("RESOURCE_SEM_PGID")?.parse().ok()?;
        if command.is_empty() || !deadline.is_finite() || group <= 0 {
            return None;
        }
        Some(Self {
            command: command.into_iter().map(OsString::from).collect(),
            id: value("RESOURCE_RUN_ID")?,
            active: value("RESOURCE_ACTIVE_FILE")
                .map_or_else(|| dir.join("active.json"), PathBuf::from),
            deadline,
            group,
            immediate: value("RESOURCE_ALLOW_IMMEDIATE").as_deref() == Some("1"),
            result: value("RESOURCE_RESULT_FILE")?.into(),
            structured: value("RESOURCE_RESULT_VERSION").as_deref() == Some("1"),
        })
    }

    pub fn join(&self) -> bool {
        // Only rejoin the existing isolated group selected by the Python launcher.
        unsafe { libc::getpgrp() == self.group || libc::setpgid(0, self.group) == 0 }
    }

    pub fn publish(&self, p: &Progress, outcome: Option<Outcome>) -> io::Result<()> {
        let mut data = if self.structured {
            json!(p)
        } else if let Some(result) = outcome {
            json!(result.0)
        } else {
            return Ok(());
        };
        if self.structured
            && let Some(Outcome(code, reason)) = outcome
        {
            data["code"] = json!(code);
            data["reason"] = json!(reason);
        }
        state::atomic_json(&self.result, &data)
    }
}
