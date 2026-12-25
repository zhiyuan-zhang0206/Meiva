from __future__ import annotations

import json
import stat
import zipfile
from pathlib import Path
from typing import TypeGuard

import pytest

from base.host.boundary.untyped import object_of
from scripts.harness_lab.collect_dataset import (
    CaseSpec,
    PrivacyGuardError,
    assert_outside_repo,
    collect_dataset,
)
from scripts.harness_lab.synthetic_giants import generate_synthetic_dataset
from scripts.harness_lab.transcript_dataset import (
    MANIFEST_NAME,
    DatasetError,
    load_dataset,
    resolve_dataset_source,
    validate_relative_path,
)
from scripts.harness_lab.transcript_stress import (
    CaseScore,
    StressReport,
    format_json,
    format_markdown,
    run_synthetic_suite,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]


def _write_minimal_case(root: Path, case_id: str = "case_a") -> Path:
    transcript = root / "cases" / case_id / "main.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    _ = transcript.write_text('{"type":"mode","mode":"normal"}\n', encoding="utf-8")
    manifest = {
        "version": 1,
        "cases": [
            {
                "id": case_id,
                "harness": "claude_code",
                "path": f"cases/{case_id}/main.jsonl",
                "description": "Minimal synthetic case",
                "expected_min_turns": 0,
            }
        ],
    }
    _ = (root / MANIFEST_NAME).write_text(json.dumps(manifest), encoding="utf-8")
    return transcript


def test_load_dataset_from_directory_and_zip_cleanup(tmp_path: Path) -> None:
    ds_dir = tmp_path / "ds"
    _ = _write_minimal_case(ds_dir)
    with load_dataset(ds_dir) as loaded_dir:
        assert not loaded_dir.source_is_archive
        assert len(loaded_dir.cases) == 1
        assert loaded_dir.cases[0].id == "case_a"

    zip_path = tmp_path / "ds.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.write(ds_dir / MANIFEST_NAME, arcname=MANIFEST_NAME)
        zf.write(ds_dir / "cases" / "case_a" / "main.jsonl", arcname="cases/case_a/main.jsonl")

    extracted_root: Path | None = None
    with load_dataset(zip_path) as loaded_zip:
        assert loaded_zip.source_is_archive
        extracted_root = loaded_zip.root
        assert extracted_root.is_dir()
        assert len(loaded_zip.cases) == 1
        assert loaded_zip.cases[0].path.is_file()
    assert extracted_root is not None
    assert not extracted_root.exists()


@pytest.mark.parametrize(
    "bad_member",
    [
        "../escape.jsonl",
        "cases/../../escape.jsonl",
        "/etc/passwd",
        "cases\\windows\\escape.jsonl",
        "cases/./main.jsonl",
    ],
)
def test_load_dataset_rejects_zip_slip(tmp_path: Path, bad_member: str) -> None:
    zip_path = tmp_path / "evil.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr(bad_member, "bad\n")
    with (
        pytest.raises(DatasetError, match=r"relative|disallowed|forbidden|escape|normalized"),
        load_dataset(zip_path),
    ):
        pass
    assert not (tmp_path / "escape.jsonl").exists()


def test_load_dataset_rejects_zip_symlink(tmp_path: Path) -> None:
    zip_path = tmp_path / "symlink.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        info = zipfile.ZipInfo("cases/case_a/main.jsonl")
        info.create_system = 3
        info.external_attr = (stat.S_IFLNK | 0o777) << 16
        zf.writestr(info, "/etc/hosts")
    with pytest.raises(DatasetError, match="symlink"), load_dataset(zip_path):
        pass


