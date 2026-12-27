//! Safe `.tar.gz` extraction matching `meiva_meta_harness/host_deploy/fs_ops.py`.

use std::collections::HashSet;
use std::fs::{self, File};
use std::io::{self, Read};
use std::path::{Component, Path, PathBuf};

use flate2::read::GzDecoder;
use tar::{Archive, EntryType};

use crate::fs_ops::{normalize_lexical, resolve_path};
use crate::wire::{DEFAULT_MAX_ARCHIVE_BYTES, RELEASE_RECORD};

/// Maximum decompressed tar size accepted during release extraction (512 MiB).
pub const MAX_EXTRACTED_BYTES: u64 = DEFAULT_MAX_ARCHIVE_BYTES;
/// Maximum number of archive entries accepted in a single release tarball.
pub const MAX_ARCHIVE_ENTRIES: usize = 200_000;

struct LimitedReader<R> {
    inner: R,
    read_bytes: u64,
    limit: u64,
}

impl<R: Read> LimitedReader<R> {
    fn new(inner: R, limit: u64) -> Self {
        Self {
            inner,
            read_bytes: 0,
            limit,
        }
    }
}

impl<R: Read> Read for LimitedReader<R> {
    fn read(&mut self, buf: &mut [u8]) -> io::Result<usize> {
        let n = self.inner.read(buf)?;
        if n == 0 {
            return Ok(0);
        }
        self.read_bytes = self.read_bytes.saturating_add(n as u64);
        if self.read_bytes > self.limit {
            return Err(io::Error::new(
                io::ErrorKind::InvalidData,
                format!("decompressed release archive exceeds {} bytes", self.limit),
            ));
        }
        Ok(n)
    }
}

fn drain_limited<R: Read>(reader: &mut R) -> Result<(), String> {
    let mut sink = [0u8; 8192];
    loop {
        match reader.read(&mut sink) {
            Ok(0) => return Ok(()),
            Ok(_) => {}
            Err(err) => return Err(format!("invalid or oversized tar.gz stream: {err}")),
        }
    }
}

fn is_allowed_entry_type(etype: EntryType) -> bool {
    matches!(
        etype,
        EntryType::Regular | EntryType::Directory | EntryType::Symlink | EntryType::Link
    )
}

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

fn ancestors_inside_root(path: &Path, resolved_root: &Path) -> Vec<PathBuf> {
    let mut out = Vec::new();
    let mut cur = path.parent();
    while let Some(dir) = cur {
        if dir == resolved_root || !dir.starts_with(resolved_root) {
            break;
        }
        out.push(dir.to_path_buf());
        cur = dir.parent();
    }
    out
}

fn resolve_link_strict(
    member_name: &str,
    base: &Path,
    link_raw: &str,
    resolved_root: &Path,
    created_symlinks: &HashSet<PathBuf>,
) -> Result<PathBuf, String> {
    if link_raw.is_empty()
        || link_raw.starts_with('/')
        || link_raw.contains('\\')
        || link_raw.contains('\0')
    {
        return Err(format!(
            "Unsafe tar link target in {member_name:?}: {link_raw:?}"
        ));
    }
    let mut cur = base.to_path_buf();
    for comp in Path::new(link_raw).components() {
        match comp {
            Component::CurDir => {}
            Component::RootDir | Component::Prefix(_) => {
                return Err(format!(
                    "Unsafe tar link target in {member_name:?}: {link_raw:?}"
                ));
            }
            Component::ParentDir => {
                if cur == resolved_root || !cur.pop() || !cur.starts_with(resolved_root) {
                    return Err(format!(
                        "Tar link escapes destination in {member_name:?}: {link_raw:?}"
                    ));
                }
            }
            Component::Normal(seg) => {
                cur.push(seg);
                if created_symlinks.contains(&cur) {
                    return Err(format!(
                        "Tar link traverses symlink in {member_name:?}: {link_raw:?}"
                    ));
                }
            }
        }
    }
    if !cur.starts_with(resolved_root) {
        return Err(format!(
            "Tar link escapes destination in {member_name:?}: {link_raw:?}"
        ));
    }
    Ok(cur)
}

/// Safely validate and extract a `.tar.gz` archive into `dest_dir` with the default 512 MiB cap.
pub fn safe_extract_tar_gz(tar_path: &Path, dest_dir: &Path) -> Result<(), String> {
    safe_extract_tar_gz_with_limit(tar_path, dest_dir, MAX_EXTRACTED_BYTES)
}

