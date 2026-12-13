//! Version 1 run-history persistence and read-only summaries.
//!
//! The on-disk format is deliberately kept independent from the CLI.  It is
//! shared with the Python implementation during the migration, so this module
//! only records the documented JSON Lines schema and never stores a command,
//! its arguments, paths, environment, or output.

use std::cmp::max;
use std::collections::BTreeMap;
use std::fs::{self, File, OpenOptions};
use std::io::{self, BufRead, BufReader, Write};
use std::os::unix::fs::OpenOptionsExt;
use std::path::{Path, PathBuf};

use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};

const HISTORY_DAYS: u64 = 30;
const HISTORY_MAX_BYTES: u64 = 1_000_000_000;
const HISTORY_SEGMENT_BYTES: u64 = 16 * 1024 * 1024;
const SEGMENT_PREFIX: &str = "history.v1.";
const SEGMENT_SUFFIX: &str = ".jsonl";
const LEGACY_FILES: [&str; 2] = ["history.v1.previous.jsonl", "history.v1.jsonl"];

#[derive(Clone, Debug)]
struct Event {
    timestamp: String,
    reason: String,
    exit_code: i64,
    command_started: Option<bool>,
    pressure: Option<String>,
    blocked_pressure: Option<String>,
    wait_ms: Option<i64>,
    slot_wait_ms: Option<i64>,
    memory_wait_ms: Option<i64>,
    run_ms: Option<i64>,
}

#[derive(Clone, Debug)]
struct Segment {
    day: Date,
    numbered: bool,
    sequence: Option<u32>,
    path: PathBuf,
    size: u64,
}

/// Append one completed run to the current UTC-day segment.
///
/// `dir` is expected to exist and be private to the current user.  Appending
/// takes the shared v1 flock so that Python and Rust installations serialize
/// migration, retention, and writes together.
pub fn append(dir: &Path, event: &Value) -> io::Result<()> {
    let timestamp = event
        .as_object()
        .and_then(|object| object.get("timestamp"))
        .and_then(Value::as_str)
        .ok_or_else(|| invalid_input("history event requires a string timestamp"))?;
    let today = parse_timestamp(timestamp, true)
        .ok_or_else(|| invalid_input("history event timestamp is not UTC ISO-8601"))?
        .0;
    let mut data = serde_json::to_vec(event)?;
    data.push(b'\n');

    let lock = open_private(dir.join("history.v1.lock"), true)?;
    lock.lock()?;

    let cutoff = today.days_ago(HISTORY_DAYS.saturating_sub(1));
    migrate_legacy_files(dir, cutoff)?;
    let segments = read_segments(dir)?;
    let plan = retention_plan(&segments, today, data.len() as u64);

    for path in plan.expired.into_iter().chain(plan.evicted) {
        fs::remove_file(path)?;
    }

    let mut target = open_private(dir.join(plan.target_filename), true)?;
    target.write_all(&data)?;
    Ok(())
}

/// Summarize the most recent `days` UTC calendar days without creating files,
/// taking a lock, or migrating legacy files.
pub fn summary(dir: &Path, days: u64) -> io::Result<Value> {
    if days == 0 {
        return Err(invalid_input("history days must be at least one"));
    }
    let now = crate::clock::utc_stamp();
    let today = parse_timestamp(&now, true)
        .ok_or_else(|| invalid_input("clock returned an invalid UTC timestamp"))?
        .0;
    let cutoff = today.days_ago(days.saturating_sub(1));
    let mut statistics = HistoryStatistics::default();
    let mut corrupt_lines = 0_u64;

    let mut paths = read_segments(dir)?
        .into_iter()
        .filter(|segment| segment.day >= cutoff)
        .map(|segment| segment.path)
        .collect::<Vec<_>>();
    for name in LEGACY_FILES {
        paths.push(dir.join(name));
    }

    for path in paths {
        let file = match File::open(&path) {
            Ok(file) => file,
            Err(error) if error.kind() == io::ErrorKind::NotFound => continue,
            Err(error) => return Err(error),
        };
        for line in BufReader::new(file).split(b'\n') {
            let mut raw_line = line?;
            if raw_line.last() == Some(&b'\r') {
                raw_line.pop();
            }
            match std::str::from_utf8(&raw_line)
                .ok()
                .and_then(|line| serde_json::from_str::<Value>(line).ok())
                .and_then(|value| parse_event(&value))
            {
                Some(event) if event_day(&event.timestamp) >= Some(cutoff) => {
                    statistics.record(event)
                }
                Some(_) => {}
                None => corrupt_lines += 1,
            }
        }
    }

    Ok(statistics.into_value(days, cutoff, corrupt_lines))
}

