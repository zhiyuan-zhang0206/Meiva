//! Host layout paths, atomic file/symlink writes, advisory file locks, disk checks, and UTC time.

use std::fs::{self, File, OpenOptions};
use std::io::{self, Write};
use std::os::unix::fs::{symlink, OpenOptionsExt};
use std::os::unix::io::AsRawFd;
use std::path::{Component, Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

static TEMP_COUNTER: AtomicU64 = AtomicU64::new(0);

/// Directory and file layout under a host's `MEIVA_NODE_HOME`.
#[derive(Debug, Clone)]
pub struct HostLayout {
    pub host_home: PathBuf,
}

impl HostLayout {
    pub fn new(host_home: PathBuf) -> Self {
        Self { host_home }
    }

    pub fn bin_dir(&self) -> PathBuf {
        self.host_home.join("bin")
    }

    pub fn releases_dir(&self) -> PathBuf {
        self.host_home.join("releases")
    }

    pub fn current_link(&self) -> PathBuf {
        self.host_home.join("current")
    }

    pub fn previous_link(&self) -> PathBuf {
        self.host_home.join("previous")
    }

    pub fn config_path(&self) -> PathBuf {
        self.host_home.join("host.json")
    }

    pub fn state_dir(&self) -> PathBuf {
        self.host_home.join("state")
    }

    pub fn logs_dir(&self) -> PathBuf {
        self.host_home.join("logs")
    }

    pub fn deploy_runs_dir(&self) -> PathBuf {
        self.state_dir().join("deploy-runs")
    }

    pub fn deploy_staging_dir(&self) -> PathBuf {
        self.state_dir().join("deploy-staging")
    }

    pub fn activation_lock(&self) -> PathBuf {
        self.deploy_runs_dir().join("activation.lock")
    }

    pub fn last_stop_path(&self) -> PathBuf {
        self.deploy_runs_dir().join("last-stop.json")
    }

    pub fn last_start_path(&self) -> PathBuf {
        self.deploy_runs_dir().join("last-start.json")
    }
}

fn next_unique_suffix() -> String {
    let seq = TEMP_COUNTER.fetch_add(1, Ordering::Relaxed);
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0, |d| d.subsec_nanos());
    format!("{}.{}.{}", std::process::id(), nanos, seq)
}

/// Normalize a path lexically without requiring it to exist on disk.
pub fn normalize_lexical(path: &Path) -> PathBuf {
    let mut out = PathBuf::new();
    let mut has_root = false;
    for component in path.components() {
        match component {
            Component::CurDir => {}
            Component::RootDir => {
                has_root = true;
                out.push(component.as_os_str());
            }
            Component::ParentDir => {
                if has_root {
                    if out != Path::new("/") {
                        let _ = out.pop();
                    }
                } else if !out.as_os_str().is_empty()
                    && out.components().next_back() != Some(Component::ParentDir)
                {
                    let _ = out.pop();
                } else {
                    out.push("..");
                }
            }
            other => out.push(other.as_os_str()),
        }
    }
    out
}

/// Canonicalize `path` if possible, falling back to resolving its longest existing ancestor.
pub fn resolve_path(path: &Path) -> PathBuf {
    if let Ok(canon) = fs::canonicalize(path) {
        return canon;
    }
    let mut tail: Vec<PathBuf> = Vec::new();
    let mut cursor = path;
    while let Some(parent) = cursor.parent() {
        if let Some(name) = cursor.file_name() {
            tail.push(PathBuf::from(name));
        }
        if let Ok(canon_parent) = fs::canonicalize(parent) {
            let mut joined = canon_parent;
            for segment in tail.into_iter().rev() {
                joined.push(segment);
            }
            return normalize_lexical(&joined);
        }
        cursor = parent;
    }
    normalize_lexical(path)
}

/// Resolve a symlink target, returning `None` when the link does not exist.
pub fn read_symlink_target(link: &Path) -> Option<PathBuf> {
    let meta = fs::symlink_metadata(link);
    if meta.is_err() && !link.exists() {
        return None;
    }
    match fs::read_link(link) {
        Ok(raw) if raw.is_absolute() => Some(resolve_path(&raw)),
        Ok(raw) => {
            let parent = link.parent().unwrap_or_else(|| Path::new("."));
            Some(resolve_path(&parent.join(raw)))
        }
        Err(_) => Some(resolve_path(link)),
    }
}

