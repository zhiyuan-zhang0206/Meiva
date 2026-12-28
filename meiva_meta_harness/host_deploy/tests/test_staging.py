from __future__ import annotations

import io
import tarfile
from pathlib import Path

import pytest

from meiva_meta_harness.host_deploy.contracts import HostLayout
from meiva_meta_harness.host_deploy.fs_ops import atomic_symlink, safe_extract_tar_gz
from meiva_meta_harness.host_deploy.staging import ensure_disk_headroom


def _make_tar_gz_bytes(
    entries: dict[str, bytes], *, symlink: tuple[str, str] | None = None
) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel_path, content in entries.items():
            info = tarfile.TarInfo(name=rel_path)
            info.size = len(content)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(content))
        if symlink is not None:
            link_name, target = symlink
            s_info = tarfile.TarInfo(name=link_name)
            s_info.type = tarfile.SYMTYPE
            s_info.linkname = target
            tf.addfile(s_info)
    return buf.getvalue()


def test_safe_extract_tar_gz_rejects_escapes(tmp_path: Path) -> None:
    traversal = tmp_path / "traversal.tar.gz"
    _ = traversal.write_bytes(_make_tar_gz_bytes({"../evil.txt": b"nope"}))
    with pytest.raises(ValueError, match="escapes"):
        safe_extract_tar_gz(traversal, tmp_path / "out1")

    abs_tar = tmp_path / "abs.tar.gz"
    _ = abs_tar.write_bytes(_make_tar_gz_bytes({"/var/evil.txt": b"nope"}))
    with pytest.raises(ValueError, match="Unsafe tar member"):
        safe_extract_tar_gz(abs_tar, tmp_path / "out2")

    sym_escape = tmp_path / "sym.tar.gz"
    _ = sym_escape.write_bytes(
        _make_tar_gz_bytes({"ok.txt": b"hi"}, symlink=("sub/link", "../../outside"))
    )
    with pytest.raises(ValueError, match="escapes"):
        safe_extract_tar_gz(sym_escape, tmp_path / "out3")


def test_ensure_disk_headroom_reclaims_staging_and_preserves_releases(tmp_path: Path) -> None:
    layout = HostLayout(tmp_path / "host")
    for name in ("rel-1", "rel-2", "rel-3", "rel-4"):
        (layout.releases_dir / name / "source").mkdir(parents=True)
    atomic_symlink(layout.previous_link, layout.releases_dir / "rel-1")
    atomic_symlink(layout.current_link, layout.releases_dir / "rel-2")
    (layout.deploy_staging_dir / "rel-old").mkdir(parents=True)

    # First call sees 100 MiB (too small), pruning brings it to 3000 MiB.
    def fake_disk_free(_path: Path) -> int:
        if (layout.deploy_staging_dir / "rel-old").exists():
            return 100 * 1024 * 1024
        return 3000 * 1024 * 1024

    ensure_disk_headroom(layout, min_free_mb=1024, disk_free_bytes=fake_disk_free, keep="upload")
    assert (layout.releases_dir / "rel-3").exists()
    assert (layout.releases_dir / "rel-1").exists()
    assert (layout.releases_dir / "rel-2").exists()
    assert not (layout.deploy_staging_dir / "rel-old").exists()

    with pytest.raises(RuntimeError, match="Insufficient disk space"):
        ensure_disk_headroom(
            layout,
            min_free_mb=1024,
            disk_free_bytes=lambda _p: 50 * 1024 * 1024,
            keep="upload",
        )


def test_disk_headroom_reclaims_what_a_killed_build_left(tmp_path: Path) -> None:
    layout = HostLayout(tmp_path / "host")
    shared = layout.host_home / "shared"
    abandoned = shared / ".tmp-rust-0123456789abcdef-4242"
    (abandoned / "target-meiva").mkdir(parents=True)
    pooled = shared / "rust-builds" / "0123456789abcdef"
    pooled.mkdir(parents=True)

    def disk_free(_path: Path) -> int:
        return (100 if abandoned.exists() else 3000) * 1024 * 1024

    ensure_disk_headroom(layout, min_free_mb=1024, disk_free_bytes=disk_free, keep="upload")
    assert not abandoned.exists()
    assert pooled.is_dir()