/// Render the stable human-readable history report used by `resource history`.
pub fn format_text(summary: &Value) -> String {
    let object = summary.as_object();
    let cutoff = string_field(object, "cutoff_day").unwrap_or("none");
    let days = integer_field(object, "days").unwrap_or(0);
    let total = integer_field(object, "total_runs").unwrap_or(0);
    let started = integer_field(object, "started_runs").unwrap_or(0);
    let blocked = integer_field(object, "blocked_runs").unwrap_or(0);
    let mut lines = vec![
        format!("Run history since {cutoff} UTC ({days} days)"),
        format!("Total runs: {total} | Started: {started} | Blocked: {blocked}"),
    ];

    for (label, key) in [
        ("Reasons", "reasons"),
        ("Exit codes", "exit_codes"),
        ("Pressures", "pressures"),
        ("Blocked pressures", "blocked_pressures"),
    ] {
        lines.push(format!("{label}: {}", count_text(object, key)));
    }
    for (label, key) in [
        ("Total wait", "wait_ms"),
        ("Slot wait", "slot_wait_ms"),
        ("Memory wait", "memory_wait_ms"),
        ("Run time", "run_ms"),
    ] {
        if let Some(duration) = object
            .and_then(|value| value.get(key))
            .and_then(Value::as_object)
        {
            let count = integer_field(Some(duration), "count").unwrap_or(0);
            if count > 0 {
                lines.push(format!(
                    "{label} (ms, n={count}): min={}, p50={}, p90={}, max={}",
                    nullable_integer(duration.get("min_ms")),
                    nullable_integer(duration.get("p50_ms")),
                    nullable_integer(duration.get("p90_ms")),
                    nullable_integer(duration.get("max_ms")),
                ));
            }
        }
    }
    let latest = object
        .and_then(|value| value.get("latest_timestamp"))
        .and_then(Value::as_str)
        .unwrap_or("none");
    let corrupt = integer_field(object, "corrupt_lines").unwrap_or(0);
    lines.push(format!("Latest: {latest} | Corrupt lines: {corrupt}"));
    lines.join("\n")
}

#[derive(Clone, Copy, Debug, Eq, Ord, PartialEq, PartialOrd)]
struct Date {
    year: i32,
    month: u8,
    day: u8,
}

impl Date {
    fn days_ago(self, days: u64) -> Self {
        let ordinal = self.ordinal();
        if days >= ordinal.saturating_sub(1) as u64 {
            Self {
                year: 1,
                month: 1,
                day: 1,
            }
        } else {
            Self::from_ordinal(ordinal - days as i64)
        }
    }

    fn next_day(self) -> Self {
        Self::from_ordinal(self.ordinal() + 1)
    }

    fn previous_day(self) -> Self {
        if self.ordinal() == 1 {
            self
        } else {
            Self::from_ordinal(self.ordinal() - 1)
        }
    }

    fn ordinal(self) -> i64 {
        let completed_years = self.year as i64 - 1;
        let before_year = completed_years * 365 + completed_years / 4 - completed_years / 100
            + completed_years / 400;
        let before_month = (1..self.month)
            .map(|month| days_in_month(self.year, month) as i64)
            .sum::<i64>();
        before_year + before_month + self.day as i64
    }

