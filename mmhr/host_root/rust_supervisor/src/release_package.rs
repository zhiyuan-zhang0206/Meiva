//! Which name the Meiva Multi-Harness Runtime has in the release this root works on.
//!
//! Transition bridge for the package rename (Layer 2A), the counterpart of
//! `host_deploy/release_package.py`. This root stages, checks and starts releases older and newer
//! than itself, so while hosts roll from `meiva_meta_harness/` to `mmhr/`, and when one goes back,
//! every Python module it names in a release asks here for the package. Delete this file and its
//! callers' lookups once all production hosts run `mmhr/` and rollback to releases
//! with the old package is no longer required.

use std::fs;
use std::path::Path;

pub const RENAMED_PACKAGE: &str = "mmhr";
pub const LEGACY_PACKAGE: &str = "meiva_meta_harness";

/// The top-level package installed in the `.venv` of the release in `release_dir`.
pub fn release_package(release_dir: &Path) -> &'static str {
    let renamed = fs::read_dir(release_dir.join(".venv/lib"))
        .into_iter()
        .flatten()
        .filter_map(Result::ok)
        .filter(|entry| entry.file_name().to_string_lossy().starts_with("python"))
        .any(|entry| {
            entry
                .path()
                .join("site-packages")
                .join(RENAMED_PACKAGE)
                .is_dir()
        });
    if renamed {
        RENAMED_PACKAGE
    } else {
        LEGACY_PACKAGE
    }
}

/// `module` under the package name of `release_dir`; a module of another package is unchanged.
pub fn module_in_release(module: &str, release_dir: &Path) -> String {
    let (package, rest) = module.split_at(module.find('.').unwrap_or(module.len()));
    if package == RENAMED_PACKAGE || package == LEGACY_PACKAGE {
        format!("{}{rest}", release_package(release_dir))
    } else {
        module.to_owned()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_package_is_the_one_installed_in_the_release() {
        let root = std::env::temp_dir().join(format!("meiva-release-pkg-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        for (release, packages, expected) in [
            ("empty", &[][..], LEGACY_PACKAGE),
            ("old", &[LEGACY_PACKAGE][..], LEGACY_PACKAGE),
            ("new", &[RENAMED_PACKAGE][..], RENAMED_PACKAGE),
            (
                "both",
                &[LEGACY_PACKAGE, RENAMED_PACKAGE][..],
                RENAMED_PACKAGE,
            ),
        ] {
            let dir = root.join(release);
            for package in packages {
                let site = dir.join(".venv/lib/python3.12/site-packages");
                fs::create_dir_all(site.join(package)).expect("mkdir");
            }
            assert_eq!(release_package(&dir), expected, "{release}");
            for module in [LEGACY_PACKAGE, RENAMED_PACKAGE] {
                assert_eq!(
                    module_in_release(&format!("{module}.external_bridge"), &dir),
                    format!("{expected}.external_bridge")
                );
            }
            assert_eq!(module_in_release("mmhrx.run", &dir), "mmhrx.run");
        }
        let _ = fs::remove_dir_all(&root);
    }
}
