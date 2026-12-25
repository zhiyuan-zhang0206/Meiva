//! Safe `.tar.gz` extraction matching `meiva_meta_harness/host_deploy/fs_ops.py`.

use std::fs::{self, File};
use std::path::{Component, Path, PathBuf};

use flate2::read::GzDecoder;
use tar::{Archive, EntryType};

use crate::fs_ops::{normalize_lexical, resolve_path};
use crate::wire::RELEASE_RECORD;

fn validate_member_path(raw: &str, resolved_root: &Path) -> Result<PathBuf, String> {
    if raw.is_empty() || raw.starts_with('/') || raw.contains('\\') || raw.contains('\0') {
        return Err(format!("Unsafe tar member path: {raw:?}"));
    }
    let path = Path::new(raw);
    for comp in path.components() {
        if matches!(
            comp,
            Component::ParentDir | Component::RootDir | Component::Prefix(_)
        ) {
            return Err(format!("Tar member escapes destination: {raw:?}"));
        }
    }
    let normalized = normalize_lexical(&resolved_root.join(path));
    if !normalized.starts_with(resolved_root) {
        return Err(format!("Tar member resolves outside root: {raw:?}"));
    }
    Ok(normalized)
}

fn validate_link_target(
    member_name: &str,
    entry_type: EntryType,
    link_raw: &str,
    target_path: &Path,
    resolved_root: &Path,
) -> Result<(), String> {
    if link_raw.is_empty() || link_raw.starts_with('/') || link_raw.contains('\0') {
        return Err(format!(
            "Unsafe tar link target in {member_name:?}: {link_raw:?}"
        ));
    }
    let base = if entry_type == EntryType::Link {
        resolved_root
    } else {
        target_path.parent().unwrap_or(resolved_root)
    };
    let resolved_link = normalize_lexical(&base.join(link_raw));
    if !resolved_link.starts_with(resolved_root) {
        return Err(format!(
            "Tar link escapes destination in {member_name:?}: {link_raw:?}"
        ));
    }
    Ok(())
}

/// Safely validate and extract a `.tar.gz` archive into `dest_dir`.
pub fn safe_extract_tar_gz(tar_path: &Path, dest_dir: &Path) -> Result<(), String> {
    fs::create_dir_all(dest_dir)
        .map_err(|err| format!("failed creating {}: {err}", dest_dir.display()))?;
    let resolved_root = resolve_path(dest_dir);

    // Pass 1: validate every member before writing anything to disk.
    {
        let file = File::open(tar_path)
            .map_err(|err| format!("failed opening archive {}: {err}", tar_path.display()))?;
        let decoder = GzDecoder::new(file);
        let mut archive = Archive::new(decoder);
        let entries = archive
            .entries()
            .map_err(|err| format!("invalid tar.gz archive: {err}"))?;
        for entry_res in entries {
            let entry = entry_res.map_err(|err| format!("corrupt tar entry: {err}"))?;
            let raw_name = entry.path_bytes();
            let name_str = std::str::from_utf8(raw_name.as_ref())
                .map_err(|_| "tar member path is not valid UTF-8".to_owned())?;
            let target = validate_member_path(name_str, &resolved_root)?;
            let etype = entry.header().entry_type();
            if matches!(etype, EntryType::Char | EntryType::Block | EntryType::Fifo) {
                return Err(format!(
                    "Unsupported special file in tar archive: {name_str:?}"
                ));
            }
            if matches!(etype, EntryType::Symlink | EntryType::Link) {
                let link_bytes = entry
                    .link_name_bytes()
                    .ok_or_else(|| format!("Missing link target for {name_str:?}"))?;
                let link_str = std::str::from_utf8(link_bytes.as_ref())
                    .map_err(|_| format!("Link target is not valid UTF-8 for {name_str:?}"))?;
                validate_link_target(name_str, etype, link_str, &target, &resolved_root)?;
            }
        }
    }

    // Pass 2: extract validated entries strictly inside `resolved_root`.
    let file = File::open(tar_path)
        .map_err(|err| format!("failed opening archive {}: {err}", tar_path.display()))?;
    let decoder = GzDecoder::new(file);
    let mut archive = Archive::new(decoder);
    archive.set_preserve_permissions(true);
    archive.set_preserve_ownerships(false);
    archive.set_unpack_xattrs(false);
    let entries = archive
        .entries()
        .map_err(|err| format!("invalid tar.gz archive: {err}"))?;
    for entry_res in entries {
        let mut entry = entry_res.map_err(|err| format!("corrupt tar entry: {err}"))?;
        let etype = entry.header().entry_type();
        if matches!(
            etype,
            EntryType::XGlobalHeader
                | EntryType::XHeader
                | EntryType::GNULongName
                | EntryType::GNULongLink
        ) {
            continue;
        }
        let unpacked = entry
            .unpack_in(&resolved_root)
            .map_err(|err| format!("failed extracting tar entry: {err}"))?;
        if !unpacked {
            return Err("tar entry refused during unpack_in".to_owned());
        }
    }
    Ok(())
}

fn is_source_root(path: &Path) -> bool {
    path.join(RELEASE_RECORD).is_file() || path.join("pyproject.toml").is_file()
}

/// Extract `archive_path` into `dest_dir` and locate the release source root.
pub fn extract_release_archive(archive_path: &Path, dest_dir: &Path) -> Result<PathBuf, String> {
    safe_extract_tar_gz(archive_path, dest_dir)?;
    if is_source_root(dest_dir) {
        return Ok(dest_dir.to_path_buf());
    }
    let mut children: Vec<PathBuf> = fs::read_dir(dest_dir)
        .map_err(|err| format!("failed reading {}: {err}", dest_dir.display()))?
        .filter_map(Result::ok)
        .map(|e| e.path())
        .filter(|p| p.is_dir())
        .collect();
    children.sort();
    if children.len() == 1 && is_source_root(&children[0]) {
        return Ok(children.remove(0));
    }
    Err("Release archive does not contain pyproject.toml or .meiva-release.json".to_owned())
}
