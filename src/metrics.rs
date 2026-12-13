//! Native macOS status metrics.

use serde_json::{Value, json};
use std::time::Duration;

const SWAP_SAMPLE: Duration = Duration::from_millis(350);
const PARALLEL_LIMIT: u8 = 1;

/// A point-in-time VM sample for detailed memory-pressure diagnostics.
#[derive(Clone, Copy, Debug, Default, serde::Serialize)]
pub struct Sample {
    pub compressed_bytes: Option<u64>,
    pub swap_used_bytes: Option<u64>,
    pub pageouts: Option<u64>,
    pub swapouts: Option<u64>,
}

/// Collects VM counters without delaying the caller.
pub fn sample() -> Sample {
    let counters = vm_counters();
    Sample {
        compressed_bytes: counters.and_then(|value| compressed_bytes(value.compressor_pages)),
        swap_used_bytes: swap_used_bytes(),
        pageouts: counters.map(|value| value.pageouts),
        swapouts: counters.map(|value| value.swapouts),
    }
}

/// Returns the runner's admission label for the current macOS memory pressure.
pub fn pressure() -> &'static str {
    pressure_reading().1
}

/// Builds the stable `resource status --json` payload.
///
/// `active` is already the public four-key active-job object. It is deliberately
/// not enriched with the private `run_id` field here.
pub fn status(active: Option<Value>, fast: bool) -> Value {
    let timestamp = crate::clock::local_stamp();
    let (pressure_level, pressure_label) = pressure_reading();
    let memory_allows_start = pressure_label == "normal";
    let active_present = active.is_some();
    let reason = if active_present {
        "heavy_slot_occupied"
    } else if memory_allows_start {
        "memory_pressure_normal"
    } else {
        match pressure_label {
            "warning" => "memory_pressure_warning",
            "critical" => "memory_pressure_critical",
            _ => "memory_pressure_unknown",
        }
    };
    let swap_activity = if fast { None } else { sample_swap_activity() };
    let (logical_cores, load_average) = cpu_snapshot();

    json!({
        "timestamp": timestamp,
        "admission": {
            "heavy_job_allowed": memory_allows_start && !active_present,
            "memory_allows_start": memory_allows_start,
            "reason": reason,
        },
        "memory": {
            "pressure_level": pressure_level,
            "pressure": pressure_label,
            "swap_used_bytes": swap_used_bytes(),
            "swap_activity": swap_activity,
        },
        "cpu": {
            "logical_cores": logical_cores,
            "load_average": {
                "1m": load_average[0],
                "5m": load_average[1],
                "15m": load_average[2],
            },
        },
        "runner": {
            "parallel_limit": PARALLEL_LIMIT,
            "active": active,
        },
    })
}

/// Renders the compact human-readable status form used by `resource status`.
pub fn format_text(snapshot: &Value) -> String {
    let memory = snapshot.get("memory").and_then(Value::as_object);
    let admission = snapshot.get("admission").and_then(Value::as_object);
    let cpu = snapshot.get("cpu").and_then(Value::as_object);
    let pressure = memory
        .and_then(|value| value.get("pressure"))
        .and_then(Value::as_str)
        .unwrap_or("unknown");
    let allowed = admission
        .and_then(|value| value.get("heavy_job_allowed"))
        .and_then(Value::as_bool)
        .unwrap_or(false);
    let load_1m = cpu
        .and_then(|value| value.get("load_average"))
        .and_then(Value::as_object)
        .and_then(|value| value.get("1m"))
        .and_then(Value::as_f64)
        .unwrap_or(0.0);
    let active = snapshot
        .get("runner")
        .and_then(Value::as_object)
        .and_then(|value| value.get("active"));
    let active_text = match active {
        Some(Value::Null) | None => "none".to_owned(),
        Some(value) => value.to_string(),
    };
    format!(
        "memory={pressure} heavy_job_allowed={allowed}\nload_1m={load_1m:.2} active={active_text}"
    )
}

fn pressure_reading() -> (Option<i32>, &'static str) {
    let level = sysctl_i32(b"kern.memorystatus_vm_pressure_level\0");
    let label = match level {
        Some(1) => "normal",
        Some(2) => "warning",
        Some(4) => "critical",
        _ => "unknown",
    };
    (level, label)
}

fn sysctl_i32(name: &[u8]) -> Option<i32> {
    let mut output = 0_i32;
    let mut output_size = std::mem::size_of::<i32>();
    // SAFETY: `name` is NUL terminated and the output pointer/length describe
    // a writable `i32`; no replacement value is supplied.
    let result = unsafe {
        libc::sysctlbyname(
            name.as_ptr().cast(),
            (&raw mut output).cast(),
            &mut output_size,
            std::ptr::null_mut(),
            0,
        )
    };
    (result == 0 && output_size == std::mem::size_of::<i32>()).then_some(output)
}

fn swap_used_bytes() -> Option<u64> {
    let mut usage: libc::xsw_usage = unsafe { std::mem::zeroed() };
    let mut usage_size = std::mem::size_of::<libc::xsw_usage>();
    // SAFETY: the NUL-terminated key and writable C-compatible struct match
    // macOS `vm.swapusage`'s `xsw_usage` payload.
    let result = unsafe {
        libc::sysctlbyname(
            c"vm.swapusage".as_ptr(),
            (&mut usage as *mut libc::xsw_usage).cast(),
            &mut usage_size,
            std::ptr::null_mut(),
            0,
        )
    };
    (result == 0 && usage_size == std::mem::size_of::<libc::xsw_usage>()).then_some(usage.xsu_used)
}

