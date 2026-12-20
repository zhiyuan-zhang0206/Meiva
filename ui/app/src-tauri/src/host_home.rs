//! The host home shared with `base/paths/host_home.py`.
//!
//! The desktop app and the web entrypoint resolve `MEIVA_NODE_HOME` (leading `~` expanded against
//! the user home, relative or `~user` refused) else `<user_home>/.meiva/host`, never
//! `MEIVA_HOME`. The shared fixture pins the precedence, tilde and refusal rules.

use std::env;
use std::path::{Path, PathBuf};

/// Home directory without pulling in a crate for it: `$HOME`.
fn dirs_home() -> Option<PathBuf> {
    let raw = env::var("HOME").ok();
    raw.filter(|value| !value.trim().is_empty())
        .map(PathBuf::from)
}

pub(crate) fn resolve_host_home(
    node_home: Option<&str>,
    user_home: Option<&Path>,
) -> Result<PathBuf, String> {
    let default_home = || {
        user_home
            .ok_or_else(|| "cannot resolve the host home: HOME is not set".to_string())
            .map(|home| home.join(".meiva").join("host"))
    };
    let Some(raw) = node_home.filter(|value| !value.trim().is_empty()) else {
        return default_home();
    };
    if raw == "~" || raw.starts_with("~/") {
        let user_home =
            user_home.ok_or_else(|| "cannot resolve the host home: HOME is not set".to_string())?;
        let rest = raw.strip_prefix('~').unwrap_or("");
        let rest = rest.trim_start_matches('/');
        return Ok(user_home.join(rest));
    }
    if raw.starts_with('~') {
        return Err(format!(
            "MEIVA_NODE_HOME names another user's home: {raw:?}; give an absolute path, or one starting with ~/ or ~"
        ));
    }
    let home = PathBuf::from(raw);
    if !home.is_absolute() {
        return Err(format!(
            "MEIVA_NODE_HOME must be an absolute path, got {raw:?}"
        ));
    }
    Ok(home)
}

pub(crate) fn host_home() -> Result<PathBuf, String> {
    let configured = env::var("MEIVA_NODE_HOME").ok();
    let user_home = dirs_home();
    resolve_host_home(configured.as_deref(), user_home.as_deref())
}

#[cfg(test)]
mod tests {
    use std::path::PathBuf;

    use super::resolve_host_home;

    #[test]
    fn the_host_home_matches_the_shared_cases() {
        let raw =
            include_str!("../../../../meiva_meta_harness/host/tests/fixtures/host_home_cases.json");
        let document: serde_json::Value =
            serde_json::from_str(raw).expect("parse host_home_cases.json");
        let cases = document["cases"].as_array().expect("cases array");
        for case in cases {
            let name = case["name"].as_str().expect("case name");
            let user_home = PathBuf::from(case["user_home"].as_str().expect("user_home"));
            let environ = case["environ"].as_object().expect("environ object");
            let node_home = environ
                .get("MEIVA_NODE_HOME")
                .and_then(serde_json::Value::as_str);
            let result = resolve_host_home(node_home, Some(&user_home));
            if case.get("error").and_then(serde_json::Value::as_bool) == Some(true) {
                assert!(result.is_err(), "{name}: expected an error, got {result:?}");
            } else {
                let expected = PathBuf::from(case["expected"].as_str().expect("expected path"));
                assert_eq!(result, Ok(expected), "{name}");
            }
        }
        assert!(resolve_host_home(None, None).is_err());
        assert!(resolve_host_home(Some("~/hosts/alpha"), None).is_err());
    }
}