/// Safely validate and extract a `.tar.gz` archive into `dest_dir` with an explicit byte cap.
pub fn safe_extract_tar_gz_with_limit(
    tar_path: &Path,
    dest_dir: &Path,
    max_extracted_bytes: u64,
) -> Result<(), String> {
    fs::create_dir_all(dest_dir)
        .map_err(|err| format!("failed creating {}: {err}", dest_dir.display()))?;
    let resolved_root = resolve_path(dest_dir);

    // Pass 1: validate every member and the entire gzip stream before writing anything to disk.
    {
        let file = File::open(tar_path)
            .map_err(|err| format!("failed opening archive {}: {err}", tar_path.display()))?;
        let decoder = LimitedReader::new(GzDecoder::new(file), max_extracted_bytes);
        let mut archive = Archive::new(decoder);
        let mut seen_paths: HashSet<PathBuf> = HashSet::new();
        let mut seen_parents: HashSet<PathBuf> = HashSet::new();
        let mut created_symlinks: HashSet<PathBuf> = HashSet::new();
        let mut created_regulars: HashSet<PathBuf> = HashSet::new();
        let mut declared_bytes: u64 = 0;
        let mut entry_count: usize = 0;

        {
            let entries = archive
                .entries()
                .map_err(|err| format!("invalid tar.gz archive: {err}"))?;
            for entry_res in entries {
                let entry = entry_res.map_err(|err| format!("corrupt tar entry: {err}"))?;
                entry_count += 1;
                if entry_count > MAX_ARCHIVE_ENTRIES {
                    return Err(format!(
                        "tar archive exceeds maximum entry count ({MAX_ARCHIVE_ENTRIES})"
                    ));
                }
                let etype = entry.header().entry_type();
                if etype == EntryType::XGlobalHeader {
                    // `git archive <commit-sha>` emits a PAX global extended header (`g`);
                    // Python's tarfile skips it automatically. Count its declared size against
                    // the byte cap and skip without path validation or extraction.
                    let size = entry.header().size().map_err(|err| {
                        format!("invalid tar entry size for XGlobalHeader: {err}")
                    })?;
                    declared_bytes = declared_bytes.saturating_add(size);
                    if declared_bytes > max_extracted_bytes {
                        return Err(format!(
                            "tar archive declared size exceeds {max_extracted_bytes} bytes"
                        ));
                    }
                    continue;
                }
                let raw_name = entry.path_bytes();
                let name_str = std::str::from_utf8(raw_name.as_ref())
                    .map_err(|_| "tar member path is not valid UTF-8".to_owned())?;
                let target = validate_member_path(name_str, &resolved_root)?;
                if !is_allowed_entry_type(etype) {
                    return Err(format!(
                        "Unsupported entry type in tar archive for {name_str:?}: {etype:?}"
                    ));
                }
                let size = entry
                    .header()
                    .size()
                    .map_err(|err| format!("invalid tar entry size for {name_str:?}: {err}"))?;
                declared_bytes = declared_bytes.saturating_add(size);
                if declared_bytes > max_extracted_bytes {
                    return Err(format!(
                        "tar archive declared size exceeds {max_extracted_bytes} bytes"
                    ));
                }
                if !seen_paths.insert(target.clone()) {
                    return Err(format!("Duplicate tar member path: {name_str:?}"));
                }
                let ancestors = ancestors_inside_root(&target, &resolved_root);
                for anc in &ancestors {
                    if created_symlinks.contains(anc) {
                        return Err(format!(
                            "Tar member traverses symlink directory: {name_str:?}"
                        ));
                    }
                    let _ = seen_parents.insert(anc.clone());
                }
                if target != resolved_root
                    && etype != EntryType::Directory
                    && seen_parents.contains(&target)
                {
                    return Err(format!(
                        "Tar member conflicts with earlier parent path: {name_str:?}"
                    ));
                }
                match etype {
                    EntryType::Symlink => {
                        let link_bytes = entry
                            .link_name_bytes()
                            .ok_or_else(|| format!("Missing link target for {name_str:?}"))?;
                        let link_str = std::str::from_utf8(link_bytes.as_ref()).map_err(|_| {
                            format!("Link target is not valid UTF-8 for {name_str:?}")
                        })?;
                        let base = target.parent().unwrap_or(&resolved_root);
                        let _ = resolve_link_strict(
                            name_str,
                            base,
                            link_str,
                            &resolved_root,
                            &created_symlinks,
                        )?;
                        let _ = created_symlinks.insert(target);
                    }
                    EntryType::Link => {
                        let link_bytes = entry
                            .link_name_bytes()
                            .ok_or_else(|| format!("Missing link target for {name_str:?}"))?;
                        let link_str = std::str::from_utf8(link_bytes.as_ref()).map_err(|_| {
                            format!("Link target is not valid UTF-8 for {name_str:?}")
                        })?;
                        let resolved_link = resolve_link_strict(
                            name_str,
                            &resolved_root,
                            link_str,
                            &resolved_root,
                            &created_symlinks,
                        )?;
                        if !created_regulars.contains(&resolved_link) {
                            return Err(format!(
                                "Hardlink target must reference an earlier regular file in {name_str:?}: {link_str:?}"
                            ));
                        }
                        let _ = created_regulars.insert(target);
                    }
                    EntryType::Regular => {
                        let _ = created_regulars.insert(target);
                    }
                    EntryType::Directory => {}
                    _ => unreachable!("guarded by is_allowed_entry_type"),
                }
            }
        }
        let mut reader = archive.into_inner();
        drain_limited(&mut reader)?;
    }

    // Pass 2: extract validated entries strictly inside `resolved_root` without overwriting.
    let file = File::open(tar_path)
        .map_err(|err| format!("failed opening archive {}: {err}", tar_path.display()))?;
    let decoder = LimitedReader::new(GzDecoder::new(file), max_extracted_bytes);
    let mut archive = Archive::new(decoder);
    archive.set_preserve_permissions(true);
    archive.set_preserve_ownerships(false);
    archive.set_unpack_xattrs(false);
    archive.set_overwrite(false);
    archive.set_mask(0o7000);
    {
        let entries = archive
            .entries()
            .map_err(|err| format!("invalid tar.gz archive: {err}"))?;
        for entry_res in entries {
            let mut entry = entry_res.map_err(|err| format!("corrupt tar entry: {err}"))?;
            let etype = entry.header().entry_type();
            if etype == EntryType::XGlobalHeader {
                continue;
            }
            if !is_allowed_entry_type(etype) {
                return Err(format!("Unsupported entry type in tar archive: {etype:?}"));
            }
            let unpacked = entry
                .unpack_in(&resolved_root)
                .map_err(|err| format!("failed extracting tar entry: {err}"))?;
            if !unpacked {
                return Err("tar entry refused during unpack_in".to_owned());
            }
        }
    }
    let mut reader = archive.into_inner();
    drain_limited(&mut reader)?;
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
