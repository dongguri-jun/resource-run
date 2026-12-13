//! Bounded, private admission measurements. The v1 run history remains unchanged.
use crate::{
    clock,
    domain::{self, Profile},
    metrics::{self, Sample},
    queue::Ticket,
};
use serde_json::{Value, json};
use std::{
    collections::VecDeque,
    fs::{self, File, OpenOptions},
    io::{self, BufRead, BufReader, Write},
    os::unix::fs::OpenOptionsExt,
    path::Path,
    time::{SystemTime, UNIX_EPOCH},
};

/// Only use fields computed in this process. Recent history may belong to a different caller.
pub fn failure(detail: &Value, started: Option<bool>) -> String {
    let reason = detail["reason"].as_str().unwrap_or("runner_error");
    let code = &detail["exit_code"];
    let description = match reason {
        "memory_timeout" => "heavy job not started: waiting for normal memory pressure timed out",
        "slot_timeout" => "heavy job not started: shared slot wait timed out",
        "admission_timeout" => "heavy job not started: wait timeout expired before launch",
        "coalesce_timeout" => "duplicate stopped waiting; original job may still be active",
        "coalesced" => "duplicate received the original job's exit code",
        "spawn_error" if code == 127 => {
            "heavy job not started: executable or interpreter not found"
        }
        "spawn_error" => "heavy job not started: could not launch executable",
        "command_exit" => "child command failed",
        "cancelled" => "request cancelled by signal",
        _ => "runner could not complete the request",
    };
    let started = match started {
        Some(true) => "yes",
        Some(false) => "no",
        None => "unknown",
    };
    let profile = detail["profile"].as_str().unwrap_or("default");
    let pressure = detail["pressure"].as_str().unwrap_or("unknown");
    let id = detail["run_id"].as_str().unwrap_or("unknown");
    format!(
        "resource: {description} [reason={reason} exit={code} started={started} profile={profile} pressure={pressure} wait_ms={} run_id={id}]",
        detail["wait_ms"]
    )
}

pub fn wall_ms() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_millis() as u64
}

fn delta(first: Option<u64>, last: Option<u64>) -> Option<u64> {
    last.zip(first).map(|(b, a)| b.saturating_sub(a))
}

pub struct Measurements {
    first: Sample,
    last: Sample,
    submitted: f64,
    measured: f64,
    blocked_since: Option<f64>,
    blocked_seconds: f64,
    first_warning: Option<Sample>,
    recovered_at: Option<u64>,
    pub worker_cap: Option<i32>,
}

impl Measurements {
    pub fn new(submitted: f64) -> Self {
        let first = metrics::sample();
        Self {
            first,
            last: first,
            submitted,
            measured: submitted,
            blocked_since: None,
            blocked_seconds: 0.,
            first_warning: None,
            recovered_at: None,
            worker_cap: None,
        }
    }

    pub fn observe(&mut self, label: &str, now: f64) {
        if label != "normal" {
            self.blocked_since.get_or_insert(now);
            self.first_warning.get_or_insert_with(metrics::sample);
        } else if let Some(start) = self.blocked_since.take() {
            self.blocked_seconds += (now - start).max(0.);
            self.recovered_at = Some(wall_ms());
        }
    }

    pub fn measure(&mut self, now: f64) {
        self.measured = now;
        self.last = metrics::sample();
    }

    pub fn select_cap(&mut self) -> i32 {
        self.measure(clock::monotonic());
        let cap = domain::worker_cap(
            self.first_warning.is_some(),
            delta(self.first.swapouts, self.last.swapouts),
            delta(self.first.pageouts, self.last.pageouts),
        );
        self.worker_cap = Some(cap);
        cap
    }

    pub fn record(
        &self,
        event: &Value,
        ticket: &Ticket,
        profile: Profile,
        timeout: Option<f64>,
        last_job: Option<u64>,
    ) -> Value {
        let elapsed = self.measured - self.submitted;
        let rate =
            |count: Option<u64>| count.filter(|_| elapsed >= 0.1).map(|n| n as f64 / elapsed);
        let blocked = self.blocked_seconds
            + self
                .blocked_since
                .map_or(0., |t| (self.measured - t).max(0.));
        let recovery = self
            .recovered_at
            .zip(last_job)
            .and_then(|(now, prev)| now.checked_sub(prev));
        json!({
            "schema_version":1, "timestamp":event["timestamp"], "run_id":event["run_id"],"profile":profile,
            "timeout_seconds":timeout,"coalesced":ticket.coalesced,"reason":event["reason"],"exit_code":event["exit_code"],
            "queued_at_submit":ticket.queued_at_submit, "worker_cap":self.worker_cap,
            "pressure":event["pressure"], "blocked_pressure":event["blocked_pressure"],
            "pressure_wait_ms":(blocked*1000.).round() as u64,"recovery_after_job_ms":recovery,
            "compressed_bytes":self.last.compressed_bytes, "swap_used_bytes":self.last.swap_used_bytes,
            "first_blocked_sample":self.first_warning,
            "swap_growth_bytes_per_second":rate(delta(self.first.swap_used_bytes,self.last.swap_used_bytes)),
            "pageouts_per_second":rate(delta(self.first.pageouts,self.last.pageouts)),
            "swapouts_per_second":rate(delta(self.first.swapouts,self.last.swapouts)),
            "wait_ms":event["wait_ms"]
        })
    }
}

