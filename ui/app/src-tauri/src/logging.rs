//! Native diagnostics: where the crate's `log` records go.
//!
//! On desktop they go to `meiva-app.log` in the platform's log directory, and in debug builds to
//! stderr too. On Android they go to stderr, which the Tauri runtime forwards to logcat.
//!
//! A log is read and shared by people, so no record may carry an access token, a session cookie, an
//! `Authorization` header, or text that could hold one, such as the address of an external link.
//! Dependencies stay at `Info`: below it, HTTP clients log the bytes of their requests.
//!
//! Logging never fails the app. A record that cannot be written is dropped, and the next one tries
//! the file again.

use std::fs::{self, File, OpenOptions};
use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::sync::{Mutex, PoisonError};

use log::{Level, LevelFilter, Log, Metadata, Record};
use tauri::plugin::{Builder as PluginBuilder, TauriPlugin};
use tauri::webview::cookie::time::OffsetDateTime;
use tauri::Runtime;

#[cfg_attr(target_os = "android", allow(dead_code))]
const FILE_NAME: &str = "meiva-app.log";

/// The size at which the file is set aside as `meiva-app.log.1`, replacing the one before, so the
/// two take at most twice this. The app writes a few lines of about 150 bytes per launch or failure:
/// 2 MiB holds over ten thousand of them, months of use, and still attaches to a bug report.
#[cfg_attr(target_os = "android", allow(dead_code))]
const MAX_FILE_BYTES: u64 = 2 * 1024 * 1024;

/// Install the logger. A plugin because it must run before the other plugins, which log while they
/// start, and after the paths are known. It adds no command.
pub fn plugin<R: Runtime>() -> TauriPlugin<R> {
    PluginBuilder::new("meivalog")
        .setup(|app, _api| {
            #[cfg(target_os = "android")]
            let file = {
                let _ = app;
                None
            };
            #[cfg(not(target_os = "android"))]
            let file = {
                use tauri::Manager;
                app.path()
                    .app_log_dir()
                    .ok()
                    .map(|dir| LogFile::new(dir.join(FILE_NAME), MAX_FILE_BYTES))
            };
            if log::set_boxed_logger(Box::new(Logger::new(file))).is_ok() {
                log::set_max_level(if cfg!(debug_assertions) {
                    LevelFilter::Debug
                } else {
                    LevelFilter::Info
                });
            }
            Ok(())
        })
        .build()
}

struct Logger {
    file: Option<Mutex<LogFile>>,
}

impl Logger {
    fn new(file: Option<LogFile>) -> Self {
        Self {
            file: file.map(Mutex::new),
        }
    }
}

impl Log for Logger {
    fn enabled(&self, metadata: &Metadata) -> bool {
        let own = metadata.target().starts_with(env!("CARGO_CRATE_NAME"));
        metadata.level() <= Level::Info
            || (cfg!(debug_assertions) && own && metadata.level() == Level::Debug)
    }

    fn log(&self, record: &Record) {
        if !self.enabled(record.metadata()) {
            return;
        }
        let line = format!(
            "{} {} {}: {}\n",
            timestamp(OffsetDateTime::now_utc()),
            record.level(),
            record.target(),
            record.args()
        );
        if cfg!(any(debug_assertions, target_os = "android")) {
            let _ = io::stderr().write_all(line.as_bytes());
        }
        if let Some(file) = &self.file {
            let mut file = file.lock().unwrap_or_else(PoisonError::into_inner);
            let _ = file.append(line.as_bytes());
        }
    }

    fn flush(&self) {}
}

fn timestamp(at: OffsetDateTime) -> String {
    format!(
        "{:04}-{:02}-{:02}T{:02}:{:02}:{:02}.{:03}Z",
        at.year(),
        u8::from(at.month()),
        at.day(),
        at.hour(),
        at.minute(),
        at.second(),
        at.millisecond()
    )
}

/// An append-only file that never grows past `max_bytes`, with one earlier file beside it.
struct LogFile {
    path: PathBuf,
    max_bytes: u64,
    /// The open file and its size. `None` before the first record and after a failure.
    open: Option<(File, u64)>,
}

impl LogFile {
    #[cfg_attr(target_os = "android", allow(dead_code))]
    fn new(path: PathBuf, max_bytes: u64) -> Self {
        Self {
            path,
            max_bytes,
            open: None,
        }
    }

    fn append(&mut self, line: &[u8]) -> io::Result<()> {
        let added = line.len() as u64;
        if added > self.max_bytes {
            return Err(io::Error::other("the record is larger than the log file"));
        }
        let (mut file, mut size) = match self.open.take() {
            Some(open) => open,
            None => open_for_append(&self.path)?,
        };
        if size + added > self.max_bytes {
            drop(file);
            fs::rename(&self.path, self.path.with_extension("log.1"))?;
            (file, size) = open_for_append(&self.path)?;
        }
        file.write_all(line)?;
        self.open = Some((file, size + added));
        Ok(())
    }
}

