//! macOS clock adapters used by the runner and its persisted records.

fn realtime_parts() -> Option<(libc::time_t, u32)> {
    let mut value = libc::timespec {
        tv_sec: 0,
        tv_nsec: 0,
    };
    // SAFETY: `value` is valid writable storage for `clock_gettime`.
    let result = unsafe { libc::clock_gettime(libc::CLOCK_REALTIME, &mut value) };
    if result == 0 {
        Some((value.tv_sec, (value.tv_nsec / 1_000_000) as u32))
    } else {
        None
    }
}

fn fallback_realtime_parts() -> (libc::time_t, u32) {
    (0, 0)
}

/// Returns a UTC ISO-8601 timestamp with millisecond precision.
pub fn utc_stamp() -> String {
    let (seconds, millis) = realtime_parts().unwrap_or_else(fallback_realtime_parts);
    let mut broken_down: libc::tm = unsafe { std::mem::zeroed() };
    // SAFETY: the pointers point to initialized input and writable output storage.
    let converted = unsafe { libc::gmtime_r(&seconds, &mut broken_down) };
    if converted.is_null() {
        return "1970-01-01T00:00:00.000Z".to_owned();
    }
    format!(
        "{:04}-{:02}-{:02}T{:02}:{:02}:{:02}.{:03}Z",
        broken_down.tm_year + 1900,
        broken_down.tm_mon + 1,
        broken_down.tm_mday,
        broken_down.tm_hour,
        broken_down.tm_min,
        broken_down.tm_sec,
        millis
    )
}

/// Returns a local ISO-8601 timestamp using the same `%z` offset form as Python.
pub fn local_stamp() -> String {
    let (seconds, _) = realtime_parts().unwrap_or_else(fallback_realtime_parts);
    let mut broken_down: libc::tm = unsafe { std::mem::zeroed() };
    // SAFETY: the pointers point to initialized input and writable output storage.
    let converted = unsafe { libc::localtime_r(&seconds, &mut broken_down) };
    if converted.is_null() {
        return "1970-01-01T00:00:00+0000".to_owned();
    }

    let offset_seconds = broken_down.tm_gmtoff;
    let sign = if offset_seconds < 0 { '-' } else { '+' };
    let offset = offset_seconds.unsigned_abs();
    let offset_hours = offset / 3_600;
    let offset_minutes = (offset % 3_600) / 60;
    format!(
        "{:04}-{:02}-{:02}T{:02}:{:02}:{:02}{}{:02}{:02}",
        broken_down.tm_year + 1900,
        broken_down.tm_mon + 1,
        broken_down.tm_mday,
        broken_down.tm_hour,
        broken_down.tm_min,
        broken_down.tm_sec,
        sign,
        offset_hours,
        offset_minutes
    )
}

/// Same epoch as Python time.monotonic() on macOS, including legacy deadlines.
pub fn monotonic() -> f64 {
    let mut value = libc::timespec {
        tv_sec: 0,
        tv_nsec: 0,
    };
    // CLOCK_UPTIME_RAW is the nanosecond form of mach_absolute_time.
    let rc = unsafe { libc::clock_gettime(libc::CLOCK_UPTIME_RAW, &mut value) };
    assert_eq!(rc, 0, "monotonic clock unavailable");
    value.tv_sec as f64 + value.tv_nsec as f64 * 1e-9
}

#[cfg(test)]
mod tests {
    use super::{local_stamp, monotonic, utc_stamp};

    #[test]
    fn utc_stamp_has_milliseconds_and_zulu_suffix() {
        let stamp = utc_stamp();
        assert_eq!(stamp.len(), 24);
        assert_eq!(&stamp[10..11], "T");
        assert_eq!(&stamp[19..20], ".");
        assert!(stamp.ends_with('Z'));
        assert!(stamp.bytes().enumerate().all(|(index, byte)| {
            matches!(index, 4 | 7 | 10 | 13 | 16 | 19 | 23) || byte.is_ascii_digit()
        }));
    }

    #[test]
    fn local_stamp_uses_python_percent_z_shape() {
        let stamp = local_stamp();
        assert_eq!(stamp.len(), 24);
        assert!(matches!(&stamp[19..20], "+" | "-"));
        assert!(stamp.bytes().enumerate().all(|(index, byte)| {
            matches!(index, 4 | 7 | 10 | 13 | 16 | 19) || byte.is_ascii_digit()
        }));
    }

    #[test]
    fn monotonic_does_not_move_backwards() {
        let first = monotonic();
        let second = monotonic();
        assert!(second >= first);
    }
}
