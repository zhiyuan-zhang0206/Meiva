//! LaunchAgent plist discovery and bridge plist retargeting.

use std::fs;
use std::io::Cursor;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};

use plist::{Dictionary, Value};

use crate::fs_ops::resolve_path;
use crate::supervisor::ServiceRef;
use crate::wire::validate_release_id;

pub const NODE_ENTRY: &str = "node_entry.py";
pub const WEB_ENTRY: &str = "web_entry.py";
pub const BRIDGE_PLIST_PREFIX: &str = "meiva.bridge.";
const HELPER_EXECUTABLE: &str = "MeivaPermissionsHelper.app/Contents/MacOS/MeivaPermissionsHelper";

#[derive(Debug, Clone)]
pub struct InstalledService {
    pub kind: String,
    pub service: ServiceRef,
    pub path: PathBuf,
    pub web_port: Option<u16>,
}

#[derive(Debug, Clone, Default)]
pub struct InstalledServices {
    pub services: Vec<InstalledService>,
    pub unreadable: Vec<ServiceRef>,
}

impl InstalledServices {
    pub fn hosts(&self) -> impl Iterator<Item = &InstalledService> {
        self.services.iter().filter(|s| s.kind == "host")
    }
}

#[derive(Debug, Clone)]
pub struct BridgeUnit {
    pub label: String,
    pub plist_path: PathBuf,
    pub program_arguments: Vec<String>,
    pub mode: u32,
}

#[derive(Debug, Clone, Default)]
pub struct DiscoveredBridges {
    pub units: Vec<BridgeUnit>,
    pub unreadable: Vec<String>,
}

pub fn bridge_release_python(meiva_home: &Path, release_id: &str) -> Result<PathBuf, String> {
    let valid = validate_release_id(release_id)?;
    Ok(meiva_home
        .join("bridge")
        .join("releases")
        .join(valid)
        .join(".venv")
        .join("bin")
        .join("python"))
}

pub fn parse_plist_dict(raw: &[u8]) -> Result<Dictionary, String> {
    let value: Value =
        plist::from_bytes(raw).map_err(|_| "it is not a property list of a service".to_owned())?;
    value
        .into_dictionary()
        .ok_or_else(|| "property list root is not a dictionary".to_owned())
}

/// Compare two plist blobs by parsed value so XML formatting differences are ignored.
pub fn unit_plist_eq(a: &[u8], b: &[u8]) -> bool {
    match (plist::from_bytes::<Value>(a), plist::from_bytes::<Value>(b)) {
        (Ok(va), Ok(vb)) => va == vb,
        _ => false,
    }
}

fn program_arguments(dict: &Dictionary) -> Option<Vec<String>> {
    let arr = dict.get("ProgramArguments")?.as_array()?;
    let mut out = Vec::with_capacity(arr.len());
    for item in arr {
        out.push(item.as_string()?.to_owned());
    }
    Some(out)
}

pub fn launcher_prefix_length(args: &[impl AsRef<str>]) -> usize {
    if let [executable, mode, separator, ..] = args {
        if mode.as_ref() == "--run"
            && separator.as_ref() == "--"
            && executable
                .as_ref()
                .strip_suffix(HELPER_EXECUTABLE)
                .is_some_and(|prefix| prefix.is_empty() || prefix.ends_with('/'))
        {
            return 3;
        }
    }
    0
}

pub fn uses_permissions_launcher(raw: &[u8]) -> bool {
    parse_plist_dict(raw)
        .ok()
        .and_then(|dict| program_arguments(&dict))
        .is_some_and(|args| launcher_prefix_length(&args) != 0)
}

fn extract_web_port(args: &[String]) -> Option<u16> {
    let idx = args.iter().position(|a| a == "--port")?;
    args.get(idx + 1)?.parse::<u16>().ok()
}

/// Classify a plist as `host`, `web`, a sidecar name, or `None` if it belongs to another home.
pub fn service_kind(dict: &Dictionary, home: &Path) -> Option<String> {
    let args = program_arguments(dict)?;
    let args = &args[launcher_prefix_length(&args)..];
    if args.len() < 4 || args[2] != "--home" {
        return None;
    }
    let script = Path::new(&args[1]);
    let named = Path::new(&args[3]);
    let resolved_home = resolve_path(home);
    if resolve_path(script.parent()?) != resolved_home.join("bin")
        || resolve_path(named) != resolved_home
    {
        return None;
    }
    let script_name = script.file_name()?.to_str()?;
    if script_name == WEB_ENTRY {
        return Some("web".to_owned());
    }
    if script_name != NODE_ENTRY {
        return None;
    }
    if args.get(4).map(String::as_str) != Some("--module") {
        return Some("host".to_owned());
    }
    let label = dict.get("Label")?.as_string()?;
    let (_, sidecar) = label.rsplit_once(".sidecar.")?;
    if sidecar.is_empty() {
        None
    } else {
        Some(sidecar.to_owned())
    }
}

