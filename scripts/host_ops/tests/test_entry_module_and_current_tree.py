from pathlib import Path

import pytest

from scripts.host_ops.host_deploy import node_entry, web_entry


def test_node_entry_module_and_web_entry_current_tree(tmp_path: Path) -> None:
    home = tmp_path / "home"
    release = home / "releases" / "r"
    (release / "services" / "demo").mkdir(parents=True)
    (release / "services" / "demo" / "daemon.py").write_text("")
    (release / ".venv" / "bin").mkdir(parents=True)
    (release / ".venv" / "bin" / "python").write_text("")
    (home / "current").symlink_to(release)
    _py, cmd, root = node_entry.resolve_entry_target(
        home, module="services.demo.daemon", extra_args=["--cdp-port", "9222"]
    )
    assert cmd[1:] == ["-m", "services.demo.daemon", "--cdp-port", "9222"]
    assert root == release.resolve()
    web = release / "ui" / "web"
    (web / ".next").mkdir(parents=True)
    (web / ".next" / "BUILD_ID").write_text("abc")
    next_cli = web / "node_modules" / "next" / "dist" / "bin" / "next"
    next_cli.parent.mkdir(parents=True)
    next_cli.write_text("")
    node = tmp_path / "node"
    node.write_text("")
    _bin, _cmd, web_root, build_id = web_entry.resolve_web_target(home, node_bin=node)
    assert web_root == web.resolve() and build_id == "abc"
    with pytest.raises(FileNotFoundError):
        _ = node_entry.resolve_entry_target(home, module="services.missing.daemon")