fn open_for_append(path: &Path) -> io::Result<(File, u64)> {
    if let Some(dir) = path.parent() {
        fs::create_dir_all(dir)?;
    }
    let file = OpenOptions::new().create(true).append(true).open(path)?;
    let size = file.metadata()?.len();
    Ok((file, size))
}

#[cfg(test)]
mod tests {
    use super::*;

    struct TempDir(PathBuf);

    impl TempDir {
        fn new(name: &str) -> Self {
            let dir =
                std::env::temp_dir().join(format!("meiva-app-log-{name}-{}", std::process::id()));
            let _ = fs::remove_dir_all(&dir);
            fs::create_dir_all(&dir).expect("create temp dir");
            Self(dir)
        }

        fn log_path(&self) -> PathBuf {
            self.0.join(FILE_NAME)
        }

        fn read(&self, name: &str) -> String {
            fs::read_to_string(self.0.join(name)).expect("read log")
        }
    }

    impl Drop for TempDir {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.0);
        }
    }

    fn write(logger: &Logger, level: Level, target: &str, message: &str) {
        logger.log(
            &Record::builder()
                .level(level)
                .target(target)
                .args(format_args!("{message}"))
                .build(),
        );
    }

    #[test]
    fn a_full_file_is_set_aside_once() {
        let dir = TempDir::new("rotate");
        let mut file = LogFile::new(dir.log_path(), 10);
        for line in ["one1\n", "two2\n", "six6\n"] {
            file.append(line.as_bytes()).expect("append");
        }
        assert_eq!(dir.read("meiva-app.log.1"), "one1\ntwo2\n");
        assert_eq!(dir.read(FILE_NAME), "six6\n");

        for _ in 0..50 {
            file.append(b"more\n").expect("append");
            let sizes: Vec<u64> = fs::read_dir(&dir.0)
                .expect("list logs")
                .map(|entry| entry.expect("entry").metadata().expect("metadata").len())
                .collect();
            assert_eq!(sizes.len(), 2);
            assert!(sizes.iter().all(|size| *size <= 10), "{sizes:?}");
        }
    }

    #[test]
    fn a_file_from_an_earlier_launch_counts_towards_the_limit() {
        let dir = TempDir::new("relaunch");
        fs::write(dir.log_path(), "earlier\n").expect("earlier log");
        let mut file = LogFile::new(dir.log_path(), 10);
        file.append(b"now\n").expect("append");
        assert_eq!(dir.read("meiva-app.log.1"), "earlier\n");
        assert_eq!(dir.read(FILE_NAME), "now\n");
    }

    #[test]
    fn a_file_that_cannot_be_set_aside_stops_growing() {
        let dir = TempDir::new("stuck");
        fs::create_dir_all(dir.0.join("meiva-app.log.1/occupied")).expect("block the rename");
        let mut file = LogFile::new(dir.log_path(), 10);
        file.append(b"123456789\n").expect("append");
        for _ in 0..3 {
            assert!(file.append(b"more\n").is_err());
        }
        assert_eq!(dir.read(FILE_NAME), "123456789\n");
    }

    #[test]
    fn a_record_larger_than_the_file_is_dropped() {
        let dir = TempDir::new("oversized");
        let mut file = LogFile::new(dir.log_path(), 10);
        assert!(file.append(b"12345678901").is_err());
        file.append(b"fits\n").expect("append");
        assert_eq!(dir.read(FILE_NAME), "fits\n");
    }

    #[test]
    fn an_unwritable_directory_is_survived_and_tried_again() {
        let dir = TempDir::new("unwritable");
        let blocked = dir.0.join("logs");
        fs::write(&blocked, "not a directory").expect("block the directory");
        let logger = Logger::new(Some(LogFile::new(blocked.join(FILE_NAME), 1024)));
        write(&logger, Level::Error, "meiva_app_lib", "lost");

        fs::remove_file(&blocked).expect("unblock the directory");
        write(&logger, Level::Error, "meiva_app_lib", "kept");
        let text = dir.read("logs/meiva-app.log");
        assert!(text.ends_with(" ERROR meiva_app_lib: kept\n"), "{text}");
        assert!(!text.contains("lost"), "{text}");
    }

    #[test]
    fn dependencies_are_never_logged_below_info() {
        let dir = TempDir::new("levels");
        let logger = Logger::new(Some(LogFile::new(dir.log_path(), 1024)));
        write(&logger, Level::Info, "tauri::app", "shown");
        for level in [Level::Debug, Level::Trace] {
            write(&logger, level, "reqwest::connect", "Authorization: Bearer");
        }
        write(&logger, Level::Trace, "meiva_app_lib::window", "trace");
        let text = dir.read(FILE_NAME);
        assert_eq!(text.lines().count(), 1, "{text}");
        assert!(text.ends_with(" INFO tauri::app: shown\n"), "{text}");
    }

    #[test]
    fn a_record_starts_with_its_time_in_utc() {
        let at = OffsetDateTime::from_unix_timestamp(1_000_000_000).expect("timestamp");
        assert_eq!(timestamp(at), "2001-09-09T01:46:40.000Z");
    }
}