    fn from_ordinal(ordinal: i64) -> Self {
        let mut remaining = ordinal.max(1);
        let mut year = 1;
        while remaining > days_in_year(year) as i64 {
            remaining -= days_in_year(year) as i64;
            year += 1;
        }
        let mut month = 1;
        while remaining > days_in_month(year, month) as i64 {
            remaining -= days_in_month(year, month) as i64;
            month += 1;
        }
        Self {
            year,
            month,
            day: remaining as u8,
        }
    }

    fn text(self) -> String {
        format!("{:04}-{:02}-{:02}", self.year, self.month, self.day)
    }
}

#[derive(Debug)]
struct RetentionPlan {
    expired: Vec<PathBuf>,
    evicted: Vec<PathBuf>,
    target_filename: String,
}

fn invalid_input(message: &str) -> io::Error {
    io::Error::new(io::ErrorKind::InvalidInput, message)
}

fn open_private(path: PathBuf, append: bool) -> io::Result<File> {
    let mut options = OpenOptions::new();
    options.create(true).write(true).mode(0o600);
    if append {
        options.append(true);
    } else {
        options.truncate(true);
    }
    options.open(path)
}

fn read_segments(dir: &Path) -> io::Result<Vec<Segment>> {
    let mut segments = Vec::new();
    let entries = match fs::read_dir(dir) {
        Ok(entries) => entries,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(segments),
        Err(error) => return Err(error),
    };
    for entry in entries {
        let entry = entry?;
        let path = entry.path();
        let Some(name) = path.file_name().and_then(|name| name.to_str()) else {
            continue;
        };
        let Some((day, numbered, sequence)) = parse_segment_name(name) else {
            continue;
        };
        segments.push(Segment {
            day,
            numbered,
            sequence,
            size: entry.metadata()?.len(),
            path,
        });
    }
    segments.sort_by(|left, right| {
        (left.day, left.numbered, &left.path).cmp(&(right.day, right.numbered, &right.path))
    });
    Ok(segments)
}

fn parse_segment_name(name: &str) -> Option<(Date, bool, Option<u32>)> {
    let middle = name
        .strip_prefix(SEGMENT_PREFIX)?
        .strip_suffix(SEGMENT_SUFFIX)?;
    let (raw_day, suffix) = middle.split_once('.')?;
    let day = parse_day(raw_day)?;
    if suffix.len() == 6 && suffix.bytes().all(|byte| byte.is_ascii_digit()) {
        return suffix
            .parse()
            .ok()
            .map(|sequence| (day, true, Some(sequence)));
    }
    let hash = suffix.strip_prefix("legacy-")?;
    if hash.len() == 64
        && hash
            .bytes()
            .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
    {
        return Some((day, false, None));
    }
    None
}

fn retention_plan(segments: &[Segment], today: Date, record_bytes: u64) -> RetentionPlan {
    let cutoff = today.days_ago(HISTORY_DAYS - 1);
    let mut expired = Vec::new();
    let mut active = Vec::new();
    let mut sequence = 0_u32;
    for segment in segments {
        if segment.day < cutoff {
            expired.push(segment.path.clone());
        } else {
            if segment.day == today
                && segment.numbered
                && let Some(number) = segment.sequence
            {
                sequence = number;
                if segment.size.saturating_add(record_bytes) > HISTORY_SEGMENT_BYTES {
                    sequence = sequence.saturating_add(1);
                }
            }
            active.push(segment);
        }
    }
    let mut total = active.iter().map(|segment| segment.size).sum::<u64>();
    let mut evicted = Vec::new();
    for segment in active {
        if total.saturating_add(record_bytes) <= HISTORY_MAX_BYTES {
            break;
        }
        evicted.push(segment.path.clone());
        total = total.saturating_sub(segment.size);
    }
    RetentionPlan {
        expired,
        evicted,
        target_filename: format!(
            "history.v1.{}.{}.jsonl",
            today.text(),
            format_args!("{sequence:06}")
        ),
    }
}