/// Atomically create or replace symlink `link` so readers never observe a missing link.
pub fn atomic_symlink(link: &Path, target: &Path) -> io::Result<()> {
    let parent = link
        .parent()
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "symlink has no parent"))?;
    let name = link
        .file_name()
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "symlink has no file name"))?;
    fs::create_dir_all(parent)?;
    let scratch = parent.join(format!(
        ".{}.{}",
        name.to_string_lossy(),
        next_unique_suffix()
    ));
    fs::create_dir(&scratch)?;
    let tmp_link = scratch.join(name);
    let result = (|| -> io::Result<()> {
        symlink(target, &tmp_link)?;
        fs::rename(&tmp_link, link)?;
        Ok(())
    })();
    let _ = fs::remove_dir_all(&scratch);
    result
}

/// Atomically write bytes to `path` via a sibling temp file, `fsync`, and `rename`.
pub fn write_bytes_atomic(path: &Path, data: &[u8], mode: u32) -> io::Result<()> {
    let parent = path
        .parent()
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "path has no parent"))?;
    let name = path
        .file_name()
        .ok_or_else(|| io::Error::new(io::ErrorKind::InvalidInput, "path has no file name"))?;
    fs::create_dir_all(parent)?;
    let tmp = parent.join(format!(
        ".{}.tmp.{}",
        name.to_string_lossy(),
        next_unique_suffix()
    ));
    let write_res = (|| -> io::Result<()> {
        let mut file = OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(mode)
            .open(&tmp)?;
        file.write_all(data)?;
        file.sync_all()?;
        drop(file);
        fs::rename(&tmp, path)?;
        Ok(())
    })();
    if write_res.is_err() {
        let _ = fs::remove_file(&tmp);
    }
    write_res
}

pub fn write_text_atomic(path: &Path, text: &str, mode: u32) -> io::Result<()> {
    write_bytes_atomic(path, text.as_bytes(), mode)
}

/// Create a unique temp file inside `dir` with mode `0600` for streaming uploads.
pub fn create_unique_temp_file(
    dir: &Path,
    prefix: &str,
    suffix: &str,
) -> io::Result<(PathBuf, File)> {
    fs::create_dir_all(dir)?;
    for _ in 0..32 {
        let candidate = dir.join(format!("{prefix}{}{suffix}", next_unique_suffix()));
        match OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(0o600)
            .open(&candidate)
        {
            Ok(file) => return Ok((candidate, file)),
            Err(err) if err.kind() == io::ErrorKind::AlreadyExists => continue,
            Err(err) => return Err(err),
        }
    }
    Err(io::Error::new(
        io::ErrorKind::AlreadyExists,
        "could not allocate unique temp file",
    ))
}

/// Exclusive POSIX advisory file lock released automatically on drop.
pub struct FileLock {
    file: File,
}

impl FileLock {
    pub fn acquire_exclusive(path: &Path) -> io::Result<Self> {
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent)?;
        }
        let file = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .mode(0o600)
            .open(path)?;
        let rc = unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX) };
        if rc != 0 {
            return Err(io::Error::last_os_error());
        }
        Ok(Self { file })
    }
}

impl Drop for FileLock {
    fn drop(&mut self) {
        let _ = unsafe { libc::flock(self.file.as_raw_fd(), libc::LOCK_UN) };
    }
}

/// Query free bytes on the filesystem backing `path` (walking up to the nearest existing parent).
pub fn disk_free_bytes(path: &Path) -> io::Result<u64> {
    let mut probe = path;
    while !probe.exists() {
        match probe.parent() {
            Some(parent) if parent != probe => probe = parent,
            _ => break,
        }
    }
    let c_path = std::ffi::CString::new(probe.as_os_str().as_encoded_bytes())
        .map_err(|_| io::Error::new(io::ErrorKind::InvalidInput, "path contains NUL byte"))?;
    let mut stat: libc::statvfs = unsafe { std::mem::zeroed() };
    let rc = unsafe { libc::statvfs(c_path.as_ptr(), &mut stat) };
    if rc != 0 {
        return Err(io::Error::last_os_error());
    }
    #[allow(clippy::unnecessary_cast)]
    let free = (stat.f_bavail as u64).saturating_mul(stat.f_frsize as u64);
    Ok(free)
}