fn sample_swap_activity() -> Option<Value> {
    let first = vm_counters()?;
    let started = crate::clock::monotonic();
    std::thread::sleep(SWAP_SAMPLE);
    let second = vm_counters()?;
    let elapsed = (crate::clock::monotonic() - started).max(0.001);
    Some(json!({
        "pageouts_per_second": second.pageouts.saturating_sub(first.pageouts) as f64 / elapsed,
        "swapouts_per_second": second.swapouts.saturating_sub(first.swapouts) as f64 / elapsed,
    }))
}

#[derive(Clone, Copy)]
struct VmCounters {
    pageouts: u64,
    swapouts: u64,
    compressor_pages: u64,
}

unsafe extern "C" {
    fn mach_port_deallocate(
        task: libc::mach_port_t,
        name: libc::mach_port_t,
    ) -> libc::kern_return_t;
}

fn vm_counters() -> Option<VmCounters> {
    let mut stats: libc::vm_statistics64 = unsafe { std::mem::zeroed() };
    let mut count = libc::HOST_VM_INFO64_COUNT;
    #[allow(deprecated)]
    let host = unsafe { libc::mach_host_self() };
    // SAFETY: `stats` is a correctly sized output buffer; Mach writes the
    // number of integer_t elements specified by `count`.
    #[allow(deprecated)]
    let result = unsafe {
        libc::host_statistics64(
            host,
            libc::HOST_VM_INFO64,
            (&mut stats as *mut libc::vm_statistics64).cast(),
            &mut count,
        )
    };
    // SAFETY: `mach_host_self` returns a send right owned by this process.
    // Releasing it with the current task prevents a right leak per sample.
    #[allow(deprecated)]
    unsafe {
        let _ = mach_port_deallocate(libc::mach_task_self(), host);
    }
    if result != 0 {
        return None;
    }
    // `vm_statistics64` is packed by libc, so reads must not form unaligned
    // references even though current Darwin field offsets happen to align.
    let pageouts = unsafe { std::ptr::addr_of!(stats.pageouts).read_unaligned() };
    let swapouts = unsafe { std::ptr::addr_of!(stats.swapouts).read_unaligned() };
    let compressor_pages =
        unsafe { std::ptr::addr_of!(stats.compressor_page_count).read_unaligned() };
    Some(VmCounters {
        pageouts,
        swapouts,
        compressor_pages: u64::from(compressor_pages),
    })
}

fn compressed_bytes(compressor_pages: u64) -> Option<u64> {
    // SAFETY: `sysconf` has no pointer arguments.
    let page_size = unsafe { libc::sysconf(libc::_SC_PAGESIZE) };
    u64::try_from(page_size)
        .ok()
        .and_then(|page_size| pages_to_bytes(compressor_pages, page_size))
}

fn pages_to_bytes(pages: u64, page_size: u64) -> Option<u64> {
    (page_size > 0)
        .then_some(())
        .and_then(|()| pages.checked_mul(page_size))
}

fn cpu_snapshot() -> (Option<i64>, [f64; 3]) {
    let logical_cores = {
        // SAFETY: `sysconf` has no pointer arguments.
        let value = unsafe { libc::sysconf(libc::_SC_NPROCESSORS_ONLN) };
        (value >= 0).then_some(value)
    };

    let mut values = [0.0; 3];
    // SAFETY: `values` has capacity for the three requested doubles.
    let count = unsafe { libc::getloadavg(values.as_mut_ptr(), values.len() as libc::c_int) };
    if count < 0 {
        values = [0.0; 3];
    }
    (logical_cores, values)
}

#[cfg(test)]
mod tests {
    use super::{format_text, pages_to_bytes, status};
    use serde_json::json;

    #[test]
    fn fast_status_preserves_schema_and_skips_swap_activity() {
        let snapshot = status(None, true);
        let root = snapshot.as_object().expect("status must be an object");
        assert_eq!(root.len(), 5);
        assert!(root.contains_key("timestamp"));
        assert!(root.contains_key("admission"));
        assert!(root.contains_key("memory"));
        assert!(root.contains_key("cpu"));
        assert!(root.contains_key("runner"));
        assert_eq!(snapshot["memory"]["swap_activity"], serde_json::Value::Null);
    }

    #[test]
    fn active_job_blocks_admission_and_is_public_payload() {
        let active = json!({
            "pid": 12,
            "executable": "cargo",
            "state": "running",
            "started_at": "2026-12-13T10:00:00+0900",
        });
        let snapshot = status(Some(active.clone()), true);
        assert_eq!(snapshot["admission"]["heavy_job_allowed"], false);
        assert_eq!(snapshot["admission"]["reason"], "heavy_slot_occupied");
        assert_eq!(snapshot["runner"]["active"], active);
    }

    #[test]
    fn text_formatter_matches_compact_status_contract() {
        let snapshot = json!({
            "memory": {"pressure": "normal"},
            "admission": {"heavy_job_allowed": true},
            "cpu": {"load_average": {"1m": 1.25}},
            "runner": {"active": null},
        });
        assert_eq!(
            format_text(&snapshot),
            "memory=normal heavy_job_allowed=true\nload_1m=1.25 active=none"
        );
    }

    #[test]
    fn pages_to_bytes_requires_a_positive_page_size_and_avoids_overflow() {
        assert_eq!(pages_to_bytes(3, 16_384), Some(49_152));
        assert_eq!(pages_to_bytes(3, 0), None);
        assert_eq!(pages_to_bytes(u64::MAX, 2), None);
    }
}