def test_validate_relative_path_and_manifest_schema(tmp_path: Path) -> None:
    assert validate_relative_path("cases/a/main.jsonl", field_name="path") == "cases/a/main.jsonl"
    with pytest.raises(DatasetError):
        _ = validate_relative_path("../main.jsonl", field_name="path")

    ds_dir = tmp_path / "bad_ds"
    ds_dir.mkdir()
    _ = (ds_dir / MANIFEST_NAME).write_text(
        json.dumps(
            {
                "version": 1,
                "cases": [
                    {
                        "id": "bad",
                        "harness": "unknown_harness",
                        "path": "main.jsonl",
                        "description": "bad",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(DatasetError, match="harness"), load_dataset(ds_dir):
        pass

    bool_turns_dir = tmp_path / "bool_turns"
    _ = _write_minimal_case(bool_turns_dir)

    def _is_raw_dict(value: object) -> TypeGuard[dict[object, object]]:
        return isinstance(value, dict)

    def _is_raw_list(value: object) -> TypeGuard[list[object]]:
        return isinstance(value, list)

    manifest = object_of(json.loads, (bool_turns_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
    assert _is_raw_dict(manifest)
    cases = manifest["cases"]
    assert _is_raw_list(cases) and _is_raw_dict(cases[0])
    cases[0]["expected_min_turns"] = True
    _ = (bool_turns_dir / MANIFEST_NAME).write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(DatasetError, match="expected_min_turns"), load_dataset(bool_turns_dir):
        pass


def test_resolve_dataset_source_env_and_cli() -> None:
    path_a = "/example/datasets/a.zip"
    path_b = "/example/datasets/b.zip"
    assert resolve_dataset_source(None, environ={}) is None
    assert resolve_dataset_source(None, environ={"MEIVA_TRANSCRIPT_DATASET": path_a}) == Path(
        path_a
    )
    assert resolve_dataset_source(path_b, environ={"MEIVA_TRANSCRIPT_DATASET": path_a}) == Path(
        path_b
    )


def test_collect_dataset_refuses_paths_inside_repo_and_symlinks(tmp_path: Path) -> None:
    inside = _REPO_ROOT / "should_never_exist.zip"
    with pytest.raises(PrivacyGuardError):
        _ = assert_outside_repo(inside, repo_root=_REPO_ROOT)

    symlink_out = tmp_path / "repo_link"
    symlink_out.symlink_to(_REPO_ROOT)
    with pytest.raises(PrivacyGuardError):
        _ = assert_outside_repo(symlink_out / "escape.zip", repo_root=_REPO_ROOT)


def test_collect_dataset_packages_zip_and_sanitizes(tmp_path: Path) -> None:
    src = tmp_path / "raw_session.jsonl"
    _ = src.write_text(
        json.dumps(
            {
                "type": "user",
                "sessionId": "aaaa1111-2222-4333-8444-555566667777",
                "uuid": "bbbb1111-2222-4333-8444-555566667777",
                "timestamp": "2026-12-20T01:02:03.000Z",
                "message": {"role": "user", "content": "contact alice@example.org sk-secret123456"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    out_zip = tmp_path / "collected.zip"
    result = collect_dataset(
        [CaseSpec(id="c1", harness="claude_code", path=src, description="Collected test case")],
        out_zip,
        sanitize=True,
        repo_root=_REPO_ROOT,
    )
    assert result == out_zip.resolve()
    with load_dataset(out_zip) as loaded:
        assert len(loaded.cases) == 1
        text = loaded.cases[0].path.read_text(encoding="utf-8")
        assert "alice@example.org" not in text
        assert "sk-secret123456" not in text
        assert "<EMAIL>" in text
        assert "<REDACTED_KEY>" in text


def test_synthetic_generator_and_stress_runner_small(tmp_path: Path) -> None:
    ds_dir = tmp_path / "syn"
    manifest = generate_synthetic_dataset(ds_dir, scale="small")
    assert manifest.is_file()
    with load_dataset(ds_dir) as loaded:
        assert {case.id for case in loaded.cases} == {
            "claude_giant_single_line",
            "claude_long_multi_compaction",
            "antigravity_giant_and_compacted",
        }
        giant_claude = next(c for c in loaded.cases if c.id == "claude_giant_single_line")
        assert giant_claude.path.stat().st_size > 8 * 1024 * 1024
        giant_agy = next(c for c in loaded.cases if c.id == "antigravity_giant_and_compacted")
        assert giant_agy.path.stat().st_size > 4 * 1024 * 1024

    report = run_synthetic_suite(scale="small")
    assert report.ok, format_markdown(report)
    assert report.pagination is not None and report.pagination.ok
    assert report.pagination.row_count >= 5000

    md = format_markdown(report)
    js = format_json(report)
    assert "claude_giant_single_line" in md
    assert json.loads(js)["ok"] is True


def test_scorecard_never_prints_raw_transcript_or_anomaly_detail() -> None:
    raw_marker = "NEVER_PRINT_THIS_RAW_TEXT"
    score = CaseScore(
        id="redaction_check",
        harness="claude_code",
        byte_size=123,
        row_count=2,
        max_line_bytes=80,
        turn_count=1,
        timeline_items_count=2,
        projection_gap_count=0,
        unread_rows_count=1,
        unread_by_kind={"unknown_type": 1},
        projector_anomaly_count=0,
        projector_anomaly_by_kind={},
        cold_duration_s=0.01,
        peak_tracemalloc_mib=0.5,
        delta_bytes_appended=10,
        incremental_bytes_read=10,
        incremental_rows_written=1,
        incremental_duration_s=0.001,
        idempotent_rows_written=0,
        idempotent_bytes_read=0,
        subagent_count=0,
        subagent_total_bytes=0,
        subagent_caught_up_first_pass=None,
        ok=True,
    )
    report = StressReport(mode="test", cases=(score,))
    rendered = format_markdown(report) + format_json(report)
    assert "unknown_type" in rendered
    assert raw_marker not in rendered


def test_bridge_subagent_catch_up_and_antigravity_half_line_hold_release(tmp_path: Path) -> None:
    from meiva_meta_harness.external_bridge.core.antigravity_record import (
        AntigravityRecord,
        KnownInputs,
    )
    from meiva_meta_harness.external_bridge.core.claude.subagents import SubagentRecords

    sub_dir = tmp_path / "subagents"
    sub_dir.mkdir()
    agent_id = "a0000000000000001"
    _ = (sub_dir / f"agent-{agent_id}.meta.json").write_text(
        json.dumps({"description": "sub", "finished": True}), encoding="utf-8"
    )
    sub_jsonl = sub_dir / f"agent-{agent_id}.jsonl"
    with sub_jsonl.open("w", encoding="utf-8") as handle:
        for idx in range(1, 25):
            _ = handle.write(
                json.dumps(
                    {
                        "parentUuid": None,
                        "isSidechain": True,
                        "agentId": agent_id,
                        "type": "user",
                        "message": {"role": "user", "content": "s" * 16_000},
                        "uuid": f"c2500001-0000-4000-8000-{idx:012x}",
                        "timestamp": f"2026-01-01T00:00:{idx:02d}Z",
                        "sessionId": "c2000001-0000-4000-8000-000000000001",
                    }
                )
                + "\n"
            )
    sub_reader = SubagentRecords(sub_dir, step_bytes=max(1024, sub_jsonl.stat().st_size // 3))
    sub_reader.refresh()
    assert not sub_reader.caught_up
    for _ in range(16):
        if sub_reader.caught_up:
            break
        sub_reader.refresh()
    assert sub_reader.caught_up

    # Verify AntigravityRecord skips truncated half-line, holds USER_INPUT, and releases on planner.
    agy_path = tmp_path / "transcript_full.jsonl"
    user_line = (
        json.dumps(
            {
                "step_index": 0,
                "type": "USER_INPUT",
                "source": "USER_EXPLICIT",
                "status": "DONE",
                "created_at": "2026-01-01T00:00:01Z",
                "content": "<USER_REQUEST>\nHello.\n</USER_REQUEST>",
            }
        )
        + "\n"
    ).encode("utf-8")
    cut = len(user_line) // 2
    _ = agy_path.write_bytes(user_line[:cut])
    agy = AntigravityRecord(agy_path, "10000003-0000-4000-8000-000000000055")
    assert agy.read(inputs=KnownInputs(through=agy_path.stat().st_size)) == []
    assert agy.offset == 0

    with agy_path.open("ab") as handle:
        _ = handle.write(user_line[cut:])
    assert agy.read(inputs=KnownInputs(through=agy_path.stat().st_size)) == []
    assert agy.offset == len(user_line)

    planner = (
        json.dumps(
            {
                "step_index": 1,
                "type": "PLANNER_RESPONSE",
                "source": "MODEL",
                "status": "DONE",
                "created_at": "2026-01-01T00:00:02Z",
                "content": "Hi.",
            }
        )
        + "\n"
    ).encode("utf-8")
    with agy_path.open("ab") as handle:
        _ = handle.write(planner)
    emitted = agy.read(inputs=KnownInputs(through=agy_path.stat().st_size))
    assert len(emitted) >= 2
    assert agy.read(inputs=KnownInputs(through=agy_path.stat().st_size)) == []