const CAP: u64 = 4 * 1024 * 1024;
const CURRENT: &str = "diagnostics.v1.jsonl";
const PREVIOUS: &str = "diagnostics.v1.previous.jsonl";

pub fn append(dir: &Path, data: &Value) -> io::Result<()> {
    let mut line = serde_json::to_vec(data)?;
    line.push(b'\n');
    let lock = OpenOptions::new()
        .create(true)
        .write(true)
        .truncate(false)
        .mode(0o600)
        .open(dir.join("diagnostics.v1.lock"))?;
    lock.lock()?;
    let path = dir.join(CURRENT);
    if path
        .metadata()
        .is_ok_and(|m| m.len() + line.len() as u64 > CAP)
    {
        fs::rename(&path, dir.join(PREVIOUS))?;
    }
    OpenOptions::new()
        .create(true)
        .append(true)
        .mode(0o600)
        .open(path)?
        .write_all(&line)
}

pub fn recent(dir: &Path, limit: usize) -> io::Result<Value> {
    let mut rows = VecDeque::new();
    let mut corrupt = 0;
    for name in [PREVIOUS, CURRENT] {
        let file = match File::open(dir.join(name)) {
            Err(e) if e.kind() == io::ErrorKind::NotFound => continue,
            f => f?,
        };
        for line in BufReader::new(file).split(b'\n') {
            match serde_json::from_slice::<Value>(&line?) {
                Ok(v) if v["schema_version"] == 1 && v["run_id"].is_string() => {
                    if rows.len() == limit {
                        rows.pop_front();
                    }
                    rows.push_back(v);
                }
                _ => corrupt += 1,
            }
        }
    }
    Ok(json!({"events":rows.into_iter().rev().collect::<Vec<_>>(),"corrupt_lines":corrupt}))
}

pub fn format_text(report: &Value) -> String {
    let mut lines = vec![];
    for e in report["events"].as_array().into_iter().flatten() {
        let mut text = String::new();
        for field in [
            "timestamp",
            "run_id",
            "profile",
            "reason",
            "exit_code",
            "queued_at_submit",
            "pressure_wait_ms",
            "recovery_after_job_ms",
            "worker_cap",
            "compressed_bytes",
            "swap_used_bytes",
            "swap_growth_bytes_per_second",
            "pageouts_per_second",
            "swapouts_per_second",
        ] {
            if !e[field].is_null() {
                text.push_str(&format!(" {field}={}", e[field]));
            }
        }
        lines.push(text.trim().to_owned());
    }
    if lines.is_empty() {
        "No admission diagnostics yet.".into()
    } else {
        lines.join("\n")
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn records_the_blocked_interval_and_real_rates() {
        let tmp = tempfile::tempdir().unwrap();
        let t = Ticket::register(tmp.path(), "abc", Profile::Batch, None).unwrap();
        let mut m = Measurements::new(0.);
        m.observe("warning", 1.);
        m.observe("critical", 2.);
        m.observe("normal", 4.);
        assert_eq!(m.select_cap(), 1);
        m.measured = 5.;
        m.first.pageouts = Some(20);
        m.last.pageouts = Some(30);
        m.first.swap_used_bytes = Some(128);
        m.last.swap_used_bytes = Some(1024 + 128);
        let prev = m.recovered_at.unwrap() - 450;
        let record = m.record(
            &json!({"run_id":"abc"}),
            &t,
            Profile::Batch,
            Some(1800.),
            Some(prev),
        );
        assert_eq!(record["pressure_wait_ms"], 3000);
        assert_eq!(record["recovery_after_job_ms"], 450);
        assert_eq!(record["pageouts_per_second"], 2.);
        assert_eq!(record["swap_growth_bytes_per_second"], 204.8);
        append(tmp.path(), &record).unwrap();
        assert_eq!(recent(tmp.path(), 1).unwrap()["events"][0]["worker_cap"], 1);
    }
}

#[cfg(test)]
mod failure_tests {
    use super::*;

    #[test]
    fn same_exit_status_distinguishes_admission_from_child_failure() {
        let mut detail = json!({"reason":"memory_timeout","exit_code":75,"pressure":"warning",
            "profile":"quick","wait_ms":5001,"run_id":"fixture","unused":"SENSITIVE"});
        let s = failure(&detail, Some(false));
        assert!(s.contains("reason=memory_timeout exit=75 started=no profile=quick pressure=warning wait_ms=5001 run_id=fixture"));
        assert!(!s.contains("SENSITIVE"));
        detail["reason"] = json!("command_exit");
        let s = failure(&detail, Some(true));
        assert!(s.contains("reason=command_exit exit=75 started=yes"));
        assert!(!s.contains("timed out"));
    }

    #[test]
    fn follower_and_spawn_errors_are_not_child_failures() {
        for (reason, code, expected) in [
            ("spawn_error", 127, "not found"),
            ("spawn_error", 126, "could not launch"),
            ("coalesce_timeout", 75, "may still be active"),
            ("coalesced", 75, "original job"),
            ("slot_timeout", 75, "shared slot"),
            ("admission_timeout", 75, "before launch"),
            ("cancelled", 130, "cancelled by signal"),
            ("runner_error", 70, "runner could not"),
        ] {
            let s = failure(&json!({"reason":reason,"exit_code":code}), None);
            assert!(s.contains(expected) && s.contains("started=unknown"));
        }
    }
}