fn migrate_legacy_files(dir: &Path, cutoff: Date) -> io::Result<()> {
    for name in LEGACY_FILES {
        let path = dir.join(name);
        let bytes = match fs::read(&path) {
            Ok(bytes) => bytes,
            Err(error) if error.kind() == io::ErrorKind::NotFound => continue,
            Err(error) => return Err(error),
        };
        let content_id = format!("{:x}", Sha256::digest(&bytes));
        let mut by_day: BTreeMap<Date, Vec<Vec<u8>>> = BTreeMap::new();
        for line in json_lines(&bytes) {
            let Some(value) = std::str::from_utf8(line)
                .ok()
                .and_then(|raw| serde_json::from_str::<Value>(raw).ok())
            else {
                continue;
            };
            let Some(timestamp) = value
                .as_object()
                .and_then(|object| object.get("timestamp"))
                .and_then(Value::as_str)
            else {
                continue;
            };
            let Some((day, _)) = parse_timestamp(timestamp, false) else {
                continue;
            };
            if day >= cutoff {
                by_day.entry(day).or_default().push(line.to_vec());
            }
        }
        for (day, lines) in by_day {
            let target = dir.join(format!(
                "history.v1.{}.legacy-{content_id}.jsonl",
                day.text()
            ));
            let temporary = target.with_extension("pending");
            let mut stream = open_private(temporary.clone(), false)?;
            for line in lines {
                stream.write_all(&line)?;
                stream.write_all(b"\n")?;
            }
            drop(stream);
            fs::rename(temporary, target)?;
        }
        fs::remove_file(path)?;
    }
    Ok(())
}

fn json_lines(bytes: &[u8]) -> impl Iterator<Item = &[u8]> {
    bytes
        .split(|byte| *byte == b'\n')
        .filter(|line| !line.is_empty())
        .map(|line| line.strip_suffix(b"\r").unwrap_or(line))
}

fn parse_event(value: &Value) -> Option<Event> {
    const REQUIRED: [&str; 13] = [
        "schema_version",
        "timestamp",
        "run_id",
        "reason",
        "exit_code",
        "command_started",
        "pressure",
        "blocked_pressure",
        "timeout_seconds",
        "wait_ms",
        "slot_wait_ms",
        "memory_wait_ms",
        "run_ms",
    ];
    let object = value.as_object()?;
    if object.len() != REQUIRED.len() || REQUIRED.iter().any(|key| !object.contains_key(*key)) {
        return None;
    }
    if object.get("schema_version")?.as_i64()? != 1
        || !object.get("run_id")?.is_string()
        || !is_reason(object.get("reason")?.as_str()?)
        || !object.get("exit_code")?.is_i64()
        || !valid_timeout(object.get("timeout_seconds")?)
    {
        return None;
    }
    let timestamp = object.get("timestamp")?.as_str()?.to_owned();
    parse_timestamp(&timestamp, true)?;
    let command_started = nullable_bool(object.get("command_started")?)?;
    let pressure = nullable_pressure(object.get("pressure")?)?;
    let blocked_pressure = nullable_pressure(object.get("blocked_pressure")?)?;
    Some(Event {
        timestamp,
        reason: object.get("reason")?.as_str()?.to_owned(),
        exit_code: object.get("exit_code")?.as_i64()?,
        command_started,
        pressure,
        blocked_pressure,
        wait_ms: nullable_duration(object.get("wait_ms")?)?,
        slot_wait_ms: nullable_duration(object.get("slot_wait_ms")?)?,
        memory_wait_ms: nullable_duration(object.get("memory_wait_ms")?)?,
        run_ms: nullable_duration(object.get("run_ms")?)?,
    })
}

