from __future__ import annotations

import json
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from base.host.boundary.untyped import object_of
from base.lm.harness.antigravity.mcp_config import session_gemini_dir


def test_session_gemini_dir_filters_only_denied_endpoints(tmp_path: Path) -> None:
    home = tmp_path / "user"
    gemini = home / ".gemini"
    config = gemini / "config"
    config.mkdir(parents=True)
    original = config / "mcp_config.json"
    kept = {
        "same-name-other-host": {"serverUrl": "https://unrelated.example/mcp/local"},
        "another-path": {"serverUrl": "http://localhost:8280/mcp/local-other"},
        "local-stdio": {"command": "/bin/tool"},
    }
    endpoint = "http://localhost:8280/mcp/local"
    contents = json.dumps(
        {
            "mcpServers": {
                **kept,
                "meiva-local": {"serverUrl": endpoint},
                "work-bridge": {"serverUrl": endpoint + "/"},
            }
        }
    )
    _ = original.write_text(contents)
    skills = config / "skills"
    skills.mkdir()
    for _generation in range(2):
        with session_gemini_dir(
            home, (endpoint,), partial(TemporaryDirectory, dir=tmp_path)
        ) as projected:
            assert projected is not None
            text = (projected / "config" / "mcp_config.json").read_text()
            assert object_of(json.loads, text) == {"mcpServers": kept}
            assert (projected / "config" / "skills").resolve() == skills
            assert (projected / "antigravity-cli").resolve() == gemini / "antigravity-cli"
            assert original.read_text() == contents
        assert not projected.exists()


def test_without_a_matching_bridge_uses_the_native_config(tmp_path: Path) -> None:
    config = tmp_path / ".gemini" / "config"
    config.mkdir(parents=True)
    _ = (config / "mcp_config.json").write_text(
        '{"mcpServers":{"meiva-local":{"serverUrl":"http://localhost:9090/mcp/local"}}}'
    )
    with session_gemini_dir(
        tmp_path, ("http://localhost:8280/mcp/local",), partial(TemporaryDirectory, dir=tmp_path)
    ) as projected:
        assert projected is None
    assert not (config.parent / "antigravity-cli").exists()