/// Discover all LaunchAgent plists belonging to `home` (host first, then web, then sorted labels).
pub fn find_installed(agents_dir: &Path, home: &Path, uid: u32) -> InstalledServices {
    let Ok(entries) = fs::read_dir(agents_dir) else {
        return InstalledServices::default();
    };
    let mut paths: Vec<PathBuf> = entries
        .filter_map(Result::ok)
        .map(|e| e.path())
        .filter(|p| p.extension().and_then(|s| s.to_str()) == Some("plist"))
        .collect();
    paths.sort();

    let mut found = Vec::new();
    let mut unreadable = Vec::new();
    for path in paths {
        let Some(stem) = path.file_stem().and_then(|s| s.to_str()) else {
            continue;
        };
        let service = ServiceRef {
            label: stem.to_owned(),
            uid,
        };
        let raw = match fs::read(&path) {
            Ok(bytes) => bytes,
            Err(_) => {
                unreadable.push(service);
                continue;
            }
        };
        let dict = match parse_plist_dict(&raw) {
            Ok(d) => d,
            Err(_) => {
                unreadable.push(service);
                continue;
            }
        };
        if let Some(kind) = service_kind(&dict, home) {
            if dict.get("Label").and_then(Value::as_string) == Some(stem) {
                let web_port = if kind == "web" {
                    program_arguments(&dict)
                        .and_then(|a| extract_web_port(&a[launcher_prefix_length(&a)..]))
                } else {
                    None
                };
                found.push(InstalledService {
                    kind,
                    service,
                    path,
                    web_port,
                });
            }
        }
    }
    found.sort_by_key(|one| {
        (
            one.kind != "host",
            one.kind != "web",
            one.service.label.clone(),
        )
    });
    InstalledServices {
        services: found,
        unreadable,
    }
}

/// Discover `meiva.bridge.*.plist` units in `agents_dir`.
pub fn discover_bridges(agents_dir: &Path) -> DiscoveredBridges {
    let Ok(entries) = fs::read_dir(agents_dir) else {
        return DiscoveredBridges::default();
    };
    let mut paths: Vec<PathBuf> = entries
        .filter_map(Result::ok)
        .map(|e| e.path())
        .filter(|p| {
            p.file_name()
                .and_then(|s| s.to_str())
                .is_some_and(|n| n.starts_with(BRIDGE_PLIST_PREFIX) && n.ends_with(".plist"))
        })
        .collect();
    paths.sort();

    let mut units = Vec::new();
    let mut unreadable = Vec::new();
    for path in paths {
        let stem = path
            .file_stem()
            .and_then(|s| s.to_str())
            .unwrap_or("")
            .to_owned();
        let parsed = (|| -> Result<BridgeUnit, String> {
            let raw = fs::read(&path).map_err(|err| err.to_string())?;
            let dict = parse_plist_dict(&raw)
                .map_err(|_| format!("Bridge plist is not a dictionary: {}", path.display()))?;
            let label = dict
                .get("Label")
                .and_then(Value::as_string)
                .ok_or_else(|| format!("Bridge plist Label missing: {}", path.display()))?;
            if label.is_empty() || label != stem {
                return Err(format!(
                    "Bridge plist Label {label:?} does not match {stem:?}"
                ));
            }
            let args = bridge_arguments(&dict, &path)?;
            let mode = fs::metadata(&path)
                .map_err(|err| err.to_string())?
                .permissions()
                .mode()
                & 0o7777;
            Ok(BridgeUnit {
                label: label.to_owned(),
                plist_path: path.clone(),
                program_arguments: args,
                mode,
            })
        })();
        match parsed {
            Ok(unit) => units.push(unit),
            Err(err) => unreadable.push(format!("{stem}: {err}")),
        }
    }
    DiscoveredBridges { units, unreadable }
}

fn bridge_arguments(dict: &Dictionary, path: &Path) -> Result<Vec<String>, String> {
    let args = program_arguments(dict).ok_or_else(|| {
        format!(
            "Bridge plist ProgramArguments must be a non-empty string list: {}",
            path.display()
        )
    })?;
    if args.len() <= launcher_prefix_length(&args) {
        return Err(format!(
            "Bridge plist ProgramArguments must contain an executable: {}",
            path.display()
        ));
    }
    Ok(args)
}

/// Return the plist with its bridge interpreter pointed at `python_bin`.
pub fn retarget_bridge_plist(unit: &BridgeUnit, python_bin: &Path) -> Result<Vec<u8>, String> {
    let raw = fs::read(&unit.plist_path).map_err(|err| err.to_string())?;
    let mut dict = parse_plist_dict(&raw)?;
    let mut args = bridge_arguments(&dict, &unit.plist_path)?;
    let interpreter = launcher_prefix_length(&args);
    args[interpreter] = python_bin.display().to_string();
    dict.insert(
        "ProgramArguments".to_owned(),
        Value::Array(args.into_iter().map(Value::String).collect()),
    );
    let mut buf = Cursor::new(Vec::new());
    plist::to_writer_xml(&mut buf, &Value::Dictionary(dict))
        .map_err(|err| format!("Failed serializing bridge plist: {err}"))?;
    Ok(buf.into_inner())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn permissions_launcher_prefix_requires_the_bundle_executable_and_both_tokens() {
        let executable = "/home/path with spaces/MeivaPermissionsHelper.app/Contents/MacOS/MeivaPermissionsHelper";
        assert_eq!(
            launcher_prefix_length(&[executable, "--run", "--", "/bin/python"]),
            3
        );
        assert_eq!(
            launcher_prefix_length(&[executable, "--run", "/bin/python"]),
            0
        );
        assert_eq!(launcher_prefix_length(&["/bin/python", "--run", "--"]), 0);
    }
}