fn is_reason(reason: &str) -> bool {
    matches!(
        reason,
        "slot_timeout"
            | "memory_timeout"
            | "admission_timeout"
            | "command_exit"
            | "cancelled"
            | "spawn_error"
            | "runner_error"
            | "legacy_result"
    )
}

fn nullable_bool(value: &Value) -> Option<Option<bool>> {
    match value {
        Value::Null => Some(None),
        Value::Bool(value) => Some(Some(*value)),
        _ => None,
    }
}

fn nullable_pressure(value: &Value) -> Option<Option<String>> {
    match value {
        Value::Null => Some(None),
        Value::String(value)
            if matches!(
                value.as_str(),
                "normal" | "warning" | "critical" | "unknown"
            ) =>
        {
            Some(Some(value.clone()))
        }
        _ => None,
    }
}

fn nullable_duration(value: &Value) -> Option<Option<i64>> {
    match value {
        Value::Null => Some(None),
        Value::Number(number) => number.as_i64().filter(|value| *value >= 0).map(Some),
        _ => None,
    }
}

fn valid_timeout(value: &Value) -> bool {
    value
        .as_f64()
        .is_some_and(|value| value.is_finite() && value >= 0.0)
}

#[derive(Default)]
struct HistoryStatistics {
    total_runs: u64,
    started_runs: u64,
    reasons: BTreeMap<String, u64>,
    exit_codes: BTreeMap<String, u64>,
    pressures: BTreeMap<String, u64>,
    blocked_pressures: BTreeMap<String, u64>,
    waits: Vec<i64>,
    slot_waits: Vec<i64>,
    memory_waits: Vec<i64>,
    runs: Vec<i64>,
    latest: Option<String>,
}

impl HistoryStatistics {
    fn record(&mut self, event: Event) {
        self.total_runs += 1;
        increment(&mut self.reasons, &event.reason);
        increment(&mut self.exit_codes, &event.exit_code.to_string());
        if let Some(pressure) = event.pressure {
            increment(&mut self.pressures, &pressure);
        }
        if let Some(pressure) = event.blocked_pressure {
            increment(&mut self.blocked_pressures, &pressure);
        }
        if event.command_started == Some(true) {
            self.started_runs += 1;
        }
        if let Some(value) = event.wait_ms {
            self.waits.push(value);
        }
        if let Some(value) = event.slot_wait_ms {
            self.slot_waits.push(value);
        }
        if let Some(value) = event.memory_wait_ms {
            self.memory_waits.push(value);
        }
        if let Some(value) = event.run_ms {
            self.runs.push(value);
        }
        if self
            .latest
            .as_ref()
            .is_none_or(|current| event.timestamp > *current)
        {
            self.latest = Some(event.timestamp);
        }
    }

    fn into_value(self, days: u64, cutoff: Date, corrupt_lines: u64) -> Value {
        let blocked_runs = ["slot_timeout", "memory_timeout", "admission_timeout"]
            .into_iter()
            .map(|reason| self.reasons.get(reason).copied().unwrap_or(0))
            .sum::<u64>();
        json!({
            "days": days,
            "cutoff_day": cutoff.text(),
            "total_runs": self.total_runs,
            "started_runs": self.started_runs,
            "blocked_runs": blocked_runs,
            "reasons": self.reasons,
            "exit_codes": self.exit_codes,
            "pressures": self.pressures,
            "blocked_pressures": self.blocked_pressures,
            "wait_ms": duration_summary(self.waits),
            "slot_wait_ms": duration_summary(self.slot_waits),
            "memory_wait_ms": duration_summary(self.memory_waits),
            "run_ms": duration_summary(self.runs),
            "latest_timestamp": self.latest,
            "corrupt_lines": corrupt_lines,
        })
    }
}

fn increment(counts: &mut BTreeMap<String, u64>, key: &str) {
    *counts.entry(key.to_owned()).or_default() += 1;
}