/// Return non-negative elapsed seconds rounded to millisecond precision.
pub fn elapsed_seconds(start_s: f64, end_s: f64) -> f64 {
    round_ms((end_s - start_s).max(0.0))
}

pub fn round_ms(value: f64) -> f64 {
    (value * 1000.0).round() / 1000.0
}

// Howard Hinnant's civil calendar conversions (days relative to 1970-01-01).
fn civil_from_days(days: i64) -> (i64, u32, u32) {
    let z = days + 719_468;
    let era = z.div_euclid(146_097);
    let doe = z.rem_euclid(146_097) as u64;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let y = yoe as i64 + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let m = if mp < 10 { mp + 3 } else { mp - 9 } as u32;
    let year = y + i64::from(m <= 2);
    (year, m, d)
}

fn days_from_civil(year: i64, month: u32, day: u32) -> i64 {
    let y = year - i64::from(month <= 2);
    let era = y.div_euclid(400);
    let yoe = y.rem_euclid(400) as u64;
    let m = month as u64;
    let d = day as u64;
    let doy = (153 * (if m > 2 { m - 3 } else { m + 9 }) + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146_097 + doe as i64 - 719_468
}

fn is_leap_year(year: i64) -> bool {
    (year % 4 == 0 && year % 100 != 0) || year % 400 == 0
}

fn max_day_of_month(year: i64, month: u32) -> u32 {
    match month {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 if is_leap_year(year) => 29,
        2 => 28,
        _ => 0,
    }
}

/// Format a `SystemTime` as UTC ISO-8601 with trailing `Z` (microsecond precision when non-zero).
pub fn format_utc_iso(time: SystemTime) -> String {
    let (secs, nanos) = match time.duration_since(UNIX_EPOCH) {
        Ok(d) => (d.as_secs() as i64, d.subsec_nanos()),
        Err(err) => {
            let d = err.duration();
            if d.subsec_nanos() == 0 {
                (-(d.as_secs() as i64), 0)
            } else {
                (-(d.as_secs() as i64) - 1, 1_000_000_000 - d.subsec_nanos())
            }
        }
    };
    let days = secs.div_euclid(86_400);
    let secs_of_day = secs.rem_euclid(86_400);
    let hour = secs_of_day / 3600;
    let minute = (secs_of_day % 3600) / 60;
    let second = secs_of_day % 60;
    let (year, month, day) = civil_from_days(days);
    let micros = nanos / 1000;
    if micros == 0 {
        format!("{year:04}-{month:02}-{day:02}T{hour:02}:{minute:02}:{second:02}Z")
    } else {
        format!("{year:04}-{month:02}-{day:02}T{hour:02}:{minute:02}:{second:02}.{micros:06}Z")
    }
}

fn parse_digits(raw: &str) -> Option<u32> {
    if raw.is_empty() || !raw.bytes().all(|b| b.is_ascii_digit()) {
        return None;
    }
    raw.parse().ok()
}

/// Parse a timezone-aware ISO-8601 timestamp into UTC `SystemTime`.
pub fn parse_utc_iso(raw: &str) -> Option<SystemTime> {
    let trimmed = raw.trim();
    // Everything below slices by byte.
    if trimmed.len() < 20 || !trimmed.is_ascii() {
        return None;
    }
    let sep = trimmed.as_bytes().get(10).copied()?;
    if sep != b'T' && sep != b't' && sep != b' ' {
        return None;
    }
    if trimmed.as_bytes().get(4) != Some(&b'-')
        || trimmed.as_bytes().get(7) != Some(&b'-')
        || trimmed.as_bytes().get(13) != Some(&b':')
        || trimmed.as_bytes().get(16) != Some(&b':')
    {
        return None;
    }
    let year = parse_digits(&trimmed[0..4])? as i64;
    let month = parse_digits(&trimmed[5..7])?;
    let day = parse_digits(&trimmed[8..10])?;
    let hour = parse_digits(&trimmed[11..13])?;
    let minute = parse_digits(&trimmed[14..16])?;
    let second = parse_digits(&trimmed[17..19])?;
    if !(1..=12).contains(&month)
        || day < 1
        || day > max_day_of_month(year, month)
        || hour > 23
        || minute > 59
        || second > 59
    {
        return None;
    }
    let rest = &trimmed[19..];
    let (nanos, tz_part) = if let Some(after_dot) = rest.strip_prefix('.') {
        let frac_len = after_dot.bytes().take_while(|b| b.is_ascii_digit()).count();
        if frac_len == 0 {
            return None;
        }
        let frac = &after_dot[..frac_len];
        let mut nano_buf = String::with_capacity(9);
        for ch in frac.chars().take(9) {
            nano_buf.push(ch);
        }
        while nano_buf.len() < 9 {
            nano_buf.push('0');
        }
        (nano_buf.parse::<u32>().ok()?, &after_dot[frac_len..])
    } else {
        (0u32, rest)
    };
    let offset_secs: i64 = if tz_part == "Z" || tz_part == "z" {
        0
    } else if tz_part.len() == 6 && tz_part.as_bytes().get(3) == Some(&b':') {
        let sign = match tz_part.as_bytes()[0] {
            b'+' => 1_i64,
            b'-' => -1_i64,
            _ => return None,
        };
        let tz_h = parse_digits(&tz_part[1..3])? as i64;
        let tz_m = parse_digits(&tz_part[4..6])? as i64;
        if tz_h > 23 || tz_m > 59 {
            return None;
        }
        sign * (tz_h * 3600 + tz_m * 60)
    } else {
        return None;
    };
    let days = days_from_civil(year, month, day);
    let unix_secs =
        days * 86_400 + i64::from(hour) * 3600 + i64::from(minute) * 60 + i64::from(second)
            - offset_secs;
    if unix_secs >= 0 {
        Some(UNIX_EPOCH + Duration::new(unix_secs as u64, nanos))
    } else if nanos == 0 {
        UNIX_EPOCH.checked_sub(Duration::from_secs((-unix_secs) as u64))
    } else {
        UNIX_EPOCH.checked_sub(Duration::new(
            (-unix_secs - 1) as u64,
            1_000_000_000 - nanos,
        ))
    }
}

/// Parse an ISO-8601 timestamp and require zero UTC offset (matching `ReleaseRecord`).
pub fn parse_utc_iso_strict(raw: &str) -> Option<SystemTime> {
    let trimmed = raw.trim();
    if !(trimmed.ends_with('Z')
        || trimmed.ends_with('z')
        || trimmed.ends_with("+00:00")
        || trimmed.ends_with("-00:00"))
    {
        return None;
    }
    parse_utc_iso(trimmed)
}

/// Signed elapsed seconds between two UTC timestamps, or `None` if `end` precedes `start`.
pub fn wall_elapsed_seconds(start: SystemTime, end: SystemTime) -> Option<f64> {
    end.duration_since(start)
        .ok()
        .map(|d| round_ms(d.as_secs_f64()))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn utc_iso_round_trip_and_offsets() {
        let ts = parse_utc_iso("2026-12-25T08:00:00.123456+00:00").expect("valid iso");
        assert_eq!(format_utc_iso(ts), "2026-12-25T08:00:00.123456Z");
        let offset = parse_utc_iso("2026-12-25T16:00:00+08:00").expect("valid offset");
        assert_eq!(format_utc_iso(offset), "2026-12-25T08:00:00Z");
        assert!(parse_utc_iso("2026-12-25T08:00:00").is_none());
        assert!(parse_utc_iso("2026-02-29T00:00:00Z").is_none());
        assert!(parse_utc_iso("2024-02-29T00:00:00Z").is_some());
        assert!(parse_utc_iso_strict("2026-12-25T08:00:00+08:00").is_none());
        assert!(parse_utc_iso_strict("2026-12-25T08:00:0\u{e9}Z").is_none());
        assert!(parse_utc_iso_strict("2026-12-25T08:00:00+00:00").is_some());
    }

    #[test]
    fn normalize_lexical_preserves_root_dir() {
        assert_eq!(
            normalize_lexical(Path::new("/../escape")),
            PathBuf::from("/escape")
        );
        assert_eq!(
            normalize_lexical(Path::new("/../../a/./b/../c")),
            PathBuf::from("/a/c")
        );
        assert_eq!(normalize_lexical(Path::new("../a")), PathBuf::from("../a"));
    }
}