fn duration_summary(mut values: Vec<i64>) -> Value {
    values.sort_unstable();
    if values.is_empty() {
        return json!({"count": 0, "min_ms": null, "p50_ms": null, "p90_ms": null, "max_ms": null});
    }
    let p50_index = values.len() / 2;
    // Python v1 accidentally selected a lower p90 for two samples.  The Rust
    // port preserves its nearest-rank shape while enforcing p90 >= p50.
    let p90_index = max(p50_index, (values.len() - 1) * 9 / 10);
    json!({
        "count": values.len(),
        "min_ms": values[0],
        "p50_ms": values[p50_index],
        "p90_ms": values[p90_index],
        "max_ms": values[values.len() - 1],
    })
}

fn string_field<'a>(object: Option<&'a Map<String, Value>>, key: &str) -> Option<&'a str> {
    object?.get(key)?.as_str()
}

fn integer_field(object: Option<&Map<String, Value>>, key: &str) -> Option<i64> {
    object?.get(key)?.as_i64()
}

fn nullable_integer(value: Option<&Value>) -> String {
    value
        .and_then(Value::as_i64)
        .map_or_else(|| "none".to_owned(), |value| value.to_string())
}

fn count_text(object: Option<&Map<String, Value>>, key: &str) -> String {
    let Some(counts) = object
        .and_then(|value| value.get(key))
        .and_then(Value::as_object)
    else {
        return "none".to_owned();
    };
    let mut entries = counts
        .iter()
        .filter_map(|(name, count)| count.as_i64().map(|count| (name, count)))
        .collect::<Vec<_>>();
    entries.sort_by(|left, right| left.0.cmp(right.0));
    if entries.is_empty() {
        "none".to_owned()
    } else {
        entries
            .into_iter()
            .map(|(name, count)| format!("{name}={count}"))
            .collect::<Vec<_>>()
            .join(", ")
    }
}

fn event_day(timestamp: &str) -> Option<Date> {
    parse_timestamp(timestamp, true).map(|(day, _)| day)
}

/// Parse the ISO-8601 shape written by v1.  Legacy input additionally accepts
/// a numeric UTC offset so migration can group it by its true UTC day.
fn parse_timestamp(timestamp: &str, require_utc: bool) -> Option<(Date, i32)> {
    let bytes = timestamp.as_bytes();
    if bytes.len() < 20
        || !bytes.is_ascii()
        || !matches!(bytes.get(10), Some(b'T' | b' '))
        || bytes.get(4) != Some(&b'-')
        || bytes.get(7) != Some(&b'-')
        || bytes.get(13) != Some(&b':')
        || bytes.get(16) != Some(&b':')
    {
        return None;
    }
    let date = parse_day(&timestamp[..10])?;
    let hour = decimal(&bytes[11..13])?;
    let minute = decimal(&bytes[14..16])?;
    let second = decimal(&bytes[17..19])?;
    if hour > 23 || minute > 59 || second > 59 {
        return None;
    }
    let mut position = 19;
    if bytes.get(position) == Some(&b'.') {
        position += 1;
        let fraction_start = position;
        while bytes.get(position).is_some_and(u8::is_ascii_digit) {
            position += 1;
        }
        if position == fraction_start {
            return None;
        }
    }
    let offset = match bytes.get(position) {
        Some(b'Z') if position + 1 == bytes.len() => 0,
        Some(b'+' | b'-')
            if position + 6 == bytes.len() && bytes.get(position + 3) == Some(&b':') =>
        {
            let hours = decimal(&bytes[position + 1..position + 3])?;
            let minutes = decimal(&bytes[position + 4..position + 6])?;
            if hours > 23 || minutes > 59 {
                return None;
            }
            let seconds = (hours * 3600 + minutes * 60) as i32;
            if bytes[position] == b'-' {
                -seconds
            } else {
                seconds
            }
        }
        _ => return None,
    };
    if require_utc && offset != 0 {
        return None;
    }
    let local_seconds = (hour * 3600 + minute * 60 + second) as i32;
    let utc_seconds = local_seconds - offset;
    let utc_day = if utc_seconds < 0 {
        date.previous_day()
    } else if utc_seconds >= 86_400 {
        date.next_day()
    } else {
        date
    };
    Some((utc_day, offset))
}

fn parse_day(text: &str) -> Option<Date> {
    let bytes = text.as_bytes();
    if bytes.len() != 10 || bytes.get(4) != Some(&b'-') || bytes.get(7) != Some(&b'-') {
        return None;
    }
    let year = decimal(&bytes[..4])? as i32;
    let month = decimal(&bytes[5..7])? as u8;
    let day = decimal(&bytes[8..])? as u8;
    if year == 0 || month == 0 || month > 12 || day == 0 || day > days_in_month(year, month) {
        return None;
    }
    Some(Date { year, month, day })
}

fn decimal(bytes: &[u8]) -> Option<u32> {
    bytes.iter().try_fold(0_u32, |value, byte| {
        if byte.is_ascii_digit() {
            Some(value * 10 + u32::from(*byte - b'0'))
        } else {
            None
        }
    })
}

fn is_leap_year(year: i32) -> bool {
    year % 4 == 0 && (year % 100 != 0 || year % 400 == 0)
}

fn days_in_year(year: i32) -> u16 {
    if is_leap_year(year) { 366 } else { 365 }
}

fn days_in_month(year: i32, month: u8) -> u8 {
    match month {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 if is_leap_year(year) => 29,
        2 => 28,
        _ => 0,
    }
}

#[cfg(test)]
mod tests {
    use std::fs;

    use serde_json::json;
    use tempfile::tempdir;

    use super::{append, format_text, summary};

    fn now_day() -> String {
        crate::clock::utc_stamp()[..10].to_owned()
    }

    fn event(day: &str, run_id: &str, wait_ms: Option<i64>) -> serde_json::Value {
        json!({
            "schema_version": 1,
            "timestamp": format!("{day}T12:00:00.000Z"),
            "run_id": run_id,
            "reason": "command_exit",
            "exit_code": 0,
            "command_started": true,
            "pressure": "normal",
            "blocked_pressure": null,
            "timeout_seconds": 300.0,
            "wait_ms": wait_ms,
            "slot_wait_ms": null,
            "memory_wait_ms": null,
            "run_ms": 5,
        })
    }

    #[test]
    fn appends_private_segment_and_summarizes() {
        let temp = tempdir().expect("temporary history directory");
        let day = now_day();
        append(temp.path(), &event(&day, "first", Some(10))).expect("append first event");
        append(temp.path(), &event(&day, "second", Some(20))).expect("append second event");

        let report = summary(temp.path(), 1).expect("read summary");
        assert_eq!(report["total_runs"], 2);
        assert_eq!(report["wait_ms"]["p50_ms"], 20);
        assert_eq!(report["wait_ms"]["p90_ms"], 20);
        assert!(format_text(&report).contains("Total runs: 2 | Started: 2 | Blocked: 0"));
        let segment = fs::read_dir(temp.path())
            .expect("directory entries")
            .find_map(Result::ok)
            .map(|entry| entry.path())
            .expect("history file");
        let mode = std::os::unix::fs::PermissionsExt::mode(
            &fs::metadata(segment).expect("metadata").permissions(),
        );
        assert_eq!(mode & 0o077, 0);
    }

    #[test]
    fn summary_does_not_create_a_lock_or_migrate_legacy_files() {
        let temp = tempdir().expect("temporary history directory");
        let day = now_day();
        fs::write(
            temp.path().join("history.v1.jsonl"),
            format!("{}\n", event(&day, "legacy", None)),
        )
        .expect("legacy history");

        let report = summary(temp.path(), 1).expect("read legacy history");
        assert_eq!(report["total_runs"], 1);
        assert!(temp.path().join("history.v1.jsonl").exists());
        assert!(!temp.path().join("history.v1.lock").exists());
    }
}
